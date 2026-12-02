"""Regulation logic: fan speed and unit set point.

The CLIMA board decides *when* the fan runs (thermal demand on the AIR probe,
periodic air sampling), while the supervisor decides *how fast* it runs during
demand through registers 267/268 (percent).  The EasyClima multizone
controller does the same: it keeps writing 267/268 while the units run.

Fan modes are the native PRG programs (auto / silent / night / max), stored
on the unit itself (register 201) so they survive a Home Assistant restart.

The board always regulates on its own AIR probe.  To make it follow another
temperature (an external sensor) or to force it to run, the supervisor moves
the set point written to the unit (register 231):

- external sensor: unit set point = target + (AIR probe - external sensor),
  so the board sees the same distance from the set point as the room does;
- forced run: unit set point at the limit in the direction of the season
  (maximum when heating, minimum when cooling), so the demand never ends.

This module has no Home Assistant dependency so it can be tested standalone.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .api import SEASON_SUMMER, SEASON_WINTER, ClimaData
from .const import (
    CONF_FAN_AUTO_BAND,
    CONF_FAN_AUTO_MAX,
    CONF_FAN_AUTO_MIN,
    CONF_FAN_FORCED_MEDIUM,
    CONF_FAN_FORCED_MIN,
    CONF_FAN_MAX,
    CONF_FAN_NIGHT,
    CONF_FAN_SILENT,
    DEFAULT_FAN_AUTO_BAND,
    DEFAULT_FAN_AUTO_MAX,
    DEFAULT_FAN_AUTO_MIN,
    DEFAULT_FAN_FORCED_MEDIUM,
    DEFAULT_FAN_FORCED_MIN,
    DEFAULT_FAN_MAX,
    DEFAULT_FAN_NIGHT,
    DEFAULT_FAN_SILENT,
    FAN_OFF,
    SETPOINT_DEADBAND,
    SETPOINT_STEP,
)

FAN_STEP = 5  # max change per poll in auto mode, %
FAN_DEADBAND = 2  # do not rewrite for smaller differences, %
DEFAULT_SP_MIN = 16.0  # used when the unit limits cannot be read, °C
DEFAULT_SP_MAX = 28.0


@dataclass(frozen=True)
class FanSettings:
    """User settings (config entry options)."""

    auto_min: int = DEFAULT_FAN_AUTO_MIN
    auto_max: int = DEFAULT_FAN_AUTO_MAX
    auto_band: float = DEFAULT_FAN_AUTO_BAND
    silent: int = DEFAULT_FAN_SILENT
    night: int = DEFAULT_FAN_NIGHT
    max: int = DEFAULT_FAN_MAX
    forced_min: int = DEFAULT_FAN_FORCED_MIN
    forced_medium: int = DEFAULT_FAN_FORCED_MEDIUM

    @classmethod
    def from_options(cls, options: dict[str, Any]) -> FanSettings:
        """Read the settings from the config entry options."""
        low = int(options.get(CONF_FAN_AUTO_MIN, DEFAULT_FAN_AUTO_MIN))
        high = int(options.get(CONF_FAN_AUTO_MAX, DEFAULT_FAN_AUTO_MAX))
        return cls(
            auto_min=min(low, high),
            auto_max=max(low, high),
            auto_band=max(
                0.5, float(options.get(CONF_FAN_AUTO_BAND, DEFAULT_FAN_AUTO_BAND))
            ),
            silent=int(options.get(CONF_FAN_SILENT, DEFAULT_FAN_SILENT)),
            night=int(options.get(CONF_FAN_NIGHT, DEFAULT_FAN_NIGHT)),
            max=int(options.get(CONF_FAN_MAX, DEFAULT_FAN_MAX)),
            forced_min=int(options.get(CONF_FAN_FORCED_MIN, DEFAULT_FAN_FORCED_MIN)),
            forced_medium=int(
                options.get(CONF_FAN_FORCED_MEDIUM, DEFAULT_FAN_FORCED_MEDIUM)
            ),
        )

    def forced_speed(self, preset: str) -> int:
        """Fan speed % of a forced run preset (night / min / medium / max)."""
        return {
            "night": self.night,
            "min": self.forced_min,
            "medium": self.forced_medium,
            "max": self.max,
        }[preset]


def is_heating(data: ClimaData) -> bool | None:
    """Direction of the regulation: True heating, False cooling, None unknown."""
    if data.cooling_mode or (not data.heating_mode and data.season == SEASON_SUMMER):
        return False
    if data.heating_mode or data.season == SEASON_WINTER:
        return True
    return None  # automatic season and no active mode yet


def demand(
    data: ClimaData, room: float | None = None, setpoint: float | None = None
) -> float:
    """How far the room is from the set point, in the direction to act (K, >= 0).

    Without arguments the unit's own AIR probe and set point are used.
    """
    if room is None:
        room = data.air_temperature
    if setpoint is None:
        setpoint = data.setpoint_effective or data.setpoint
    if room is None or setpoint is None:
        return 0.0
    heating = is_heating(data)
    if heating is False:
        return max(0.0, room - setpoint)
    if heating is True:
        return max(0.0, setpoint - room)
    return 0.0


def fan_target(
    data: ClimaData,
    settings: FanSettings,
    *,
    forced_preset: str | None = None,
    room_demand: float | None = None,
) -> int:
    """Fan speed % the supervisor should command now.

    forced_preset: the unit is in a forced run with this preset.
    room_demand: demand measured on an external sensor (default: AIR probe).
    """
    if not data.is_on:
        return FAN_OFF
    if forced_preset is not None:
        return settings.forced_speed(forced_preset)
    program = data.program
    if program == "silent":
        return settings.silent
    if program == "night":
        return settings.night
    if program == "max":
        return settings.max
    # auto: proportional to the distance from the set point, ramped
    if room_demand is None:
        room_demand = demand(data)
    ratio = min(1.0, room_demand / settings.auto_band)
    target = round(settings.auto_min + (settings.auto_max - settings.auto_min) * ratio)
    current = data.supervisor_fan
    if current is None or not settings.auto_min <= current <= settings.auto_max:
        return target  # first run, or coming from a fixed program
    return max(current - FAN_STEP, min(current + FAN_STEP, target))


def needs_write(
    data: ClimaData, target: int, settings: FanSettings, *, fixed: bool = False
) -> bool:
    """Whether 267/268 must be rewritten to reach the target.

    fixed: the target is a fixed speed (e.g. a forced run preset).
    """
    current = data.supervisor_fan
    other = data.raw.get(268)
    if current is None or (other is not None and other != current):
        return True
    if current == target:
        return False
    if fixed or not data.is_on or data.program != "auto":
        return True  # fixed speeds are applied exactly
    # auto: skip tiny adjustments, but always reach the limits of the range
    return abs(current - target) >= FAN_DEADBAND or target in (
        settings.auto_min,
        settings.auto_max,
    )


def _limits(data: ClimaData) -> tuple[float, float]:
    low = data.setpoint_min or DEFAULT_SP_MIN
    high = data.setpoint_max or DEFAULT_SP_MAX
    return min(low, high), max(low, high)


def clamp_setpoint(data: ClimaData, value: float) -> float:
    """Keep a set point within the unit limits (registers 202/203)."""
    low, high = _limits(data)
    return round(max(low, min(high, value)), 1)


def forced_heating(data: ClimaData, room: float | None, target: float | None) -> bool:
    """Direction of a forced run: from the season, else from the temperatures."""
    heating = is_heating(data)
    if heating is not None:
        return heating
    # Automatic season with no active mode: warm water means heating.
    water = data.water_temperature
    air = room if room is not None else data.air_temperature
    if water is not None and air is not None:
        return water >= air
    if target is not None and air is not None:
        return air <= target
    return True


def unit_setpoint(
    data: ClimaData,
    target: float,
    *,
    room: float | None = None,
    forced: bool = False,
) -> float | None:
    """Set point to write to the unit (231) so it regulates as requested.

    target: set point wanted by the user, on the room temperature.
    room: external room temperature (None: the unit's AIR probe is used).
    forced: the unit must run regardless of the temperature.
    Returns None when the unit must not be driven (missing data).
    """
    if forced:
        low, high = _limits(data)
        return high if forced_heating(data, room, target) else low
    if room is None:
        return clamp_setpoint(data, target)
    air = data.air_temperature
    if air is None:
        return None
    return clamp_setpoint(data, target + air - room)


def setpoint_to_write(
    data: ClimaData, current: float | None, desired: float, *, exact: bool = False
) -> float | None:
    """Value to write to 231, or None when the unit set point can stay.

    exact: the desired value is applied as is (user set point, forced run).
    Otherwise it is a compensated set point, which follows two sensors and
    changes all the time: it is rounded to SETPOINT_STEP and rewritten only
    when it moves at least SETPOINT_DEADBAND, to limit the writes to the unit.
    """
    if exact:
        if current is not None and abs(current - desired) < 0.05:
            return None
        return desired
    if current is not None and abs(current - desired) < SETPOINT_DEADBAND:
        return None
    value = clamp_setpoint(data, round(desired / SETPOINT_STEP) * SETPOINT_STEP)
    return None if value == current else value
