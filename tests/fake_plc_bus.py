"""A simulated EasyClima multizone bus: controller polls, zone panel echoes."""

from __future__ import annotations

import asyncio
import importlib.util
import struct
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "_irsap_modbus_crc",
    Path(__file__).parents[1] / "custom_components/irsap_clima/modbus.py",
)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
crc16 = _mod.crc16


def bus_crc_ok(data: bytes) -> bool:
    return crc16(data[:6]) == int.from_bytes(data[6:8], "little")


def _rtu(unit: int, body: bytes) -> bytes:
    frame = bytes([unit]) + body
    return frame + crc16(frame).to_bytes(2, "little")


class FakePlcBus:
    """A transparent gateway on a bus where a controller polls zone panels.

    The controller polls CNT 12 (present, set point 170) and CNT 15 (absent:
    no answer).  A write from the client is answered with the panel's echo.
    """

    def __init__(self, poll_absent: bool = True) -> None:
        self.poll_absent = poll_absent
        self.setpoint = 170
        self.prg = 1
        self.air = 194
        self.season = 3  # winter
        # unit state registers, not polled by the controller
        self.unit_regs = {8: 400, 9: 0b1001, 15: 45, 104: 0x0002, 105: 0}
        self.reads: list[int] = []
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
                assert bus_crc_ok(data)
                if fc == 3:
                    self.reads.append(reg)
                    if unit == 1 and reg in self.unit_regs:
                        writer.write(
                            _rtu(1, struct.pack(">BBH", 3, 2, self.unit_regs[reg]))
                        )
                    continue
                assert fc == 6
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
            for unit, reg, value in (
                (12, 231, self.setpoint),
                (12, 201, self.prg),
                (12, 0, self.air),
                (1, 233, self.season),
            ):
                writer.write(_rtu(unit, struct.pack(">BHH", 3, reg, 1)))
                writer.write(_rtu(unit, struct.pack(">BBH", 3, 2, value)))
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
