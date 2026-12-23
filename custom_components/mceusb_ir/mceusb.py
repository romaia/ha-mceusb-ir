# SPDX-License-Identifier: GPL-2.0-or-later
"""Minimal userspace driver for the Philips SRM5100 (0471:060d) eHome IR transceiver.

The USB protocol implemented here is the eHome / Windows Media Center IR
protocol, reimplemented from the Linux kernel ``mceusb`` driver
(``drivers/media/rc/mceusb.c``).  It needs no kernel driver: pyusb/libusb is
used to claim interface 0 directly (endpoint 0x01 interrupt OUT for commands
and IR samples, endpoint 0x82 interrupt IN for responses and received IR).

Tested device: 0471:060d "Philips (or NXP) Consumer Infrared Transceiver
(SRM5100)" (identified as "SF+ Dongle(e.d)").
"""

from __future__ import annotations

import errno
import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Iterable, Optional

try:
    import usb.core
    import usb.util
except ImportError as exc:  # pragma: no cover - exercised only without pyusb
    raise ImportError("pyusb is required (run 'uv sync')") from exc

log = logging.getLogger(__name__)

VID = 0x0471
PID = 0x060D
INTERFACE = 0

# --- eHome / MCE protocol constants (from drivers/media/rc/mceusb.c) ---
MCE_TIME_UNIT_US = 50          # one timing unit is 50 microseconds
MCE_PULSE_BIT = 0x80           # MSB set == pulse, clear == space
MCE_PULSE_MASK = 0x7F          # longest single entry: 127 * 50us = 6350us
MCE_MAX_SAMPLES_PER_PACKET = 30  # header is 0x80 | count, count <= 30
MCE_IRBUF_SIZE = 128           # max bytes per interrupt-OUT transfer (incl. trailer)
MCE_IRDATA_TRAILER = 0x80      # zero-length data header: end of signal
CARRIER_CLOCK_HZ = 10_000_000

MCE_CMD_PORT_IR = 0x9F
MCE_CMD_PORT_SYS = 0xFF

# Commands
MCE_CMD_SIG_END = 0x01
MCE_CMD_PING = 0x03
MCE_CMD_UNKNOWN = 0x04
MCE_CMD_UNKNOWN2 = 0x05
MCE_CMD_SETIRCFS = 0x06
MCE_CMD_GETIRCFS = 0x07
MCE_CMD_SETIRTXPORTS = 0x08
MCE_CMD_SETIRTIMEOUT = 0x0C
MCE_CMD_GETIRTIMEOUT = 0x0D
MCE_CMD_GETPORTSTATUS = 0x11
MCE_CMD_GETIRTXPORTS = 0x13
MCE_CMD_SETIRRXPORTEN = 0x14
MCE_CMD_GETIRRXPORTEN = 0x15
MCE_CMD_GETIRNUMPORTS = 0x16
MCE_CMD_GETWAKEVERSION = 0x18
MCE_CMD_GETEMVER = 0x22
MCE_CMD_FLASHLED = 0x23
MCE_CMD_RESUME = 0xAA
MCE_CMD_NULL = 0x00

# Responses
MCE_RSP_EQIRCFS = 0x06
MCE_RSP_EQIRTXPORTS = 0x08
MCE_RSP_EQIRTIMEOUT = 0x0C
MCE_RSP_GETPORTSTATUS = 0x11
MCE_RSP_EQIRRXPORTEN = 0x14
MCE_RSP_EQIRRXCFCNT = 0x15
MCE_RSP_EQIRNUMPORTS = 0x16
MCE_RSP_EQEMVER = 0x22
MCE_RSP_TX_TIMEOUT = 0x81
MCE_RSP_CMD_ILLEGAL = 0xFE

DEFAULT_CARRIER_HZ = 38_000
DEFAULT_TX_MASK = 0x03         # MCE_DEFAULT_TX_MASK (logical mask used by the kernel)
DEFAULT_RX_TIMEOUT_MS = 100.0
# The kernel's mce_command_out() sleeps 10 ms after every command write.
COMMAND_DELAY_S = 0.010


class MCEUSBError(Exception):
    """Any error talking to the transceiver."""


