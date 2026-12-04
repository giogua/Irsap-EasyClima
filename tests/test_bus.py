"""Listen-only decoding of an EasyClima multizone bus."""

from __future__ import annotations

import asyncio
import importlib
import random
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
