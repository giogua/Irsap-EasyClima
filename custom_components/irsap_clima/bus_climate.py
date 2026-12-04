"""One thermostat per zone of a multizone bus entry."""

from __future__ import annotations

from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .bus import (
    PRG_PRESET_MASK,
    PRG_STANDBY,
    REG_AIR,
    REG_PRG,
    REG_SETPOINT,
    SETPOINT_MAX,
    SETPOINT_MIN,
    ZONE_PRESETS,
    BusWriteError,
)
from .bus_coordinator import IrsapBusCoordinator
from .bus_entities import BusEntity, _tenths, _zones_setup

# Same compatibility as the unit thermostat: Home Assistant 2026.11 renamed
# the temperature members of ClimateEntity.
NATIVE_TEMPERATURE_API = hasattr(ClimateEntity, "native_current_temperature")

SEASON_HVAC = {3: HVACMode.HEAT, 5: HVACMode.COOL, 0: HVACMode.HEAT_COOL}

_DESCRIPTION = EntityDescription(key="zone_climate", translation_key="zone_climate")
_air = _tenths(REG_AIR)
_setpoint = _tenths(REG_SETPOINT)


class BusZoneThermostat(BusEntity, ClimateEntity):
    """A zone as its CNT panel shows it: temperature, set point, on, preset.

    The season is decided by the controller (TGF panel): the zone is either
    off or running in the season's mode.
    """

    _attr_name = None  # the zone device name
    _attr_target_temperature_step = 0.5
    _attr_min_temp = SETPOINT_MIN / 10
    _attr_max_temp = SETPOINT_MAX / 10
    _attr_fan_modes = list(ZONE_PRESETS.values())
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.FAN_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )
    if NATIVE_TEMPERATURE_API:
        _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    else:  # Home Assistant < 2026.11
        _attr_temperature_unit = UnitOfTemperature.CELSIUS

    def __init__(self, coordinator: IrsapBusCoordinator, unit: int) -> None:
        super().__init__(coordinator, _DESCRIPTION, unit)
        self._zone = unit - 10

    # ----------------------------------------------------------- state

    def _prg(self) -> int | None:
        return self.coordinator.data.value(self._unit, REG_PRG)

    def _air_temperature(self) -> float | None:
        return _air(self.coordinator.data, self._unit)

    def _target(self) -> float | None:
        return _setpoint(self.coordinator.data, self._unit)

    if NATIVE_TEMPERATURE_API:
        native_current_temperature = property(_air_temperature)
        native_target_temperature = property(_target)
    else:  # Home Assistant < 2026.11
        current_temperature = property(_air_temperature)
        target_temperature = property(_target)

    @property
    def _season_mode(self) -> HVACMode | None:
        """Mode of the season set on the controller; None until heard."""
        season = self.coordinator.season()
        if season is None:
            return None
        return SEASON_HVAC.get(season, HVACMode.HEAT_COOL)

    @property
    def hvac_modes(self) -> list[HVACMode]:
        """Off, or the mode of the season set on the controller."""
        mode = self._season_mode
        return [HVACMode.OFF] if mode is None else [HVACMode.OFF, mode]

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Off when the zone panel is in standby, else the season's mode."""
        prg = self._prg()
        if prg is None:
            return None
        return HVACMode.OFF if prg & PRG_STANDBY else self._season_mode

    @property
    def fan_mode(self) -> str | None:
        """Fan preset of the zone panel."""
        prg = self._prg()
        return None if prg is None else ZONE_PRESETS[prg & PRG_PRESET_MASK]

    # -------------------------------------------------------- commands

    async def _set(self, **kwargs: Any) -> None:
        try:
            await self.coordinator.async_set_zone(self._zone, **kwargs)
        except BusWriteError as err:
            raise HomeAssistantError(f"Zone {self._zone}: {err}") from None

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set point (and, optionally, on/off)."""
        on = None
        if (mode := kwargs.get(ATTR_HVAC_MODE)) is not None:
            on = mode != HVACMode.OFF
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is not None:
            temperature = round(float(temperature) * 2) / 2
        await self._set(temperature=temperature, on=on)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Switch the zone on (season mode) or off."""
        await self._set(on=hvac_mode != HVACMode.OFF)

    async def async_turn_on(self) -> None:
        """Switch the zone on."""
        await self._set(on=True)

    async def async_turn_off(self) -> None:
        """Switch the zone off."""
        await self._set(on=False)

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Fan preset, as on the zone panel."""
        await self._set(preset=fan_mode)


async def async_setup_bus_climate(
    coordinator: IrsapBusCoordinator,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """One thermostat per zone panel heard on the bus."""
    _zones_setup(
        coordinator,
        async_add_entities,
        lambda unit: [BusZoneThermostat(coordinator, unit)],
    )
