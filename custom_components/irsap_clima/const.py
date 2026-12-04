"""Constants for the Irsap CLIMA integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "irsap_clima"

MANUFACTURER: Final = "Irsap"
DEFAULT_MODEL: Final = "CLIMA"
DEFAULT_NAME: Final = "CLIMA"
DEFAULT_PORT: Final = 502
DEFAULT_UNIT: Final = 1

CONF_UNIT: Final = "unit_id"
CONF_FRAMING: Final = "framing"
DEFAULT_FRAMING: Final = "tcp"
CONF_SCAN_INTERVAL: Final = "scan_interval"
DEFAULT_SCAN_INTERVAL: Final = 30
MIN_SCAN_INTERVAL: Final = 10

# Fan regulation (config entry options), percent
CONF_FAN_AUTO_MIN: Final = "fan_auto_min"
CONF_FAN_AUTO_MAX: Final = "fan_auto_max"
CONF_FAN_AUTO_BAND: Final = "fan_auto_band"
CONF_FAN_SILENT: Final = "fan_silent"
CONF_FAN_NIGHT: Final = "fan_night"
CONF_FAN_MAX: Final = "fan_max"
DEFAULT_FAN_AUTO_MIN: Final = 20
DEFAULT_FAN_AUTO_MAX: Final = 70
DEFAULT_FAN_AUTO_BAND: Final = 2.0  # K from the set point to reach the max
DEFAULT_FAN_SILENT: Final = 35
DEFAULT_FAN_NIGHT: Final = 20
DEFAULT_FAN_MAX: Final = 100
FAN_OFF: Final = 20  # written when the unit is switched off, like the EasyClima panel

# Forced run: the unit runs regardless of the thermal demand, at a preset speed
CONF_FAN_FORCED_MIN: Final = "fan_forced_min"
CONF_FAN_FORCED_MEDIUM: Final = "fan_forced_medium"
DEFAULT_FAN_FORCED_MIN: Final = 35
DEFAULT_FAN_FORCED_MEDIUM: Final = 60
FORCED_PRESETS: Final = ("night", "min", "medium", "max")
DEFAULT_FORCED_PRESET: Final = "medium"

# External room temperature sensor (config entry option, entity id)
CONF_TEMPERATURE_SENSOR: Final = "temperature_sensor"
# The compensated set point is written in steps of SETPOINT_STEP and only
# once the exact value is SETPOINT_DEADBAND away from the unit one (a margin
# over half a step, so it does not flip between two steps at every poll), °C
SETPOINT_STEP: Final = 0.5
SETPOINT_DEADBAND: Final = 0.35

# Kind of config entry: a unit we supervise, or a multizone bus we listen to
CONF_MODE: Final = "mode"
MODE_UNIT: Final = "unit"
MODE_BUS: Final = "bus"
DEFAULT_BUS_PORT: Final = 4196