@dataclass(frozen=True)
class CommandResponse:
    """A command response received from the device (not IR data)."""

    cmd: int
    subcmd: int
    data: bytes
    raw: bytes

    def describe(self) -> str:
        c, s, d = self.cmd, self.subcmd, self.data
        try:
            if c == MCE_CMD_PORT_SYS and s == MCE_RSP_EQEMVER and len(d) >= 1:
                return f"emulator interface version {d[0]}"
            if c == MCE_CMD_PORT_SYS and s == MCE_RSP_GETPORTSTATUS and len(d) >= 5:
                return (
                    f"TX port {d[0]}: blaster is "
                    f"{'not ' if d[3] else ''}cabled (raw data {d.hex(' ')})"
                )
            if c == MCE_CMD_PORT_SYS and s == MCE_CMD_GETWAKEVERSION:
                return "wake version"
            if c == MCE_CMD_PORT_SYS and s == MCE_CMD_RESUME:
                return "device resume"
            if c == MCE_CMD_PORT_IR and s == MCE_RSP_EQIRNUMPORTS and len(d) >= 2:
                return f"num TX ports: {d[0]:#x}, num RX ports: {d[1]:#x}"
            if c == MCE_CMD_PORT_IR and s == MCE_RSP_EQIRCFS and len(d) >= 2:
                if d[0] == 0 and d[1] == 0:
                    return "carrier disabled"
                if d[0] <= 8:
                    hz = carrier_from_params(d[0], d[1])
                    return (
                        f"carrier: prescaler={d[0]}, divisor={d[1]} "
                        f"(~{hz:.0f} Hz)"
                    )
                return f"carrier: raw {d.hex(' ')}"
            if c == MCE_CMD_PORT_IR and s == MCE_RSP_EQIRTXPORTS and len(d) >= 1:
                return f"TX port mask: {d[0]:#04x}"
            if c == MCE_CMD_PORT_IR and s == MCE_RSP_EQIRTIMEOUT and len(d) >= 2:
                ms = ((d[0] << 8) | d[1]) * MCE_TIME_UNIT_US / 1000.0
                return f"RX timeout: {ms:.1f} ms"
            if c == MCE_CMD_PORT_IR and s == MCE_RSP_EQIRRXPORTEN and len(d) >= 1:
                which = "short-range (learning)" if (d[0] & 0x02) else "long-range"
                return f"RX port mask: {d[0]:#04x} ({which} active)"
            if c == MCE_CMD_PORT_IR and s == MCE_RSP_TX_TIMEOUT:
                return "IR TX timeout (TX buffer underrun)"
            if s == MCE_RSP_CMD_ILLEGAL:
                return "illegal command for port"
            if c == MCE_CMD_PORT_IR and s == MCE_RSP_EQIRRXCFCNT and len(d) >= 2:
                return f"RX carrier cycle count: {(d[0] << 8) | d[1]}"
        except (IndexError, ValueError):
            pass
        return f"data {self.data.hex(' ')}" if self.data else "no data"

    def __str__(self) -> str:
        return f"{self.raw.hex(' '):<24} {self.describe()}"


@dataclass
class IRFrame:
    """A received IR frame as alternating signed durations in microseconds.

    Positive values are carrier-on (pulse/mark) durations, negative values are
    carrier-off (space) durations, starting and ending with a pulse.  This is
    the same ``timings`` convention used by Home Assistant's MQTT infrared
    integration.
    """

    timings: list[int]

    def to_dict(self, modulation: Optional[int] = None) -> dict:
        payload: dict = {"timings": list(self.timings)}
        if modulation is not None:
            payload["modulation"] = int(modulation)
        return payload


@dataclass
class ReaderError:
    """Queue item used to surface a fatal USB read error to the consumer."""

    error: Exception


@dataclass
class DeviceInfo:
    emulator_version: Optional[int] = None
    num_txports: Optional[int] = None
    num_rxports: Optional[int] = None
    carrier_hz: Optional[float] = None
    reported_tx_mask: Optional[int] = None
    timeout_ms: Optional[float] = None
    rx_port_mask: Optional[int] = None
    txports_cabled: int = 0
    port_status: dict[int, bytes] = field(default_factory=dict)
    tx_mask: Optional[int] = None


