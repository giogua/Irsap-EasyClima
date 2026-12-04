"""Coordinator for a listen-only multizone bus entry."""

from __future__ import annotations

import logging
import time
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .bus import (
    PRG_PRESET_MASK,
    PRG_STANDBY,
    REG_PRG,
    REG_SETPOINT,
    UNIT_CLIMA,
    ZONE_FIRST,
    ZONE_PRESETS,
    BusListener,
    BusState,
    BusWriteError,
)
from .const import DEFAULT_BUS_PORT, DOMAIN

_LOGGER = logging.getLogger(__name__)

STALE_AFTER = 180.0  # s without an answer from a device: unavailable
# State registers of the unit that the controller does not poll: read by us,
# one per free window, every UNIT_POLL_INTERVAL.
UNIT_POLL = (9, 104, 15, 105, 8)
UNIT_POLL_INTERVAL = timedelta(seconds=30)


class IrsapBusCoordinator(DataUpdateCoordinator[BusState]):
    """Push coordinator: updated by the bus listener, never polls."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} bus {entry.title}"
        )
        self.listener = BusListener(
            entry.data[CONF_HOST],
            entry.data.get(CONF_PORT, DEFAULT_BUS_PORT),
            self._async_bus_changed,
        )
        self.data = self.listener.state
        self._unsub_tick = None
        self._unsub_poll = None
        self._poll_task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start listening; availability is re-evaluated every 30 s."""
        self.listener.start()
        self._unsub_tick = async_track_time_interval(
            self.hass, self._async_tick, timedelta(seconds=30)
        )
        self._unsub_poll = async_track_time_interval(
            self.hass, self._async_start_poll, UNIT_POLL_INTERVAL
        )

    async def async_stop(self) -> None:
        """Stop listening."""
        for unsub in (self._unsub_tick, self._unsub_poll):
            if unsub:
                unsub()
        self._unsub_tick = self._unsub_poll = None
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        await self.listener.stop()

    @callback
    def _async_bus_changed(self) -> None:
        self.async_set_updated_data(self.listener.state)

    @callback
    def _async_tick(self, _now) -> None:
        self.async_update_listeners()

    @callback
    def _async_start_poll(self, _now=None) -> None:
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = self.config_entry.async_create_background_task(
                self.hass, self._async_poll_unit(), "irsap_bus_unit_poll"
            )

    async def _async_poll_unit(self) -> None:
        """Read the unit's state registers, one per free window."""
        listener = self.listener
        for register in UNIT_POLL:
            if not listener.connected or UNIT_CLIMA not in listener.state.last_seen:
                return
            if not listener.absent_units():
                return  # no free windows on this bus: never transmit
            try:
                await listener.async_read(UNIT_CLIMA, register, timeout=20)
            except BusWriteError as err:
                _LOGGER.debug("Unit register %s not read: %s", register, err)
                return

    def register_fresh(self, unit: int, register: int) -> bool:
        """Whether a register was heard recently."""
        age = self.listener.state.age(unit, register)
        return self.listener.connected and age is not None and age < STALE_AFTER

    def device_alive(self, unit: int) -> bool:
        """Whether a device on the bus answered recently."""
        seen = self.listener.state.last_seen.get(unit)
        return (
            self.listener.connected
            and seen is not None
            and time.monotonic() - seen < STALE_AFTER
        )

    async def async_set_zone(
        self,
        zone: int,
        *,
        temperature: float | None = None,
        on: bool | None = None,
        preset: str | None = None,
    ) -> None:
        """Change a zone as its CNT panel keys would (one write per register)."""
        unit = ZONE_FIRST + zone - 1
        state = self.listener.state
        if unit not in state.last_seen:
            raise BusWriteError(f"zone {zone} has not been heard on the bus")
        if temperature is not None:
            value = round(temperature * 10)
            if state.value(unit, REG_SETPOINT) != value:
                await self.listener.async_write(unit, REG_SETPOINT, value)
        if on is not None or preset is not None:
            prg = state.value(unit, REG_PRG)
            if prg is None:
                raise BusWriteError(f"state of zone {zone} not known yet")
            value = prg
            if on is not None:
                value = value & ~PRG_STANDBY if on else value | PRG_STANDBY
            if preset is not None:
                codes = {name: code for code, name in ZONE_PRESETS.items()}
                if preset not in codes:
                    raise BusWriteError(f"unknown preset {preset}")
                value = (value & ~PRG_PRESET_MASK) | codes[preset]
            if value != prg:
                await self.listener.async_write(unit, REG_PRG, value)
        self.async_set_updated_data(state)

    def season(self) -> int | None:
        """Season of the unit as commanded by the controller (register 233)."""
        from .bus import REG_SEASON, UNIT_CLIMA  # noqa: PLC0415

        return self.listener.state.value(UNIT_CLIMA, REG_SEASON)
