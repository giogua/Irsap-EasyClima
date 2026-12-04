"""Listen-only access to an EasyClima multizone bus.

On a multizone installation the Irsap controller (a Dixell iPRO PLC) is the
Modbus RTU master of the RS485 bus: it polls the CLIMA unit (address 1) and
the CNT zone panels (addresses 11-16).  A gateway in transparent mode on that
bus lets Home Assistant *hear* the traffic.  This module decodes it and keeps
the last known value of every register.

It transmits only when asked to change a zone (on/off, set point), exactly as
a person pressing the keys of the CNT panel: a single write (function 06) to
the CNT, sent only right after the controller has polled a zone address that
never answers.  The controller then waits for a reply that cannot come, so
the bus is free; a write and the CNT echo take a fraction of that time.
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
PRG_PRESET_MASK = 0x03
PROGRAMS = {0: "auto", 1: "silent", 2: "night", 3: "max"}
# The same values as named on the CNT zone panel
ZONE_PRESETS = {0: "auto", 1: "min", 2: "night", 3: "max"}
SEASONS = {0: "auto", 3: "winter", 5: "summer"}

MAX_FRAME = 5 + 250 + 2

# Writes allowed on the bus: only the zone panels, only these registers
WRITABLE_REGISTERS = (REG_PRG, REG_SETPOINT)
# Reads allowed on the bus: only the unit, only its state registers (the
# controller does not poll them): effective set point, outputs, fan speed,
# status and alarms.
READABLE_REGISTERS = (8, 9, 15, 104, 105)
SETPOINT_MIN = 100  # 10.0 °C
SETPOINT_MAX = 300  # 30.0 °C
WRITE_ATTEMPTS = 3
ECHO_TIMEOUT = 0.5  # s: the CNT echoes a write in well under 100 ms


class BusWriteError(Exception):
    """A request on the bus was refused or not answered."""


def write_frame(unit: int, register: int, value: int) -> bytes:
    """Modbus RTU frame writing one register (function 06)."""
    body = struct.pack(">BBHH", unit, FC_WRITE, register, value)
    return body + struct.pack("<H", crc16(body))


def read_frame(unit: int, register: int) -> bytes:
    """Modbus RTU frame reading one register (function 03)."""
    body = struct.pack(">BBHH", unit, FC_READ, register, 1)
    return body + struct.pack("<H", crc16(body))


@dataclass
class _Write:
    unit: int
    register: int
    value: int | None  # None: a read
    future: asyncio.Future[int | None]
    attempts: int = 0
    sent_at: float | None = None

    @property
    def is_read(self) -> bool:
        return self.value is None

    def frame(self) -> bytes:
        if self.value is None:
            return read_frame(self.unit, self.register)
        return write_frame(self.unit, self.register, self.value)

    def answered_by(self, frame: Frame) -> int | None:
        """The value confirmed by this frame, or None."""
        p = frame.payload
        if frame.unit != self.unit:
            return None
        if self.value is None:
            if frame.function == FC_READ and len(p) == 3 and p[0] == 2:
                return struct.unpack(">H", p[1:])[0]
            return None
        if frame.function == FC_WRITE and p == struct.pack(
            ">HH", self.register, self.value
        ):
            return self.value
        return None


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
    updated: dict[tuple[int, int], float] = field(default_factory=dict)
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

    def age(self, unit: int, register: int) -> float | None:
        """Seconds since a register was last heard, None if never."""
        at = self.updated.get((unit, register))
        return None if at is None else time.monotonic() - at

    def _set(self, unit: int, register: int, value: int) -> bool:
        self.updated[(unit, register)] = time.monotonic()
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

    It transmits only for queued zone writes, each in a window where the
    controller is waiting for an absent zone panel.  On any error the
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
        self._writer: asyncio.StreamWriter | None = None
        self._queue: list[_Write] = []
        self._polled_at: dict[int, float] = {}  # unit -> last poll heard
        self._changed = False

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
        for item in self._queue:
            if not item.future.done():
                item.future.set_exception(BusWriteError("listener stopped"))
        self._queue.clear()

    # ------------------------------------------------------------- writes

    def absent_units(self) -> set[int]:
        """Zone addresses the controller polls but that never answer."""
        return {
            unit
            for unit in self._polled_at
            if ZONE_FIRST <= unit <= ZONE_LAST and unit not in self.state.last_seen
        }

    async def async_write(
        self, unit: int, register: int, value: int, timeout: float = 90.0
    ) -> None:
        """Write one register of a zone panel, as its keys would.

        Waits for a free window on the bus and for the panel's echo.
        """
        if not ZONE_FIRST <= unit <= ZONE_LAST or unit not in self.state.last_seen:
            raise BusWriteError(f"unit {unit} is not a zone panel heard on the bus")
        if register not in WRITABLE_REGISTERS:
            raise BusWriteError(f"register {register} is not writable")
        if register == REG_SETPOINT and not SETPOINT_MIN <= value <= SETPOINT_MAX:
            raise BusWriteError(f"set point {value / 10} °C out of range")
        if not 0 <= value <= 0xFFFF:
            raise BusWriteError(f"invalid value {value}")
        await self._submit(unit, register, value, timeout, first=True)

    async def async_read(self, unit: int, register: int, timeout: float = 30.0) -> int:
        """Read one state register of the unit, in a free window."""
        if unit != UNIT_CLIMA or register not in READABLE_REGISTERS:
            raise BusWriteError(f"unit {unit} register {register} is not readable")
        value = await self._submit(unit, register, None, timeout, first=False)
        assert value is not None
        return value

    @property
    def busy(self) -> bool:
        """Whether requests are waiting for a window."""
        return bool(self._queue)

    async def _submit(
        self,
        unit: int,
        register: int,
        value: int | None,
        timeout: float,
        *,
        first: bool,
    ) -> int | None:
        future: asyncio.Future[int | None] = asyncio.get_running_loop().create_future()
        item = _Write(unit, register, value, future)
        if first and self._queue and self._queue[0].sent_at is None:
            self._queue.insert(0, item)  # a write goes before pending reads
        elif first and self._queue:
            self._queue.insert(1, item)
        else:
            self._queue.append(item)
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout)
        except TimeoutError:
            self._queue = [w for w in self._queue if w.future is not future]
            raise BusWriteError(
                "no free window on the bus (the controller must poll an absent "
                "zone panel)"
            ) from None

    def _on_frame(self, frame: Frame, now: float) -> None:
        """Track polls; confirm or send queued writes."""
        p = frame.payload
        if frame.function == FC_READ and len(p) == 4:
            self._polled_at[frame.unit] = now
        current = self._queue[0] if self._queue else None
        if current is None:
            return
        if current.sent_at is not None:
            answer = current.answered_by(frame)
            if answer is not None:
                self._queue.pop(0)
                if current.is_read:
                    self.state.last_seen[current.unit] = now
                    if self.state._set(current.unit, current.register, answer):
                        self._changed = True
                if not current.future.done():
                    current.future.set_result(answer)
                return
            if now - current.sent_at < ECHO_TIMEOUT:
                return
            # no echo: try again in a later window, or give up
            current.sent_at = None
            if current.attempts >= WRITE_ATTEMPTS:
                self._queue.pop(0)
                if not current.future.done():
                    current.future.set_exception(
                        BusWriteError(f"unit {current.unit} did not answer")
                    )
                return
        if current.future.done():  # cancelled by the caller
            self._queue.pop(0)
            return
        # A free window: the controller just polled a panel that never answers.
        if (
            frame.function == FC_READ
            and len(p) == 4
            and frame.unit in self.absent_units()
            and self._writer is not None
        ):
            current.attempts += 1
            current.sent_at = now
            _LOGGER.debug(
                "%s unit %s register %s%s (attempt %s)",
                "Reading" if current.is_read else "Writing",
                current.unit,
                current.register,
                "" if current.is_read else f" = {current.value}",
                current.attempts,
            )
            self._writer.write(current.frame())

    # ------------------------------------------------------------ listening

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
            self._writer = writer
            self.connected = True
            _LOGGER.debug("Listening to the bus via %s:%s", self.host, self.port)
            self._on_change()
            while True:
                data = await asyncio.wait_for(reader.read(1024), self._idle_timeout)
                if not data:
                    raise ConnectionError("connection closed by the gateway")
                changed = False
                now = time.monotonic()
                for frame in parser.feed(data):
                    changed |= self.state.apply(frame, now)
                    self._on_frame(frame, now)
                if changed or self._changed:
                    self._changed = False
                    self._on_change()
        finally:
            self._writer = None
            for item in self._queue:
                item.sent_at = None  # resend after reconnecting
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
