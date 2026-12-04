"""Listen-only access to an EasyClima multizone bus.

On a multizone installation the Irsap controller (a Dixell iPRO PLC) is the
Modbus RTU master of the RS485 bus: it polls the CLIMA unit (address 1) and
the CNT zone panels (addresses 11-16).  A gateway in transparent mode on that
bus lets Home Assistant *hear* the traffic.  This module decodes it and keeps
the last known value of every register; it never transmits anything, so it
cannot disturb the controller.
"""

from __future__ import annotations

import asyncio
import logging
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .modbus import crc16

_LOGGER = logging.getLogger(__name__)

FC_READ = 0x03
FC_WRITE = 0x06

UNIT_CLIMA = 1
ZONE_FIRST = 11  # CNT of zone 1
ZONE_LAST = 16  # CNT of zone 6

# Registers (same map as the single-zone unit, Innova INN-FR-B32)
REG_AIR = 0  # CNT: room temperature, unit: AIR probe, x0.1 °C
REG_WATER = 1  # unit: water temperature H2, x0.1 °C
REG_PRG = 201  # bit7 standby, bits 0-1 program
REG_SETPOINT = 231  # x0.1 °C
REG_SEASON = 233  # 0 auto, 3 winter, 5 summer
REG_SUP_FAN = 267  # supervisor fan speed, %

PRG_STANDBY = 0x80
PROGRAMS = {0: "auto", 1: "silent", 2: "night", 3: "max"}
SEASONS = {0: "auto", 3: "winter", 5: "summer"}

MAX_FRAME = 5 + 250 + 2


@dataclass(frozen=True)
class Frame:
    """A CRC-valid RTU frame (without CRC)."""

    unit: int
    function: int
    payload: bytes


class RtuStreamParser:
    """Split a sniffed byte stream into CRC-valid Modbus RTU frames.

    There are no reliable gaps in a stream received over TCP, so frame
    boundaries are found by trying the lengths a frame of each function code
    can have and checking the CRC.  Bytes that start no valid frame are
    dropped one at a time, which resynchronises after noise.
    """

    def __init__(self) -> None:
        self._buf = bytearray()

    @staticmethod
    def _candidates(buf: bytearray) -> list[int] | None:
        """Possible frame lengths at the start of buf; None = need more bytes."""
        if len(buf) < 2:
            return None
        fc = buf[1]
        if fc & 0x80:
            return [5]
        if fc == FC_READ:
            lengths = [8]  # request
            if len(buf) < 3:
                return None
            lengths.append(5 + buf[2])  # response: byte count + data
            return lengths
        if fc == FC_WRITE:
            return [8]  # request and echo
        if fc == 0x10:
            lengths = [8]  # response
            if len(buf) >= 7:
                lengths.append(9 + buf[6])  # request
            return lengths
        return []

    def feed(self, data: bytes) -> list[Frame]:
        """Add bytes, return the frames completed by them."""
        self._buf.extend(data)
        frames: list[Frame] = []
        while self._buf:
            lengths = self._candidates(self._buf)
            if lengths is None:
                break
            found = waiting = False
            for n in sorted(set(lengths)):
                if n > len(self._buf):
                    waiting = True
                    continue
                chunk = self._buf[:n]
                if crc16(chunk[:-2]) == struct.unpack("<H", chunk[-2:])[0]:
                    frames.append(Frame(chunk[0], chunk[1], bytes(chunk[2:-2])))
                    del self._buf[:n]
                    found = True
                    break
            if found:
                continue
            if waiting and len(self._buf) < MAX_FRAME:
                break  # a longer candidate may still complete
            del self._buf[0]  # not a frame start: resynchronise
        return frames