def command_response_size(cmd: int, subcmd: int) -> int:
    """Number of data bytes following ``cmd, subcmd`` (mirrors mceusb.c)."""
    if cmd == MCE_CMD_NULL:
        return 1 if subcmd == MCE_CMD_PORT_SYS else 0
    if cmd == MCE_CMD_PORT_SYS:
        if subcmd == MCE_RSP_GETPORTSTATUS:
            return 5
        if subcmd in (MCE_CMD_GETWAKEVERSION, 0x0B):
            return 4
        if subcmd in (0x17, 0x20, 0x21, MCE_RSP_EQEMVER):
            return 1
        return 0
    if cmd == MCE_CMD_PORT_IR:
        if subcmd in (
            MCE_CMD_UNKNOWN,
            MCE_RSP_EQIRCFS,
            MCE_RSP_EQIRTIMEOUT,
            MCE_RSP_EQIRRXCFCNT,
            MCE_RSP_EQIRNUMPORTS,
        ):
            return 2
        if subcmd in (MCE_CMD_SIG_END, MCE_RSP_EQIRTXPORTS, MCE_RSP_EQIRRXPORTEN):
            return 1
        return 0
    return 0


class MCEStreamParser:
    """Incremental parser for the interrupt-IN byte stream of an eHome device.

    Feed it whatever the USB endpoint returned; it keeps its state across
    reads, emits :class:`CommandResponse` for command/response traffic and
    :class:`IRFrame` for complete received IR frames.
    """

    _HEADER, _SUBCMD, _DATA, _IRDATA = range(4)

    def __init__(self, idle_gap_s: float = 0.15):
        self.idle_gap_s = idle_gap_s
        self._state = self._HEADER
        self._cmd = 0
        self._subcmd = 0
        self._need = 0
        self._data = bytearray()
        self._samples: list[tuple[bool, int]] = []
        self._last_sample = 0.0

    def feed(self, data: bytes, now: Optional[float] = None) -> list[object]:
        """Consume bytes and return any completed events in order."""
        if now is None:
            now = time.monotonic()
        events: list[object] = []

        # If the device never sent the zero-length trailer, close a frame that
        # has gone quiet before starting a new one.
        if self._samples and now - self._last_sample > self.idle_gap_s:
            frame = self._finish_frame()
            if frame is not None:
                events.append(frame)

        for byte in data:
            if self._state == self._HEADER:
                if byte == MCE_CMD_PORT_IR or (byte & 0xE0) != 0x80:
                    self._cmd = byte
                    self._state = self._SUBCMD
                else:
                    count = byte & 0x1F
                    if count == 0:
                        frame = self._finish_frame()
                        if frame is not None:
                            events.append(frame)
                        self._state = self._HEADER
                    else:
                        self._need = count
                        self._state = self._IRDATA
            elif self._state == self._SUBCMD:
                self._subcmd = byte
                self._need = command_response_size(self._cmd, self._subcmd)
                if self._need == 0:
                    events.append(
                        CommandResponse(
                            self._cmd,
                            self._subcmd,
                            b"",
                            bytes((self._cmd, self._subcmd)),
                        )
                    )
                    self._state = self._HEADER
                else:
                    self._data = bytearray()
                    self._state = self._DATA
            elif self._state == self._DATA:
                self._data.append(byte)
                if len(self._data) == self._need:
                    raw = bytes((self._cmd, self._subcmd)) + bytes(self._data)
                    events.append(
                        CommandResponse(
                            self._cmd, self._subcmd, bytes(self._data), raw
                        )
                    )
                    self._state = self._HEADER
            else:  # _IRDATA
                units = byte & MCE_PULSE_MASK
                pulse = bool(byte & MCE_PULSE_BIT)
                if units:
                    self._samples.append((pulse, units))
                    self._last_sample = now
                self._need -= 1
                if self._need == 0:
                    self._state = self._HEADER
        return events

    def flush_idle(self, now: Optional[float] = None) -> Optional[IRFrame]:
        """Return a partial frame if it has been quiet for longer than idle_gap_s."""
        if now is None:
            now = time.monotonic()
        if self._samples and now - self._last_sample > self.idle_gap_s:
            return self._finish_frame()
        return None

    def _finish_frame(self) -> Optional[IRFrame]:
        samples, self._samples = self._samples, []
        if not samples:
            return None

        timings: list[int] = []
        for pulse, units in samples:
            duration = units * MCE_TIME_UNIT_US
            signed = duration if pulse else -duration
            # The hardware splits pulses/spaces longer than 6350us into
            # consecutive entries; merge those back together.
            if timings and ((timings[-1] > 0) == pulse):
                timings[-1] += signed
            else:
                timings.append(signed)

        # A frame starts with a mark and ends after the final mark; drop stray
        # leading/trailing spaces (and the trailing inter-frame gap).
        while timings and timings[0] < 0:
            timings.pop(0)
        while timings and timings[-1] < 0:
            timings.pop()
        if not timings:
            return None
        return IRFrame(timings)


