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


def _rtu(unit: int, body: bytes) -> bytes:
    frame = bytes([unit]) + body
    return frame + bus.crc16(frame).to_bytes(2, "little")


class FakePlcBus:
    """A transparent gateway on a bus where a controller polls zone panels.

    The controller polls CNT 12 (present, set point 170) and CNT 15 (absent:
    no answer).  A write from the client is answered with the panel's echo.
    """

    def __init__(self, poll_absent: bool = True) -> None:
        self.poll_absent = poll_absent
        self.setpoint = 170
        self.prg = 1
        self.received: list[tuple[float, bytes]] = []
        self.last_absent_poll: float | None = None
        self.writes_outside_window = 0
        self._tasks: list[asyncio.Task] = []
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _client(self, reader, writer) -> None:
        self._writers.append(writer)
        self._tasks.append(asyncio.create_task(self._plc(writer)))
        loop = asyncio.get_running_loop()
        try:
            while data := await reader.read(100):
                now = loop.time()
                self.received.append((now, data))
                if self.last_absent_poll is None or now - self.last_absent_poll > 0.1:
                    self.writes_outside_window += 1
                unit, fc, reg, value = struct.unpack(">BBHH", data[:6])
                assert fc == 6 and bus.crc16(data[:6]) == int.from_bytes(
                    data[6:8], "little"
                )
                if reg == 231:
                    self.setpoint = value
                elif reg == 201:
                    self.prg = value
                writer.write(data)  # the panel echoes the write
        except (ConnectionError, struct.error):
            pass

    async def _plc(self, writer) -> None:
        loop = asyncio.get_running_loop()
        while True:
            for reg in (231, 201):
                value = self.setpoint if reg == 231 else self.prg
                writer.write(_rtu(12, struct.pack(">BHH", 3, reg, 1)))
                writer.write(_rtu(12, struct.pack(">BBH", 3, 2, value)))
                await asyncio.sleep(0.02)
            if self.poll_absent:
                writer.write(_rtu(15, struct.pack(">BHH", 3, 231, 1)))
                self.last_absent_poll = loop.time()
                await asyncio.sleep(0.15)  # controller waiting for CNT 15
            await asyncio.sleep(0.02)

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for writer in self._writers:
            writer.close()
        self.server.close()
        await self.server.wait_closed()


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
