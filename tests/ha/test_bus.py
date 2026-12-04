"""Listen-only multizone bus entries, end to end in Home Assistant."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.irsap_clima import config_flow
from custom_components.irsap_clima.bus import async_probe
from custom_components.irsap_clima.const import DOMAIN

CAPTURE = Path(__file__).parents[1] / "fixtures/multizona_bus.txt"


def _capture() -> bytes:
    out = bytearray()
    for line in CAPTURE.read_text().splitlines():
        out.extend(bytes.fromhex("".join(line.split()[1:])))
    return bytes(out)


class FakeBusGateway:
    """A transparent gateway that replays a capture to each client."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.received = bytearray()
        self.port = 0
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def _client(self, reader, writer) -> None:
        self._writers.append(writer)
        writer.write(self.data)
        await writer.drain()
        try:
            while chunk := await reader.read(100):
                self.received.extend(chunk)
        except ConnectionError:
            pass

    async def stop(self) -> None:
        for writer in self._writers:
            writer.close()
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Enable custom integrations."""
    return


@pytest.fixture
async def gateway(socket_enabled):
    gw = FakeBusGateway(_capture())
    await gw.start()
    yield gw
    await gw.stop()


async def _start_bus_flow(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "bus"}
    )


def _value(hass: HomeAssistant, entry_id: str, key: str) -> str | None:
    ent_reg = er.async_get(hass)
    entity_id = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{entry_id}_{key}"
    ) or ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{entry_id}_{key}")
    if entity_id is None:
        return None
    state = hass.states.get(entity_id)
    return None if state is None else state.state


async def test_bus_entry(hass: HomeAssistant, gateway: FakeBusGateway) -> None:
    result = await _start_bus_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "127.0.0.1", CONF_PORT: gateway.port, CONF_NAME: "Piano primo"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    entry_id = result["result"].entry_id
    for _ in range(100):
        await hass.async_block_till_done()
        if _value(hass, entry_id, "zone4_zone_on") == "on":
            break
        await asyncio.sleep(0.02)

    # zones (CNT panels 11-14; 15 and 16 never answer)
    assert _value(hass, entry_id, "zone1_zone_temperature") == "19.0"
    assert _value(hass, entry_id, "zone2_zone_temperature") == "19.5"
    assert _value(hass, entry_id, "zone4_zone_temperature") == "17.0"
    assert _value(hass, entry_id, "zone1_zone_setpoint") == "17.0"
    assert _value(hass, entry_id, "zone4_zone_program") == "silent"
    assert _value(hass, entry_id, "zone5_zone_temperature") is None
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)
    assert len(devices) == 5  # controller + 4 zones

    # the unit, as commanded by the controller
    assert _value(hass, entry_id, "bus_season") == "winter"
    assert _value(hass, entry_id, "bus_unit_setpoint") == "5.0"
    assert _value(hass, entry_id, "bus_water_temperature") == "18.5"
    assert _value(hass, entry_id, "bus_supervisor_fan") == "100"
    assert _value(hass, entry_id, "bus_unit_on") == "on"

    # read only: no register services, no options, nothing transmitted
    entry = hass.config_entries.async_get_entry(entry_id)
    assert not config_flow.IrsapClimaConfigFlow.async_supports_options_flow(entry)
    listener = entry.runtime_data.listener
    assert await hass.config_entries.async_unload(entry_id)
    assert listener._task is None  # stopped with the entry
    assert gateway.received == b""


async def test_bus_errors(hass: HomeAssistant, gateway: FakeBusGateway) -> None:
    result = await _start_bus_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: 1, CONF_NAME: "x"}
    )
    assert result["errors"] == {"base": "cannot_connect"}

    gateway.data = b""  # connected, but silent bus

    async def quick_probe(host, port):
        return await async_probe(host, port, seconds=0.3)

    with patch.object(config_flow, "async_probe", quick_probe):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: "127.0.0.1", CONF_PORT: gateway.port, CONF_NAME: "x"},
        )
    assert result["errors"] == {"base": "no_traffic"}


async def test_set_zone_needs_a_value(
    hass: HomeAssistant, gateway: FakeBusGateway
) -> None:
    from homeassistant.exceptions import ServiceValidationError

    result = await _start_bus_flow(hass)
    await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "127.0.0.1", CONF_PORT: gateway.port, CONF_NAME: "x"},
    )
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "set_zone", {"zone": 2}, blocking=True)
    assert gateway.received == b""


sys.path.insert(0, str(Path(__file__).parents[1]))
from fake_plc_bus import FakePlcBus  # noqa: E402


@pytest.fixture
async def plc(socket_enabled):
    fake = FakePlcBus()
    fake.port = await fake.start()
    yield fake
    await fake.stop()


async def test_zone_thermostat(hass: HomeAssistant, plc: FakePlcBus) -> None:
    result = await _start_bus_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "127.0.0.1", CONF_PORT: plc.port, CONF_NAME: "Piano primo"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    entry_id = result["result"].entry_id
    entity_id = None
    for _ in range(100):
        await hass.async_block_till_done()
        entity_id = er.async_get(hass).async_get_entity_id(
            "climate", DOMAIN, f"{entry_id}_zone2_zone_climate"
        )
        if entity_id and hass.states.get(entity_id).state not in (
            "unavailable",
            "unknown",
        ):
            break
        await asyncio.sleep(0.02)
    state = hass.states.get(entity_id)
    assert state.state == "heat"  # zone on, winter on the controller
    assert state.attributes["hvac_modes"] == ["off", "heat"]
    assert state.attributes["current_temperature"] == 19.4
    assert state.attributes["temperature"] == 17.0
    assert state.attributes["fan_mode"] == "min"

    async def call(service: str, **data) -> None:
        await hass.services.async_call(
            "climate", service, {"entity_id": entity_id, **data}, blocking=True
        )
        await hass.async_block_till_done()

    await call("set_temperature", temperature=18.5)
    assert plc.setpoint == 185
    await call("set_fan_mode", fan_mode="night")
    assert plc.prg == 0x02
    await call("turn_off")
    assert plc.prg == 0x82  # standby, preset kept
    assert hass.states.get(entity_id).state == "off"
    await call("set_hvac_mode", hvac_mode="heat")
    assert plc.prg == 0x02
    await hass.services.async_call(
        DOMAIN, "set_zone", {"zone": 2, "preset": "max"}, blocking=True
    )
    assert plc.prg == 0x03
    assert plc.writes_outside_window == 0  # always in the controller's pauses

    # the unit's own state, read by us in the same pauses
    coordinator = hass.config_entries.async_get_entry(entry_id).runtime_data
    coordinator._async_start_poll()
    await coordinator._poll_task
    await hass.async_block_till_done()
    assert sorted(plc.reads) == [8, 9, 15, 104, 105]
    assert _value(hass, entry_id, "bus_water_valve") == "on"
    assert _value(hass, entry_id, "bus_heat_request") == "on"
    assert _value(hass, entry_id, "bus_cooling_request") == "off"
    assert _value(hass, entry_id, "bus_running") == "on"
    assert _value(hass, entry_id, "bus_alarm") == "off"
    assert _value(hass, entry_id, "bus_fan_speed") == "45"
    assert plc.writes_outside_window == 0
    assert await hass.config_entries.async_unload(entry_id)


def test_every_bus_entity_has_a_translated_name() -> None:
    import json

    from custom_components.irsap_clima import bus_entities

    root = Path(__file__).parents[2] / "custom_components/irsap_clima"
    strings = json.loads((root / "strings.json").read_text())["entity"]
    for d in bus_entities.UNIT_SENSORS + bus_entities.ZONE_SENSORS:
        assert "name" in strings["sensor"][d.translation_key], d.key
    for d in bus_entities.UNIT_BINARY + bus_entities.ZONE_BINARY:
        assert "name" in strings["binary_sensor"][d.translation_key], d.key