def carrier_params(freq_hz: float) -> tuple[int, int]:
    """Return (prescaler, divisor) for the SETIRCFS command.

    Mirrors the kernel's mceusb_set_tx_carrier calculation.  The resulting
    actual carrier is (10 MHz >> (2 * prescaler)) / (divisor + 1).
    """
    if freq_hz <= 0:
        raise ValueError("carrier frequency must be positive")
    for prescaler in range(4):
        divisor = (CARRIER_CLOCK_HZ >> (2 * prescaler)) // int(freq_hz)
        if 0 < divisor <= 0xFF:
            return prescaler, divisor
    raise ValueError(f"carrier frequency {freq_hz} Hz is not supported")


def carrier_from_params(prescaler: int, divisor: int) -> float:
    return (CARRIER_CLOCK_HZ >> (2 * prescaler)) / (divisor + 1)


def encode_timing_entries(timings_us: Iterable[int]) -> list[int]:
    """Convert signed microsecond timings into raw 1-byte MCE IR samples."""
    entries: list[int] = []
    for duration in timings_us:
        if not duration:
            continue
        pulse = duration > 0
        units = abs(int(duration)) // MCE_TIME_UNIT_US
        if units <= 0:
            log.debug("dropping duration shorter than 50us: %r", duration)
            continue
        while units > 0:
            chunk = min(units, MCE_PULSE_MASK)
            entries.append(chunk | (MCE_PULSE_BIT if pulse else 0))
            units -= chunk
    return entries


def build_ir_writes(timings_us: Iterable[int]) -> list[bytes]:
    """Build the interrupt-OUT payloads for a single IR transmission.

    Returns a list of chunks, each at most MCE_IRBUF_SIZE bytes, that must be
    written to endpoint 0x01 in order.  The final chunk contains the 0x80
    signal-end trailer.
    """
    entries = encode_timing_entries(timings_us)
    writes: list[bytes] = []
    buf = bytearray()
    for offset in range(0, len(entries), MCE_MAX_SAMPLES_PER_PACKET):
        group = entries[offset : offset + MCE_MAX_SAMPLES_PER_PACKET]
        packet = bytes((0x80 | len(group), *group))
        if buf and len(buf) + len(packet) > MCE_IRBUF_SIZE - 1:
            writes.append(bytes(buf))
            buf = bytearray()
        buf.extend(packet)
    buf.append(MCE_IRDATA_TRAILER)
    writes.append(bytes(buf))
    return writes


def kernel_default_tx_mask(
    num_txports: Optional[int], reported_mask: Optional[int]
) -> int:
    """Reproduce the kernel's default SETIRTXPORTS mask for this model.

    For a 0471:060d the kernel uses the MCE_GEN2 default (tx_mask_normal = 0):
    MCE_DEFAULT_TX_MASK (0x03) is shifted left by one, i.e. 0x06.  With only a
    single reported TX port the kernel refuses the mask and keeps whatever the
    hardware reported, so do the same here.
    """
    emitters = num_txports if num_txports else 2
    mask = DEFAULT_TX_MASK
    if mask >= (1 << emitters):
        return reported_mask if reported_mask is not None else 0x00
    return (mask if mask == DEFAULT_TX_MASK else mask ^ DEFAULT_TX_MASK) << 1