@dataclass
class BusState:
    """Last known register values per device, as heard on the bus."""

    registers: dict[int, dict[int, int]] = field(default_factory=dict)
    last_seen: dict[int, float] = field(default_factory=dict)  # answers only
    frames: int = 0
    last_frame: float | None = None
    _pending: tuple[int, int, int] | None = None  # unit, address, count

    def value(self, unit: int, register: int) -> int | None:
        """Last value of a register, or None if never heard."""
        return self.registers.get(unit, {}).get(register)

    def zones(self) -> list[int]:
        """Zone numbers (1-6) whose CNT panel has answered."""
        return [
            u - ZONE_FIRST + 1
            for u in sorted(self.last_seen)
            if ZONE_FIRST <= u <= ZONE_LAST
        ]

    def _set(self, unit: int, register: int, value: int) -> bool:
        regs = self.registers.setdefault(unit, {})
        if regs.get(register) == value:
            return False
        regs[register] = value
        return True

    def apply(self, frame: Frame, now: float | None = None) -> bool:
        """Update the state with a frame; True if a value changed."""
        now = time.monotonic() if now is None else now
        self.frames += 1
        self.last_frame = now
        p = frame.payload
        if frame.function == FC_READ and len(p) == 4:
            address, count = struct.unpack(">HH", p)
            self._pending = (frame.unit, address, count)
            return False
        if frame.function == FC_READ and p and len(p) == 1 + p[0]:
            pending, self._pending = self._pending, None
            if pending is None or pending[0] != frame.unit:
                return False
            _, address, count = pending
            values = struct.unpack(f">{p[0] // 2}H", p[1:])
            if len(values) != count:
                return False
            self.last_seen[frame.unit] = now
            changed = False
            for i, value in enumerate(values):
                changed |= self._set(frame.unit, address + i, value)
            return changed
        if frame.function == FC_WRITE and len(p) == 4:
            # Request and echo are identical: the value is what the
            # controller commanded (the echo confirms the device took it).
            address, value = struct.unpack(">HH", p)
            self._pending = None
            return self._set(frame.unit, address, value)
        if frame.function & 0x80:
            self._pending = None
            self.last_seen[frame.unit] = now
        return False


class BusListener:
    """Keep a TCP connection to the gateway and decode what it hears.

    Read only: nothing is ever written to the socket.  On any error the
    connection is closed and reopened after a growing delay.
    """

    def __init__(
        self,
        host: str,
        port: int,
        on_change: Callable[[], None],
        *,
        connect_timeout: float = 5.0,
        idle_timeout: float = 60.0,
    ) -> None:
        self.host = host
        self.port = port
        self.state = BusState()
        self.connected = False
        self._on_change = on_change
        self._connect_timeout = connect_timeout
        self._idle_timeout = idle_timeout
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start listening in the background."""
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="irsap_bus_listener")

    async def stop(self) -> None:
        """Stop listening and close the connection."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _run(self) -> None:
        delay = 5.0
        while True:
            try:
                await self._listen()
                delay = 5.0
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - always reconnect
                _LOGGER.debug("Bus listener %s:%s: %r", self.host, self.port, err)
            if self.connected:
                self.connected = False
                self._on_change()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)

    async def _listen(self) -> None:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), self._connect_timeout
        )
        parser = RtuStreamParser()
        try:
            self.connected = True
            _LOGGER.debug("Listening to the bus via %s:%s", self.host, self.port)
            self._on_change()
            while True:
                data = await asyncio.wait_for(reader.read(1024), self._idle_timeout)
                if not data:
                    raise ConnectionError("connection closed by the gateway")
                changed = False
                for frame in parser.feed(data):
                    changed |= self.state.apply(frame)
                if changed:
                    self._on_change()
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), 1)
            except Exception:  # noqa: BLE001
                pass


async def async_probe(host: str, port: int, seconds: float = 6.0) -> int:
    """Connect and count the valid frames heard (for the config flow).

    Raises OSError / TimeoutError when the gateway cannot be reached.
    """
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 5)
    parser = RtuStreamParser()
    frames = 0
    deadline = asyncio.get_running_loop().time() + seconds
    try:
        while (left := deadline - asyncio.get_running_loop().time()) > 0:
            try:
                data = await asyncio.wait_for(reader.read(1024), left)
            except TimeoutError:
                break
            if not data:
                break
            frames += len(parser.feed(data))
            if frames >= 4:
                break
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), 1)
        except Exception:  # noqa: BLE001
            pass
    return frames
