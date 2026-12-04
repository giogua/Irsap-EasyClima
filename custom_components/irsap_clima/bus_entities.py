"""Entities of a listen-only multizone bus entry (read only)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTemperature
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .bus import (
    PRG_STANDBY,
    PROGRAMS,
    REG_AIR,
    REG_PRG,
    REG_SEASON,
    REG_SETPOINT,
    REG_SUP_FAN,
    REG_WATER,
    SEASONS,
    UNIT_CLIMA,
    ZONE_FIRST,
    BusState,
)
from .bus_coordinator import IrsapBusCoordinator
from .const import DOMAIN, MANUFACTURER

ValueFn = Callable[[BusState, int], Any]


def _tenths(register: int) -> ValueFn:
    def get(state: BusState, unit: int) -> float | None:
        raw = state.value(unit, register)
        if raw is None:
            return None
        if raw >= 0x8000:
            raw -= 0x10000
        if not -400 <= raw <= 1200:  # probe absent or broken
            return None
        return raw / 10

    return get


def _raw(register: int) -> ValueFn:
    return lambda state, unit: state.value(unit, register)


def _program(state: BusState, unit: int) -> str | None:
    raw = state.value(unit, REG_PRG)
    return None if raw is None else PROGRAMS[raw & 0x03]


def _season(state: BusState, unit: int) -> str | None:
    raw = state.value(unit, REG_SEASON)
    return None if raw is None else SEASONS.get(raw)


def _is_on(state: BusState, unit: int) -> bool | None:
    raw = state.value(unit, REG_PRG)
    return None if raw is None else not raw & PRG_STANDBY


@dataclass(frozen=True, kw_only=True)
class BusSensorDescription(SensorEntityDescription):
    """Sensor read from one register of one device."""

    value_fn: ValueFn
    polled: int | None = None  # register we read ourselves: fresh or unavailable


@dataclass(frozen=True, kw_only=True)
class BusBinaryDescription(BinarySensorEntityDescription):
    """Binary sensor read from one register of one device."""

    value_fn: Callable[[BusState, int], bool | None]
    polled: int | None = None


def _bit(register: int, mask: int, invert: bool = False):
    def get(state: BusState, unit: int) -> bool | None:
        raw = state.value(unit, register)
        if raw is None:
            return None
        return not raw & mask if invert else bool(raw & mask)

    return get


REG_OUT, REG_STAT, REG_FAN, REG_ALARMS, REG_SP_REAL = 9, 104, 15, 105, 8


def _temperature(key: str, register: int, **kw: Any) -> BusSensorDescription:
    kw.setdefault("state_class", SensorStateClass.MEASUREMENT)
    kw.setdefault("translation_key", key)
    return BusSensorDescription(
        key=key,
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
        value_fn=_tenths(register),
        **kw,
    )


ZONE_SENSORS = (
    _temperature("zone_temperature", REG_AIR),
    _temperature("zone_setpoint", REG_SETPOINT, state_class=None),
    BusSensorDescription(
        key="zone_program",
        translation_key="zone_program",
        device_class=SensorDeviceClass.ENUM,
        options=list(PROGRAMS.values()),
        value_fn=_program,
    ),
)
ZONE_BINARY = (
    BusBinaryDescription(key="zone_on", translation_key="zone_on", value_fn=_is_on),
)
UNIT_SENSORS = (
    _temperature("bus_unit_setpoint", REG_SETPOINT, state_class=None),
    _temperature("bus_water_temperature", REG_WATER),
    BusSensorDescription(
        key="bus_season",
        translation_key="bus_season",
        device_class=SensorDeviceClass.ENUM,
        options=list(SEASONS.values()),
        value_fn=_season,
    ),
    BusSensorDescription(
        key="bus_supervisor_fan",
        translation_key="bus_supervisor_fan",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_raw(REG_SUP_FAN),
    ),
)
UNIT_SENSORS += (
    BusSensorDescription(
        key="bus_fan_speed",
        translation_key="fan_speed",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_raw(REG_FAN),
        polled=REG_FAN,
    ),
    _temperature(
        "bus_effective_setpoint",
        REG_SP_REAL,
        translation_key="effective_setpoint",
        state_class=None,
        entity_category=EntityCategory.DIAGNOSTIC,
        polled=REG_SP_REAL,
    ),
)
UNIT_BINARY = (
    BusBinaryDescription(
        key="bus_unit_on", translation_key="bus_unit_on", value_fn=_is_on
    ),
    BusBinaryDescription(
        key="bus_running",
        translation_key="running",
        device_class=BinarySensorDeviceClass.RUNNING,
        value_fn=_bit(REG_STAT, 1 << 11, invert=True),
        polled=REG_STAT,
    ),
    BusBinaryDescription(
        key="bus_water_valve",
        translation_key="water_valve",
        device_class=BinarySensorDeviceClass.OPENING,
        value_fn=_bit(REG_OUT, 1 << 0),
        polled=REG_OUT,
    ),
    BusBinaryDescription(
        key="bus_heat_request",
        translation_key="heat_request",
        device_class=BinarySensorDeviceClass.HEAT,
        value_fn=_bit(REG_OUT, 1 << 3),
        polled=REG_OUT,
    ),
    BusBinaryDescription(
        key="bus_cooling_request",
        translation_key="cooling_request",
        value_fn=_bit(REG_OUT, 1 << 2),
        polled=REG_OUT,
    ),
    BusBinaryDescription(
        key="bus_alarm",
        translation_key="alarm",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda state, unit: (
            None if (raw := state.value(unit, REG_ALARMS)) is None else raw != 0
        ),
        polled=REG_ALARMS,
    ),
)


def controller_device(entry: ConfigEntry) -> DeviceInfo:
    """The multizone controller: the unit and the bus as a whole."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title,
        manufacturer=MANUFACTURER,
        model="EasyClima Multizona",
    )