class MCEUSB:
    """Open the SRM5100 over libusb and exchange raw IR with it."""

    EP_SIZE = 16
    READ_TIMEOUT_MS = 50

    def __init__(self, debug: bool = False, idle_gap_s: float = 0.15):
        self.debug = debug
        self.info = DeviceInfo()
        self.tx_mask: Optional[int] = None
        self._parser = MCEStreamParser(idle_gap_s=idle_gap_s)
        self._events: "queue.Queue[object]" = queue.Queue()
        self._stop = threading.Event()
        self._reader: Optional[threading.Thread] = None
        self._dev = None
        self._ep_in = None
        self._ep_out = None
        self._claimed = False
        self._detached_kernel_driver = False
        self._io_lock = threading.Lock()

    # -- lifecycle ---------------------------------------------------------
    def open(self) -> "MCEUSB":
        if self._dev is not None:
            return self
        try:
            dev = usb.core.find(idVendor=VID, idProduct=PID)
        except usb.core.USBError as exc:
            raise MCEUSBError(f"USB enumeration failed: {exc}") from exc
        if dev is None:
            raise MCEUSBError(
                f"device {VID:04x}:{PID:04x} not found (is the dongle plugged in?)"
            )

        try:
            try:
                active = dev.is_kernel_driver_active(INTERFACE)
            except (NotImplementedError, usb.core.USBError) as exc:
                log.debug("is_kernel_driver_active failed: %s", exc)
                active = False

            if active:
                log.info(
                    "Interface %d is bound to a kernel driver; detaching it",
                    INTERFACE,
                )
                dev.detach_kernel_driver(INTERFACE)
                self._detached_kernel_driver = True

            try:
                dev.get_active_configuration()
            except usb.core.USBError:
                log.debug("No active configuration; selecting configuration 1")
                dev.set_configuration()

            usb.util.claim_interface(dev, INTERFACE)
            self._claimed = True

            cfg = dev.get_active_configuration()
            intf = cfg[(INTERFACE, 0)]
            self._ep_in = self._find_endpoint(intf, 0x80)
            self._ep_out = self._find_endpoint(intf, 0x00)
            if self._ep_in is None or self._ep_out is None:
                raise MCEUSBError(
                    "required interrupt endpoints not found "
                    f"(in={self._ep_in}, out={self._ep_out})"
                )
        except usb.core.USBError as exc:
            self._cleanup_failed_open(dev)
            raise MCEUSBError(f"{self._open_error_message(exc)}: {exc}") from exc
        except Exception:
            self._cleanup_failed_open(dev)
            raise

        self._dev = dev
        log.info(
            "Claimed %04x:%04x interface %d (EP IN %#04x, EP OUT %#04x)",
            VID,
            PID,
            INTERFACE,
            self._ep_in.bEndpointAddress,
            self._ep_out.bEndpointAddress,
        )
        self._stop.clear()
        self._reader = threading.Thread(
            target=self._reader_loop, name="mceusb-rx", daemon=True
        )
        self._reader.start()
        return self

    @staticmethod
    def _find_endpoint(intf, direction: int):
        for ep in intf:
            is_in = (ep.bEndpointAddress & 0x80) == 0x80
            is_interrupt = (ep.bmAttributes & 0x03) == 0x03
            if is_interrupt and is_in == (direction == 0x80):
                return ep
        return None

    @staticmethod
    def _open_error_message(exc: Exception) -> str:
        text = str(exc).lower()
        err = getattr(exc, "errno", None)
        if err == errno.EACCES or "access" in text or "permission" in text:
            return (
                "USB access denied. Run as root (sudo), or add a udev rule "
                f'for {VID:04x}:{PID:04x}'
            )
        if err == errno.EBUSY or "busy" in text:
            return (
                "USB interface is busy. Unbind the kernel driver first: "
                "echo <bus>-<port>:1.0 | sudo tee /sys/bus/usb/drivers/mceusb/unbind"
            )
        return "Could not open the USB device"

    def _cleanup_failed_open(self, dev) -> None:
        if self._claimed:
            try:
                usb.util.release_interface(dev, INTERFACE)
            except Exception:
                pass
            self._claimed = False
        if self._detached_kernel_driver:
            try:
                dev.attach_kernel_driver(INTERFACE)
            except Exception:
                pass
            self._detached_kernel_driver = False
        try:
            usb.util.dispose_resources(dev)
        except Exception:
            pass

    def close(self) -> None:
        self._stop.set()
        if self._reader is not None:
            self._reader.join(timeout=1.5)
            self._reader = None

        if self._dev is not None:
            if self._claimed:
                try:
                    usb.util.release_interface(self._dev, INTERFACE)
                except Exception as exc:
                    log.debug("release_interface failed: %s", exc)
                self._claimed = False
            if self._detached_kernel_driver:
                try:
                    self._dev.attach_kernel_driver(INTERFACE)
                    log.info("Reattached the kernel driver")
                except Exception as exc:
                    log.warning(
                        "Detached the kernel driver but could not reattach it (%s); "
                        "rebind manually after use: "
                        "echo <bus>-<port>:1.0 | sudo tee "
                        "/sys/bus/usb/drivers/mceusb/bind",
                        exc,
                    )
                self._detached_kernel_driver = False
            try:
                usb.util.dispose_resources(self._dev)
            except Exception:
                pass
            self._dev = None
        self._ep_in = self._ep_out = None

    def __enter__(self) -> "MCEUSB":
        return self.open()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- low level I/O -----------------------------------------------------
    def _send_bytes(self, data: bytes) -> None:
        if self._ep_out is None:
            raise MCEUSBError("device is not open")
        with self._io_lock:
            if self.debug:
                log.debug("TX -> %s", data.hex(" "))
            try:
                self._ep_out.write(data, timeout=1000)
            except usb.core.USBError as exc:
                raise MCEUSBError(f"USB write failed: {exc}") from exc

    def _send_command(self, data: bytes) -> None:
        """Send a short protocol command and wait, like mce_command_out()."""
        self._send_bytes(data)
        time.sleep(COMMAND_DELAY_S)

    def _emit(self, events: Iterable[object]) -> None:
        for event in events:
            if self.debug:
                if isinstance(event, CommandResponse):
                    log.debug("RX command: %s", event)
                elif isinstance(event, IRFrame):
                    log.debug("RX frame: %d timings, %s", len(event.timings), event.timings)
            self._events.put(event)

    def _reader_loop(self) -> None:
        while not self._stop.is_set():
            try:
                data = self._ep_in.read(self.EP_SIZE, timeout=self.READ_TIMEOUT_MS)
            except Exception as exc:  # noqa: BLE001 - classified below
                if self._stop.is_set():
                    return
                if self._is_timeout(exc):
                    frame = self._parser.flush_idle()
                    if frame is not None:
                        self._emit((frame,))
                    continue
                if self._is_disconnect(exc):
                    self._events.put(ReaderError(exc))
                    return
                log.warning("USB read error (retrying): %s", exc)
                time.sleep(0.05)
                continue

            raw = bytes(data)
            if self.debug:
                log.debug("RX <- %s", raw.hex(" "))
            self._emit(self._parser.feed(raw))
            frame = self._parser.flush_idle()
            if frame is not None:
                self._emit((frame,))

    @staticmethod
    def _is_timeout(exc: Exception) -> bool:
        timeout_cls = getattr(usb.core, "USBTimeoutError", None)
        if timeout_cls is not None and isinstance(exc, timeout_cls):
            return True
        if isinstance(exc, usb.core.USBError):
            if getattr(exc, "errno", None) == errno.ETIMEDOUT:
                return True
            if getattr(exc, "backend_error_code", None) == -7:  # LIBUSB_ERROR_TIMEOUT
                return True
        return isinstance(exc, TimeoutError)

    @staticmethod
    def _is_disconnect(exc: Exception) -> bool:
        if isinstance(exc, usb.core.USBError):
            if getattr(exc, "errno", None) in (errno.ENODEV, errno.ESHUTDOWN):
                return True
            # LIBUSB_ERROR_NO_DEVICE
            if getattr(exc, "backend_error_code", None) == -4:
                return True
        return False

    # -- event handling ----------------------------------------------------
    def drain_events(self, duration: float) -> list[object]:
        """Collect all events arriving within ``duration`` seconds."""
        events: list[object] = []
        end = time.monotonic() + max(0.0, duration)
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            try:
                events.append(self._events.get(timeout=remaining))
            except queue.Empty:
                break
        return events

    def wait_for_frame(self, timeout: float) -> Optional[IRFrame]:
        """Wait for the next complete received IR frame (ignores commands)."""
        end = time.monotonic() + timeout
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                return None
            try:
                event = self._events.get(timeout=remaining)
            except queue.Empty:
                return None
            if isinstance(event, IRFrame):
                return event
            if isinstance(event, ReaderError):
                raise MCEUSBError(f"USB read failed: {event.error}") from event.error
            # Command responses are not interesting while waiting for IR.

    # -- protocol commands -------------------------------------------------
    def _apply_response(self, response: CommandResponse) -> None:
        info = self.info
        c, s, d = response.cmd, response.subcmd, response.data
        if c == MCE_CMD_PORT_SYS and s == MCE_RSP_EQEMVER and len(d) >= 1:
            info.emulator_version = d[0]
        elif c == MCE_CMD_PORT_IR and s == MCE_RSP_EQIRNUMPORTS and len(d) >= 2:
            info.num_txports = d[0]
            info.num_rxports = d[1]
        elif c == MCE_CMD_PORT_IR and s == MCE_RSP_EQIRCFS and len(d) >= 2:
            if not (d[0] == 0 and d[1] == 0) and d[0] <= 8:
                info.carrier_hz = carrier_from_params(d[0], d[1])
        elif c == MCE_CMD_PORT_IR and s == MCE_RSP_EQIRTXPORTS and len(d) >= 1:
            info.reported_tx_mask = d[0]
        elif c == MCE_CMD_PORT_IR and s == MCE_RSP_EQIRTIMEOUT and len(d) >= 2:
            info.timeout_ms = ((d[0] << 8) | d[1]) * MCE_TIME_UNIT_US / 1000.0
        elif c == MCE_CMD_PORT_IR and s == MCE_RSP_EQIRRXPORTEN and len(d) >= 1:
            info.rx_port_mask = d[0]
        elif c == MCE_CMD_PORT_SYS and s == MCE_RSP_GETPORTSTATUS and len(d) >= 5:
            port = d[0]
            info.port_status[port] = d
            if d[3] == 0 and port < 8:
                info.txports_cabled |= 1 << port

    def _collect_responses(self, duration: float) -> list[CommandResponse]:
        responses: list[CommandResponse] = []
        for event in self.drain_events(duration):
            if isinstance(event, ReaderError):
                raise MCEUSBError(f"USB read failed: {event.error}") from event.error
            if isinstance(event, CommandResponse):
                self._apply_response(event)
                responses.append(event)
        return responses

    def initialize(
        self,
        response_wait_s: float = 0.35,
        port_wait_s: float = 0.15,
        timeout_ms: Optional[float] = DEFAULT_RX_TIMEOUT_MS,
    ) -> list[CommandResponse]:
        """Run the eHome gen2 init/query sequence and configure RX/TX basics.

        Mirrors mceusb_probe() for the MCE_GEN2 model used by 0471:060d.
        """
        if self._dev is None:
            raise MCEUSBError("device is not open")
        log.info("Initialising transceiver")
        initial = (
            bytes((MCE_CMD_PORT_SYS, MCE_CMD_GETEMVER)),          # ff 22
            bytes((MCE_CMD_NULL, MCE_CMD_PORT_SYS, MCE_CMD_RESUME)),  # 00 ff aa
            bytes((MCE_CMD_PORT_SYS, MCE_CMD_GETWAKEVERSION)),    # ff 18
            bytes((MCE_CMD_PORT_IR, MCE_CMD_UNKNOWN2)),           # 9f 05
            bytes((MCE_CMD_PORT_IR, MCE_CMD_GETIRNUMPORTS)),      # 9f 16
            bytes((MCE_CMD_PORT_IR, MCE_CMD_GETIRCFS)),           # 9f 07
            bytes((MCE_CMD_PORT_IR, MCE_CMD_GETIRTXPORTS)),       # 9f 13
            bytes((MCE_CMD_PORT_IR, MCE_CMD_GETIRTIMEOUT)),       # 9f 0d
            bytes((MCE_CMD_PORT_IR, MCE_CMD_GETIRRXPORTEN)),      # 9f 15
        )
        for command in initial:
            self._send_command(command)

        responses = self._collect_responses(response_wait_s)

        nports = self.info.num_txports if self.info.num_txports is not None else 2
        for port in range(min(nports, 8)):
            self._send_command(bytes((MCE_CMD_PORT_SYS, MCE_CMD_GETPORTSTATUS, port)))
        responses.extend(self._collect_responses(port_wait_s))

        if timeout_ms is not None:
            self.set_rx_timeout_ms(timeout_ms)

        mask = kernel_default_tx_mask(
            self.info.num_txports, self.info.reported_tx_mask
        )
        self.configure_tx_mask(mask)

        # Grab any replies to the configuration commands (usually none).
        responses.extend(self._collect_responses(0.05))
        log.info(
            "Init done: emulator v%s, tx_ports=%s, rx_ports=%s, tx_mask=%#04x",
            self.info.emulator_version,
            self.info.num_txports,
            self.info.num_rxports,
            self.tx_mask if self.tx_mask is not None else 0,
        )
        return responses

    def set_rx_timeout_ms(self, timeout_ms: float) -> None:
        units = int(round(timeout_ms * 1000.0 / MCE_TIME_UNIT_US))
        units = max(1, min(0xFFFF, units))
        self._send_command(
            bytes((MCE_CMD_PORT_IR, MCE_CMD_SETIRTIMEOUT, units >> 8, units & 0xFF))
        )
        self.info.timeout_ms = timeout_ms

    def configure_tx_mask(self, mask: int) -> None:
        """Send a raw SETIRTXPORTS mask (the value the kernel would store)."""
        mask &= 0xFF
        self._send_command(bytes((MCE_CMD_PORT_IR, MCE_CMD_SETIRTXPORTS, mask)))
        self.tx_mask = mask
        self.info.tx_mask = mask

    def set_carrier(self, freq_hz: Optional[float]) -> None:
        if freq_hz is None:
            return
        if freq_hz <= 0:
            # Same bytes the kernel sends to disable carrier modulation.
            self._send_command(
                bytes((MCE_CMD_PORT_IR, MCE_CMD_SETIRCFS, MCE_CMD_SIG_END, MCE_IRDATA_TRAILER))
            )
            self.info.carrier_hz = 0.0
            return
        prescaler, divisor = carrier_params(freq_hz)
        self._send_command(
            bytes((MCE_CMD_PORT_IR, MCE_CMD_SETIRCFS, prescaler, divisor))
        )
        self.info.carrier_hz = float(freq_hz)

    def send_timings(
        self,
        timings: Iterable[int],
        repeat_count: int = 0,
        repeat_interval_ms: float = 100.0,
    ) -> None:
        """Send a raw IR frame (already configured carrier/mask are used)."""
        timings = [int(t) for t in timings]
        if not timings or not any(timings):
            raise ValueError("timings must not be empty")
        if repeat_count < 0:
            raise ValueError("repeat_count must be >= 0")
        writes = build_ir_writes(timings)
        for repeat in range(repeat_count + 1):
            for chunk in writes:
                self._send_bytes(chunk)
            if repeat < repeat_count:
                time.sleep(max(0.0, repeat_interval_ms / 1000.0))

    def transmit(
        self,
        timings: Iterable[int],
        modulation: Optional[float] = DEFAULT_CARRIER_HZ,
        repeat_count: int = 0,
        repeat_interval_ms: float = 100.0,
    ) -> None:
        """Set carrier/ports and transmit raw timings (optionally repeated)."""
        if modulation is not None:
            self.set_carrier(modulation)
        if self.tx_mask is None:
            self.configure_tx_mask(
                kernel_default_tx_mask(
                    self.info.num_txports, self.info.reported_tx_mask
                )
            )
        # The kernel sends SETIRTXPORTS before every raw IR transfer.
        self._send_command(bytes((MCE_CMD_PORT_IR, MCE_CMD_SETIRTXPORTS, self.tx_mask)))
        self.send_timings(
            timings, repeat_count=repeat_count, repeat_interval_ms=repeat_interval_ms
        )
