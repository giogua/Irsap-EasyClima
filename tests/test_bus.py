"""Listen-only decoding of an EasyClima multizone bus."""

from __future__ import annotations

import asyncio
import importlib
import random
import struct
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
if "irsap_clima_pkg" not in sys.modules:
    pkg = types.ModuleType("irsap_clima_pkg")
    pkg.__path__ = [str(ROOT / "custom_components/irsap_clima")]
    sys.modules["irsap_clima_pkg"] = pkg
bus = importlib.import_module("irsap_clima_pkg.bus")

CAPTURE = Path(__file__).parent / "fixtures/multizona_bus.txt"
sys.path.insert(0, str(Path(__file__).parent))
from fake_plc_bus import FakePlcBus  # noqa: E402


def capture_bytes() -> bytes:
    """The bytes of a real capture (one line per gateway packet)."""
    out = bytearray()
    for line in CAPTURE.read_text().splitlines():
        parts = line.split()
        out.extend(bytes.fromhex("".join(parts[1:])))
    return bytes(out)


def decode(chunks) -> bus.BusState:
    parser, state = bus.RtuStreamParser(), bus.BusState()
    for chunk in chunks:
        for frame in parser.feed(chunk):
            state.apply(frame)
    return state


def check(state: bus.BusState) -> None:
    # zone panels: room temperature and set point
    assert [state.value(u, 0) for u in (11, 12, 13, 14)] == [190, 195, 186, 170]
    assert [state.value(u, 231) for u in (11, 12, 13, 14)] == [170] * 4
    assert state.value(14, 201) == 1
    assert state.zones() == [1, 2, 3, 4]  # CNT 15 and 16 never answer
    # the unit, as polled and commanded by the controller
    assert state.value(1, 233) == 3  # winter
    assert state.value(1, 231) == 50  # 5.0 °C: no heat request
    assert state.value(1, 201) == 3
    assert state.value(1, 224) == 0  # written by the controller
    assert state.value(1, 267) == 100
    assert state.value(1, 1) == 185


def test_capture_decodes():
    check(decode([capture_bytes()]))


def test_decoding_does_not_depend_on_packet_boundaries():
    data, rng = capture_bytes(), random.Random(1)
    chunks, i = [], 0
    while i < len(data):
        n = rng.randint(1, 13)
        chunks.append(data[i : i + n])
        i += n
    check(decode(chunks))


def test_resynchronises_after_noise():
    data = capture_bytes()
    noisy = b"\x00\xff\x13\x37" + data[:200] + b"\xaa\x55\x01" + data[200:]
    check(decode([noisy]))


async def test_listener_never_writes_and_reports_changes():
    received = bytearray()
    data = capture_bytes()

    async def gateway(reader, writer):
        writer.write(data)
        await writer.drain()
        try:
            while chunk := await reader.read(100):
                received.extend(chunk)
        except ConnectionError:
            pass

    server = await asyncio.start_server(gateway, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    changes = []
    listener = bus.BusListener("127.0.0.1", port, lambda: changes.append(1))
    listener.start()
    for _ in range(100):
        await asyncio.sleep(0.02)
        if listener.state.value(1, 1) is not None:
            break
    check(listener.state)
    assert listener.connected and changes
    assert await bus.async_probe("127.0.0.1", port) >= 4
    await listener.stop()
    server.close()
    await server.wait_closed()
    assert received == b""  # nothing was ever transmitted on the bus


async def test_probe_unreachable():
    with pytest.raises(OSError):
        await bus.async_probe("127.0.0.1", 1)


async def _listener_on(fake: FakePlcBus) -> bus.BusListener:
    port = await fake.start()
    listener = bus.BusListener("127.0.0.1", port, lambda: None)
    listener.start()
    for _ in range(100):
        await asyncio.sleep(0.02)
        if listener.state.value(12, 201) is not None and listener.absent_units():
            break
    return listener


async def test_zone_write_in_free_window():
    fake = FakePlcBus()
    listener = await _listener_on(fake)
    try:
        assert listener.absent_units() == {15}
        await listener.async_write(12, 231, 175, timeout=5)
        assert fake.setpoint == 175
        assert listener.state.value(12, 231) == 175
        await listener.async_write(12, 201, 1 | 0x80, timeout=5)
        assert fake.prg == 0x81
        assert len(fake.received) == 2
        assert fake.writes_outside_window == 0
    finally:
        await listener.stop()
        await fake.stop()


async def test_writes_are_restricted():
    fake = FakePlcBus()
    listener = await _listener_on(fake)
    try:
        for unit, reg, value in (
            (1, 231, 200),  # the unit: driven by the controller only
            (15, 231, 200),  # never heard
            (12, 233, 3),  # season: not a zone register
            (12, 231, 350),  # 35 °C: out of range
        ):
            with pytest.raises(bus.BusWriteError):
                await listener.async_write(unit, reg, value, timeout=1)
        assert fake.received == []
    finally:
        await listener.stop()
        await fake.stop()


async def test_no_free_window_no_write():
    fake = FakePlcBus(poll_absent=False)
    listener = await _listener_on(fake)
    try:
        with pytest.raises(bus.BusWriteError, match="no free window"):
            await listener.async_write(12, 231, 175, timeout=0.5)
        await asyncio.sleep(0.2)
        assert fake.received == []
        assert listener._queue == []
    finally:
        await listener.stop()
        await fake.stop()


async def test_unit_state_reads_in_free_windows():
    fake = FakePlcBus()
    listener = await _listener_on(fake)
    for _ in range(100):  # the unit answers the controller's season poll
        await asyncio.sleep(0.02)
        if 1 in listener.state.last_seen:
            break
    try:
        assert await listener.async_read(1, 9, timeout=5) == 0b1001
        assert await listener.async_read(1, 15, timeout=5) == 45
        assert listener.state.value(1, 9) == 0b1001
        assert listener.state.age(1, 15) < 5
        assert fake.reads == [9, 15]
        assert fake.writes_outside_window == 0
        for unit, reg in ((1, 231), (1, 201), (12, 9)):  # not allowed
            with pytest.raises(bus.BusWriteError):
                await listener.async_read(unit, reg, timeout=1)
        assert fake.reads == [9, 15]
    finally:
        await listener.stop()
        await fake.stop()
