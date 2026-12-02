"""Data update coordinator for the Irsap CLIMA integration."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.unit_conversion import TemperatureConverter

from .api import (
    REG_FAN_A,
    REG_FAN_B,
    REG_SETPOINT,
    REG_SUP_224,
    ClimaClient,
    ClimaData,
    ClimaError,
)
from .const import (
    CONF_SCAN_INTERVAL,
    CONF_TEMPERATURE_SENSOR,
    DEFAULT_FORCED_PRESET,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    FORCED_PRESETS,
)
from .modbus import ModbusError
from .regulation import (
    FanSettings,
    clamp_setpoint,
    demand,
    fan_target,
    needs_write,
    setpoint_to_write,
    unit_setpoint,
)

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1

type IrsapClimaConfigEntry = ConfigEntry[IrsapClimaCoordinator]


def storage_key(entry_id: str) -> str:
    """Key of the file holding the regulation state of a config entry."""
    return f"{DOMAIN}.{entry_id}"


class IrsapClimaCoordinator(DataUpdateCoordinator[ClimaData]):
    """Polls one unit over Modbus TCP and acts as its supervisor."""

    config_entry: IrsapClimaConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: IrsapClimaConfigEntry, client: ClimaClient
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=timedelta(
                seconds=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
        )
        self.client = client
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, storage_key(entry.entry_id)
        )
        # Set point wanted by the user while the unit set point is managed.
        self.target: float | None = None
        # Register 231 holds a value computed by the integration (compensated
        # for the external sensor, or forced): it is not the user's set point.
        self.managed = False
        self.forced = False
        self.forced_preset: str = DEFAULT_FORCED_PRESET
        # The forced run switched the unit on: switch it off again at the end.
        self._off_after_forced = False
        self._unsub_sensor: Callable[[], None] | None = None

    # -- persistent state ---------------------------------------------------

    async def async_load(self) -> None:
        """Restore the regulation state saved before a restart."""
        stored = await self._store.async_load() or {}
        target = stored.get("target")
        self.target = float(target) if target is not None else None
        self.managed = bool(stored.get("managed", False))
        self.forced = bool(stored.get("forced", False))
        preset = stored.get("forced_preset", DEFAULT_FORCED_PRESET)
        self.forced_preset = (
            preset if preset in FORCED_PRESETS else DEFAULT_FORCED_PRESET
        )
        self._off_after_forced = bool(stored.get("off_after_forced", False))

    @callback
    def _save(self) -> None:
        self._store.async_delay_save(
            lambda: {
                "target": self.target,
                "managed": self.managed,
                "forced": self.forced,
                "forced_preset": self.forced_preset,
                "off_after_forced": self._off_after_forced,
            },
            1,
        )

    # -- external temperature sensor ----------------------------------------

    @property
    def fan_settings(self) -> FanSettings:
        """Fan speeds configured in the options."""
        return FanSettings.from_options(self.config_entry.options)

    @property
    def temperature_sensor(self) -> str | None:
        """Entity id of the external room temperature sensor, if configured."""
        return self.config_entry.options.get(CONF_TEMPERATURE_SENSOR) or None

    @property
    def external_temperature(self) -> float | None:
        """Temperature of the external sensor in °C (None if unusable)."""
        entity_id = self.temperature_sensor
        if entity_id is None:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        try:
            value = float(state.state)
        except ValueError:
            return None
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if unit and unit != UnitOfTemperature.CELSIUS:
            try:
                value = TemperatureConverter.convert(
                    value, unit, UnitOfTemperature.CELSIUS
                )
            except HomeAssistantError:
                return None
        return round(value, 2)

    @property
    def uses_external_sensor(self) -> bool:
        """The regulation follows the external sensor right now.

        The compensation needs both temperatures: with the external sensor
        unavailable (or the AIR probe in alarm) the unit uses its own probe.
        """
        return (
            self.data is not None
            and self.data.air_temperature is not None
            and self.external_temperature is not None
        )

    @property
    def room_temperature(self) -> float | None:
        """Temperature the regulation follows."""
        if self.uses_external_sensor:
            return self.external_temperature
        return self.data.air_temperature if self.data is not None else None

    @property
    def target_setpoint(self) -> float | None:
        """Set point wanted by the user (not the compensated one)."""
        if self.managed and self.target is not None:
            return self.target
        return self.data.setpoint if self.data is not None else None

    @callback
    def async_track_temperature_sensor(self) -> None:
        """Follow the state of the configured sensor (again after an option change)."""
        self.async_untrack_temperature_sensor()
        if (entity_id := self.temperature_sensor) is not None:
            self._unsub_sensor = async_track_state_change_event(
                self.hass, [entity_id], self._async_sensor_changed
            )

    @callback
    def async_untrack_temperature_sensor(self) -> None:
        """Stop following the external sensor."""
        if self._unsub_sensor is not None:
            self._unsub_sensor()
            self._unsub_sensor = None

    @callback
    def _async_sensor_changed(self, event: Event[EventStateChangedData]) -> None:
        # Show the new room temperature at once; the unit set point follows
        # at the next poll.
        if self.data is not None:
            self.async_update_listeners()

    # -- commands -------------------------------------------------------------

    async def async_set_target(self, value: float) -> None:
        """Set the set point wanted by the user."""
        if not self.managed:
            await self.client.async_set_setpoint(value)
            self.target = value
            return
        data = self.data
        if data is not None and clamp_setpoint(data, value) != round(value, 1):
            raise ClimaError(
                f"Set point {value} outside the unit limits "
                f"{data.setpoint_min}-{data.setpoint_max} °C"
            )
        self.target = value
        self._save()

    async def async_set_forced(self, on: bool, preset: str | None = None) -> None:
        """Start or stop a forced run, optionally changing its preset."""
        if preset is not None:
            if preset not in FORCED_PRESETS:
                raise ValueError(f"Unknown forced run preset {preset!r}")
            self.forced_preset = preset
        if on and not self.forced:
            was_off = self.data is None or not self.data.is_on
            if was_off:
                await self.client.async_set_power(True)
            self._off_after_forced = was_off
            self.forced = True
        elif not on and self.forced:
            self.forced = False
            if self._off_after_forced:
                await self.client.async_set_power(False)
            self._off_after_forced = False
        self._save()

    @callback
    def note_manual_power(self) -> None:
        """The user switched the unit on/off: a forced run must not undo it."""
        if self._off_after_forced:
            self._off_after_forced = False
            self._save()

    # -- polling and regulation ----------------------------------------------

    async def _async_update_data(self) -> ClimaData:
        try:
            data = await self.client.async_get_data()
        except ModbusError as err:
            raise UpdateFailed(f"Cannot read the CLIMA unit: {err}") from None
        except Exception as err:  # noqa: BLE001
            # Never let an unexpected error keep a broken connection alive.
            await self.client.async_close()
            raise UpdateFailed(
                f"Unexpected error reading the CLIMA unit: {err!r}"
            ) from None
        try:
            await self._async_regulate(data)
        except Exception as err:  # noqa: BLE001
            # The state was read fine; the next poll retries the regulation.
            if not isinstance(err, (ModbusError, ClimaError)):
                await self.client.async_close()
            _LOGGER.warning("CLIMA regulation failed: %s", err)
        return data

    async def _async_regulate(self, data: ClimaData) -> None:
        """Act as the supervisor: set point, fan speed and supervisor mode."""
        if data.is_on is None:
            return
        if self.forced and not data.is_on:
            # Switched off (thermostat, panel or another supervisor).
            _LOGGER.debug("CLIMA switched off: forced run ended")
            self.forced = False
            self._off_after_forced = False
            self._save()
        if data.is_on and data.raw.get(REG_SUP_224, 0) != 0:
            _LOGGER.info(
                "CLIMA was not in supervisor mode (224=%s), fixing",
                data.raw[REG_SUP_224],
            )
            await self.client.async_ensure_supervisor_mode()
            data.raw[REG_SUP_224] = 0

        room = self.external_temperature
        if data.air_temperature is None:
            room = None  # no compensation without the AIR probe
        await self._async_regulate_setpoint(data, room)

        settings = self.fan_settings
        room_demand = None
        if room is not None and self.target is not None:
            room_demand = demand(data, room, self.target)
        forced_preset = self.forced_preset if self.forced else None
        target = fan_target(
            data, settings, forced_preset=forced_preset, room_demand=room_demand
        )
        if needs_write(data, target, settings, fixed=forced_preset is not None):
            _LOGGER.debug(
                "Fan %s%% -> %s%% (program %s, forced %s)",
                data.supervisor_fan,
                target,
                data.program,
                forced_preset,
            )
            await self.client.async_set_supervisor_fan(target)
            data.raw[REG_FAN_A] = data.raw[REG_FAN_B] = target

    async def _async_regulate_setpoint(
        self, data: ClimaData, room: float | None
    ) -> None:
        """Write the unit set point (231) for the external sensor / forced run."""
        managed = self.forced or room is not None
        if managed:
            if not self.managed:
                # Entering the managed mode: 231 still holds the user's value.
                self.target = data.setpoint
            if self.target is None:
                return
            desired = unit_setpoint(data, self.target, room=room, forced=self.forced)
            exact = self.forced or room is None
        elif self.managed and self.target is not None:
            # Back to the AIR probe: give the unit the user's set point again.
            desired, exact = clamp_setpoint(data, self.target), True
        else:
            desired, exact = None, True
        value = None
        if desired is not None:
            value = setpoint_to_write(data, data.setpoint, desired, exact=exact)
        if value is not None:
            _LOGGER.debug(
                "Unit set point %s -> %s (target %s, room %s, forced %s)",
                data.setpoint,
                value,
                self.target,
                room,
                self.forced,
            )
            await self.client.async_set_setpoint(value)
            data.raw[REG_SETPOINT] = round(value * 10)
        if managed != self.managed:
            self.managed = managed
            self._save()
