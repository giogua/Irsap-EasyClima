"""End-to-end tests inside Home Assistant."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

sys.path.insert(0, str(Path(__file__).parents[1]))
from fake_clima import FakeClima  # noqa: E402

DOMAIN = "irsap_clima"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Enable custom integrations."""
    return


@pytest.fixture
async def fake(socket_enabled):
    unit = FakeClima()
    await unit.start()
    yield unit
    await unit.stop()


async def _start_unit_flow(hass: HomeAssistant):
    """Open the config flow and choose to supervise a unit."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "unit"}
    )


async def _setup(hass: HomeAssistant, fake: FakeClima, unit: int = 1) -> str:
    result = await _start_unit_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: "127.0.0.1",
            CONF_PORT: fake.port,
            "unit_id": unit,
            CONF_NAME: "CLIMA",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    return result["result"].entry_id


async def test_full(hass: HomeAssistant, fake: FakeClima) -> None:
    entry_id = await _setup(hass, fake)
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)
    assert len(devices) == 1
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry_id)
    assert all(e.device_id == devices[0].id for e in entities)

    state = hass.states.get("climate.clima")
    assert state.state == "heat"
    assert state.attributes["current_temperature"] == 21.5
    assert state.attributes["temperature"] == 21.0
    assert state.attributes["hvac_action"] == "heating"
    assert state.attributes["fan_mode"] == "auto"
    assert state.attributes["min_temp"] == 16.0
    assert hass.states.get("sensor.clima_water_temperature").state == "45.2"
    assert hass.states.get("binary_sensor.clima_heat_request").state == "on"

    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": "climate.clima", "temperature": 22.5},
        blocking=True,
    )
    assert fake.regs[231] == 225
    await hass.services.async_call(
        "climate",
        "set_fan_mode",
        {"entity_id": "climate.clima", "fan_mode": "max"},
        blocking=True,
    )
    assert fake.regs[201] == 0x0103
    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": "climate.clima", "hvac_mode": "off"},
        blocking=True,
    )
    assert fake.regs[201] == 0x0183
    assert hass.states.get("climate.clima").state == "off"
    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": "climate.clima", "hvac_mode": "cool"},
        blocking=True,
    )
    assert fake.regs[233] == 5
    assert fake.regs[201] == 0x0103
    state = hass.states.get("climate.clima")
    assert state.state == "cool"
    assert state.attributes["hvac_action"] == "cooling"


async def test_errors(hass: HomeAssistant, fake: FakeClima) -> None:
    result = await _start_unit_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: "127.0.0.1",
            CONF_PORT: fake.port,
            "unit_id": 9,
            CONF_NAME: "CLIMA",
        },
    )
    assert result["errors"] == {"base": "no_response"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "127.0.0.1", CONF_PORT: 1, "unit_id": 1, CONF_NAME: "CLIMA"},
    )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_register_services(hass: HomeAssistant, fake: FakeClima) -> None:
    await _setup(hass, fake)
    await hass.services.async_call(
        DOMAIN, "write_register", {"address": 224, "value": 0}, blocking=True
    )
    assert fake.regs[224] == 0
    resp = await hass.services.async_call(
        DOMAIN,
        "read_register",
        {"address": 267, "count": 2},
        blocking=True,
        return_response=True,
    )
    assert resp == {"registers": {"267": fake.regs[267], "268": fake.regs[268]}}


async def test_reconfigure_to_rtu(hass: HomeAssistant, fake: FakeClima) -> None:
    entry_id = await _setup(hass, fake)
    entry = hass.config_entries.async_get_entry(entry_id)
    fake.framing = "rtu"  # new connections speak RTU over TCP
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry_id},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "127.0.0.1", CONF_PORT: fake.port, "unit_id": 1, "framing": "rtu"},
    )
    assert result["reason"] == "reconfigure_successful", result
    await hass.async_block_till_done()
    assert entry.data["framing"] == "rtu"
    assert hass.states.get("climate.clima").state != "unavailable"


async def test_address_change_keeps_device(
    hass: HomeAssistant, fake: FakeClima
) -> None:
    entry_id = await _setup(hass, fake)
    before = {
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
    }
    other = FakeClima()  # the same unit behind a gateway with a new address
    await other.start()
    try:
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry_id},
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: "127.0.0.1", CONF_PORT: other.port, "unit_id": 1},
        )
        assert result["reason"] == "reconfigure_successful", result
        await hass.async_block_till_done()
        devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)
        assert len(devices) == 1
        after = {
            e.entity_id
            for e in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
        }
        assert after == before
    finally:
        await other.stop()


async def test_migrate_address_keyed_registry(
    hass: HomeAssistant, fake: FakeClima
) -> None:
    """Entries created by <= 0.3.2, including duplicates from an IP change."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="CLIMA",
        unique_id=f"127.0.0.1:{fake.port}:1",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: fake.port, "unit_id": 1},
    )
    entry.add_to_hass(hass)
    dev_reg, ent_reg = dr.async_get(hass), er.async_get(hass)
    old_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "10.0.0.1:4196:1")}
    )
    ent_reg.async_get_or_create(
        "climate",
        DOMAIN,
        "10.0.0.1:4196:1_climate",
        config_entry=entry,
        device_id=old_dev.id,
        suggested_object_id="clima_original",
    )
    dup_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "10.0.0.2:4196:1")}
    )
    ent_reg.async_get_or_create(
        "climate",
        DOMAIN,
        "10.0.0.2:4196:1_climate",
        config_entry=entry,
        device_id=dup_dev.id,
        suggested_object_id="clima_original_2",
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    devices = dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
    assert [d.id for d in devices] == [old_dev.id]
    climate = [
        e
        for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)
        if e.domain == "climate"
    ]
    assert [e.entity_id for e in climate] == ["climate.clima_original"]
    assert climate[0].unique_id == f"{entry.entry_id}_climate"
    assert hass.states.get("climate.clima_original").state != "unavailable"


