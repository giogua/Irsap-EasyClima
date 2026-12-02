"""Fan entity: forced run of the unit at a preset speed.

While the forced run is on the unit runs regardless of the thermal demand
(the integration moves its set point to the limit of the season) and the fan
turns at the speed of the selected preset.  Switching it off goes back to the
normal thermostat regulation, and to standby if the forced run had switched
the unit on.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import FORCED_PRESETS
from .coordinator import IrsapClimaConfigEntry, IrsapClimaCoordinator
from .entity import IrsapClimaEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IrsapClimaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the forced run fan."""
    async_add_entities([IrsapClimaForcedRun(entry.runtime_data)])


class IrsapClimaForcedRun(IrsapClimaEntity, FanEntity):
    """Forced run on/off and its speed preset (night / min / medium / max)."""

    _attr_translation_key = "forced_run"
    _attr_preset_modes = list(FORCED_PRESETS)
    _attr_supported_features = (
        FanEntityFeature.TURN_ON
        | FanEntityFeature.TURN_OFF
        | FanEntityFeature.PRESET_MODE
    )

    def __init__(self, coordinator: IrsapClimaCoordinator) -> None:
        super().__init__(coordinator, "forced_run")

    @property
    def is_on(self) -> bool:
        """Forced run active."""
        return self.coordinator.forced

    @property
    def preset_mode(self) -> str | None:
        """Speed preset of the forced run."""
        return self.coordinator.forced_preset

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Speed % commanded for the selected preset."""
        settings = self.coordinator.fan_settings
        return {"preset_speed": settings.forced_speed(self.coordinator.forced_preset)}

    async def async_turn_on(
        self,
        percentage: int | None = None,
        preset_mode: str | None = None,
        **kwargs: Any,
    ) -> None:
        """Start the forced run (with the given preset, else the last one)."""
        await self._async_command(self.coordinator.async_set_forced, True, preset_mode)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Back to the thermostat regulation."""
        await self._async_command(self.coordinator.async_set_forced, False)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Select the speed preset and start the forced run."""
        await self._async_command(self.coordinator.async_set_forced, True, preset_mode)
