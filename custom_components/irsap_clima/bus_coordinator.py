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

from .bus import BusListener, BusState
from .const import DEFAULT_BUS_PORT, DOMAIN

_LOGGER = logging.getLogger(__name__)

STALE_AFTER = 180.0  # s without an answer from a device: unavailable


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

    def start(self) -> None:
        """Start listening; availability is re-evaluated every 30 s."""
        self.listener.start()
        self._unsub_tick = async_track_time_interval(
            self.hass, self._async_tick, timedelta(seconds=30)
        )

    async def async_stop(self) -> None:
        """Stop listening."""
        if self._unsub_tick:
            self._unsub_tick()
            self._unsub_tick = None
        await self.listener.stop()

    @callback
    def _async_bus_changed(self) -> None:
        self.async_set_updated_data(self.listener.state)

    @callback
    def _async_tick(self, _now) -> None:
        self.async_update_listeners()

    def device_alive(self, unit: int) -> bool:
        """Whether a device on the bus answered recently."""
        seen = self.listener.state.last_seen.get(unit)
        return (
            self.listener.connected
            and seen is not None
            and time.monotonic() - seen < STALE_AFTER
        )