async def test_fan_regulation(hass: HomeAssistant, fake: FakeClima) -> None:
    # fake: winter, heating, air 21.5 over set point 21.0 -> no demand
    await _setup(hass, fake)
    assert fake.regs[267] == fake.regs[268] == 20  # auto minimum
    await hass.services.async_call(
        "climate",
        "set_fan_mode",
        {"entity_id": "climate.clima", "fan_mode": "max"},
        blocking=True,
    )
    assert fake.regs[201] & 0b11 == 3
    assert fake.regs[267] == fake.regs[268] == 100
    await hass.services.async_call(
        "climate", "turn_off", {"entity_id": "climate.clima"}, blocking=True
    )
    assert fake.regs[267] == fake.regs[268] == 20
    assert hass.states.get("climate.clima").attributes["fan_target"] == 20


def test_climate_uses_the_running_temperature_api() -> None:
    """No deprecated temperature members on Home Assistant >= 2026.11."""
    from custom_components.irsap_clima import climate

    members = vars(climate.IrsapClimaThermostat).keys()
    old = {"current_temperature", "target_temperature", "_attr_temperature_unit"}
    new = {
        "native_current_temperature",
        "native_target_temperature",
        "_attr_native_temperature_unit",
    }
    if climate.NATIVE_TEMPERATURE_API:
        assert new <= members and not old & members
    else:
        assert old <= members and not new & members


async def _set_sensor_option(hass: HomeAssistant, entry_id: str, sensor: str | None):
    result = await hass.config_entries.options.async_init(entry_id)
    user_input = {"temperature_sensor": sensor} if sensor else {}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    await hass.config_entries.async_get_entry(entry_id).runtime_data.async_refresh()
    await hass.async_block_till_done()