def zone_device(entry: ConfigEntry, zone: int) -> DeviceInfo:
    """One device per zone (CNT panel)."""
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}_zone{zone}")},
        translation_key="zone",
        translation_placeholders={"zone": str(zone)},
        manufacturer=MANUFACTURER,
        model="CNT",
        via_device=(DOMAIN, entry.entry_id),
    )


class BusEntity(CoordinatorEntity[IrsapBusCoordinator]):
    """An entity fed by one device heard on the bus."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: IrsapBusCoordinator,
        description: EntityDescription,
        unit: int,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._unit = unit
        entry = coordinator.config_entry
        if unit == UNIT_CLIMA:
            self._attr_unique_id = f"{entry.entry_id}_{description.key}"
            self._attr_device_info = controller_device(entry)
        else:
            zone = unit - ZONE_FIRST + 1
            self._attr_unique_id = f"{entry.entry_id}_zone{zone}_{description.key}"
            self._attr_device_info = zone_device(entry, zone)

    @property
    def available(self) -> bool:
        """Available while the device keeps answering on the bus."""
        polled = getattr(self.entity_description, "polled", None)
        if polled is not None:
            return self.coordinator.register_fresh(self._unit, polled)
        return self.coordinator.device_alive(self._unit)


class BusSensor(BusEntity, SensorEntity):
    """A sensor heard on the bus."""

    entity_description: BusSensorDescription

    @property
    def native_value(self) -> Any:
        """Value from the last frames heard."""
        return self.entity_description.value_fn(self.coordinator.data, self._unit)


class BusBinarySensor(BusEntity, BinarySensorEntity):
    """A binary sensor heard on the bus."""

    entity_description: BusBinaryDescription

    @property
    def is_on(self) -> bool | None:
        """Value from the last frames heard."""
        return self.entity_description.value_fn(self.coordinator.data, self._unit)


class BusRegistersSensor(CoordinatorEntity[IrsapBusCoordinator], SensorEntity):
    """Diagnostic: every register heard, per device address."""

    _attr_has_entity_name = True
    _attr_translation_key = "bus_registers"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: IrsapBusCoordinator) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_bus_registers"
        self._attr_device_info = controller_device(entry)

    @property
    def available(self) -> bool:
        """Available while connected to the gateway."""
        return self.coordinator.listener.connected

    @property
    def native_value(self) -> int:
        """Number of devices that answered on the bus."""
        return len(self.coordinator.data.last_seen)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Registers by device address."""
        state = self.coordinator.data
        return {
            "frames": state.frames,
            **{
                f"unit_{unit}": {str(r): v for r, v in sorted(regs.items())}
                for unit, regs in sorted(state.registers.items())
            },
        }


def _zones_setup(
    coordinator: IrsapBusCoordinator,
    async_add_entities: AddConfigEntryEntitiesCallback,
    factory: Callable[[int], list[Any]],
) -> None:
    """Add a zone's entities when its CNT panel is first heard."""
    added: set[int] = set()

    @callback
    def add_new() -> None:
        new = [z for z in coordinator.data.zones() if z not in added]
        entities: list[Any] = []
        for zone in new:
            added.add(zone)
            entities.extend(factory(ZONE_FIRST + zone - 1))
        if entities:
            async_add_entities(entities)

    add_new()
    coordinator.config_entry.async_on_unload(coordinator.async_add_listener(add_new))


async def async_setup_bus_sensors(
    coordinator: IrsapBusCoordinator,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Sensors of the unit, of the bus and of each zone."""
    async_add_entities(
        [BusSensor(coordinator, d, UNIT_CLIMA) for d in UNIT_SENSORS]
        + [BusRegistersSensor(coordinator)]
    )
    _zones_setup(
        coordinator,
        async_add_entities,
        lambda unit: [BusSensor(coordinator, d, unit) for d in ZONE_SENSORS],
    )


async def async_setup_bus_binary_sensors(
    coordinator: IrsapBusCoordinator,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Binary sensors of the unit and of each zone."""
    async_add_entities(BusBinarySensor(coordinator, d, UNIT_CLIMA) for d in UNIT_BINARY)
    _zones_setup(
        coordinator,
        async_add_entities,
        lambda unit: [BusBinarySensor(coordinator, d, unit) for d in ZONE_BINARY],
    )
