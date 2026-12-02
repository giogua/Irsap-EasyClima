"""Fan speed and set point regulation (pure logic)."""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
if "irsap_clima_pkg" not in sys.modules:
    pkg = types.ModuleType("irsap_clima_pkg")
    pkg.__path__ = [str(ROOT / "custom_components/irsap_clima")]
    sys.modules["irsap_clima_pkg"] = pkg
api = importlib.import_module("irsap_clima_pkg.api")
fan = importlib.import_module("irsap_clima_pkg.regulation")

S = fan.FanSettings()  # auto 20-70 % over 2 K, silent 35, night 20, max 100


def data(air=22.0, sp=24.0, season=5, stat=0, prg=0, f267=80, f268=None, water=None):
    d = api.ClimaData()
    d.raw.update(
        {
            0: round(air * 10),
            231: round(sp * 10),
            8: round(sp * 10),
            233: season,
            104: stat,
            201: prg,
            267: f267,
            268: f267 if f268 is None else f268,
            202: 160,
            203: 280,
        }
    )
    if water is not None:
        d.raw[1] = round(water * 10)
    return d


def test_off_uses_minimum():
    assert fan.fan_target(data(prg=0x80), S) == 20


@pytest.mark.parametrize(("prg", "speed"), [(1, 35), (2, 20), (3, 100)])
def test_fixed_programs(prg, speed):
    d = data(prg=prg)
    assert fan.fan_target(d, S) == speed
    assert fan.needs_write(d, speed, S)  # 80 -> fixed speed, applied exactly


def test_auto_cooling_proportional_and_ramped():
    # 1 K above the set point in summer: half way, 45 %
    assert fan.fan_target(data(air=25.0, f267=100), S) == 45  # from outside the range
    assert fan.fan_target(data(air=25.0, f267=30), S) == 35  # ramp: +5 per poll
    assert fan.fan_target(data(air=25.0, f267=44), S) == 45
    # far from the set point: maximum
    assert fan.fan_target(data(air=30.0, f267=70), S) == 70
    # satisfied: back down to the minimum, ramped
    assert fan.fan_target(data(air=23.0, f267=50), S) == 45


def test_auto_heating_and_auto_season():
    winter = data(air=19.0, sp=21.0, season=3, f267=20)
    assert fan.fan_target(winter, S) == 25  # 2 K below: max, ramped from 20
    # automatic season: direction from the active mode bits
    assert fan.demand(data(air=19.0, sp=21.0, season=0, stat=0b10)) == 2.0
    assert fan.demand(data(air=19.0, sp=21.0, season=0, stat=0)) == 0.0


def test_deadband_and_limits():
    assert not fan.needs_write(data(f267=45), 46, S)
    assert fan.needs_write(data(f267=45), 48, S)
    assert fan.needs_write(data(f267=21), 20, S)  # always reach the minimum
    assert fan.needs_write(data(f267=45, f268=40), 45, S)  # registers disagree


def test_options():
    s = fan.FanSettings.from_options({"fan_auto_min": 60, "fan_auto_max": 30})
    assert (s.auto_min, s.auto_max) == (30, 60)


@pytest.mark.parametrize(
    ("preset", "speed"), [("night", 20), ("min", 35), ("medium", 60), ("max", 100)]
)
def test_forced_presets(preset, speed):
    d = data(prg=0, f267=50)  # auto program: the forced preset wins
    assert fan.fan_target(d, S, forced_preset=preset) == speed
    assert fan.needs_write(d, speed, S, fixed=True)
    # switched off: minimum, as usual
    assert fan.fan_target(data(prg=0x80), S, forced_preset="max") == 20


def test_auto_fan_follows_the_room_demand():
    # unit probe at the set point, room 2 K above it in summer: maximum
    d = data(air=24.0, sp=24.0, f267=100)
    assert fan.fan_target(d, S) == 20
    assert fan.fan_target(d, S, room_demand=fan.demand(d, 26.0, 24.0)) == 70


def test_compensated_setpoint():
    # summer, target 24, unit probe 22 (cold spot), room 25: the unit must see
    # the same +1 K demand, so its set point is 22 - 1 = 21
    d = data(air=22.0, sp=24.0)
    assert fan.unit_setpoint(d, 24.0, room=25.0) == 21.0
    assert fan.demand(d, 22.0, 21.0) == fan.demand(d, 25.0, 24.0) == 1.0
    # clamped to the unit limits (16-28)
    assert fan.unit_setpoint(d, 17.0, room=25.0) == 16.0
    # no AIR probe: no compensation
    d.raw[105] = 1 << 1
    assert fan.unit_setpoint(d, 24.0, room=25.0) is None
    # without an external sensor the target is written as is
    assert fan.unit_setpoint(data(), 30.0) == 28.0


def test_forced_setpoint_direction():
    assert fan.unit_setpoint(data(season=3), 21.0, forced=True) == 28.0  # heating
    assert fan.unit_setpoint(data(season=5), 21.0, forced=True) == 16.0  # cooling
    # automatic season, no active mode: from the water temperature
    warm = data(air=20.0, season=0, water=40.0)
    cold = data(air=26.0, season=0, water=12.0)
    assert fan.unit_setpoint(warm, 21.0, forced=True) == 28.0
    assert fan.unit_setpoint(cold, 21.0, forced=True) == 16.0


def test_setpoint_steps_and_deadband():
    d = data()
    write = fan.setpoint_to_write
    # compensated: rounded to 0.5 steps, rewritten past 0.35 from the unit value
    assert write(d, 21.0, 21.3) is None
    assert write(d, 21.0, 21.36) == 21.5
    assert write(d, 21.0, 20.6) == 20.5
    assert write(d, 21.5, 21.2) is None  # hovering on the step boundary
    assert write(d, 21.5, 21.15) == 21.0
    assert write(d, None, 21.2) == 21.0
    assert write(d, 21.3, 21.66) == 21.5  # unit value off the grid
    assert write(d, 16.0, 15.2) is None  # already at the lower limit
    # exact: applied as is
    assert write(d, 21.0, 21.1, exact=True) == 21.1
    assert write(d, 21.0, 21.0, exact=True) is None
    assert write(d, None, 21.3, exact=True) == 21.3