async def test_external_temperature_sensor(
    hass: HomeAssistant, fake: FakeClima
) -> None:
    # fake: winter, AIR probe 21.5, set point 21.0
    entry_id = await _setup(hass, fake)
    attrs = {"unit_of_measurement": "°C", "device_class": "temperature"}
    hass.states.async_set("sensor.room", "23.0", attrs)
    await _set_sensor_option(hass, entry_id, "sensor.room")

    # the unit sees the room distance from the set point: 21 + 21.5 - 23
    assert fake.regs[231] == 195
    state = hass.states.get("climate.clima")
    assert state.attributes["current_temperature"] == 23.0
    assert state.attributes["temperature"] == 21.0
    assert state.attributes["temperature_source"] == "external"
    assert state.attributes["unit_setpoint"] == 19.5

    # the climate shows the new room temperature at once
    hass.states.async_set("sensor.room", "22.0", attrs)
    await hass.async_block_till_done()
    assert hass.states.get("climate.clima").attributes["current_temperature"] == 22.0

    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": "climate.clima", "temperature": 22.5},
        blocking=True,
    )
    assert fake.regs[231] == 220  # 22.5 + 21.5 - 22
    assert hass.states.get("climate.clima").attributes["temperature"] == 22.5

    # sensor in Fahrenheit
    hass.states.async_set("sensor.room", "71.6", {**attrs, "unit_of_measurement": "°F"})
    await hass.config_entries.async_get_entry(entry_id).runtime_data.async_refresh()
    assert fake.regs[231] == 220  # 22 °C: unchanged

    # sensor unavailable: back to the AIR probe with the user's set point
    hass.states.async_set("sensor.room", "unavailable", attrs)
    await hass.config_entries.async_get_entry(entry_id).runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert fake.regs[231] == 225
    state = hass.states.get("climate.clima")
    assert state.attributes["current_temperature"] == 21.5
    assert state.attributes["temperature_source"] == "internal"

    # sensor back, then removed from the options
    hass.states.async_set("sensor.room", "23.0", attrs)
    await hass.config_entries.async_get_entry(entry_id).runtime_data.async_refresh()
    assert fake.regs[231] == 210  # 22.5 + 21.5 - 23
    await _set_sensor_option(hass, entry_id, None)
    assert fake.regs[231] == 225
    assert hass.states.get("climate.clima").attributes["temperature"] == 22.5


async def test_forced_run(hass: HomeAssistant, fake: FakeClima) -> None:
    # fake: winter, AIR probe 21.5 over the set point 21.0 -> no demand
    await _setup(hass, fake)
    await hass.services.async_call(
        "climate", "turn_off", {"entity_id": "climate.clima"}, blocking=True
    )
    assert fake.regs[201] & 0x80

    await hass.services.async_call(
        "fan",
        "turn_on",
        {"entity_id": "fan.clima_forced_run", "preset_mode": "max"},
        blocking=True,
    )
    assert not fake.regs[201] & 0x80  # switched on
    assert fake.regs[231] == 280  # heating: set point at the upper limit
    assert fake.regs[267] == fake.regs[268] == 100
    state = hass.states.get("fan.clima_forced_run")
    assert state.state == "on"
    assert state.attributes["preset_mode"] == "max"
    climate = hass.states.get("climate.clima")
    assert climate.attributes["temperature"] == 21.0  # user's set point shown
    assert climate.attributes["forced_run"] is True

    await hass.services.async_call(
        "fan",
        "set_preset_mode",
        {"entity_id": "fan.clima_forced_run", "preset_mode": "night"},
        blocking=True,
    )
    assert fake.regs[267] == fake.regs[268] == 20

    await hass.services.async_call(
        "fan", "turn_off", {"entity_id": "fan.clima_forced_run"}, blocking=True
    )
    assert fake.regs[201] & 0x80  # back to standby, as before the forced run
    assert fake.regs[231] == 210  # user's set point restored
    assert hass.states.get("fan.clima_forced_run").state == "off"


async def test_forced_run_ends_when_switched_off(
    hass: HomeAssistant, fake: FakeClima
) -> None:
    await _setup(hass, fake)
    await hass.services.async_call(
        "fan", "turn_on", {"entity_id": "fan.clima_forced_run"}, blocking=True
    )
    assert hass.states.get("fan.clima_forced_run").attributes["preset_mode"] == "medium"
    assert fake.regs[267] == 60
    await hass.services.async_call(
        "climate", "turn_off", {"entity_id": "climate.clima"}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get("fan.clima_forced_run").state == "off"
    assert fake.regs[231] == 210
    assert fake.regs[267] == 20
