"""USB reader hub for the MCEUSB IR Receiver integration (pure Python, no HA imports)."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .const import DEFAULT_IDLE_GAP_MS, DEFAULT_MIN_TIMINGS
from .mceusb import DeviceInfo, IRFrame, MCEUSB, MCEUSBError

_LOGGER = logging.getLogger(__name__)

RETRY_DELAY_S = 5.0
EVENT_TIMINGS_LIMIT = 200


@dataclass(frozen=True, slots=True)
class ReceivedFrame:
    """One received IR frame, ready to hand to HA entities."""

    timings: list[int]
    edges: int
    duration_ms: float


def event_attributes(frame: ReceivedFrame) -> dict[str, Any]:
    """Build bounded attributes for the generic event entity.

    A held remote button can combine many repeat frames into one very long
    timings list.  Home Assistant refuses to record event attributes above
    16384 bytes, so keep at most EVENT_TIMINGS_LIMIT entries (enough for the
    first frame of any common protocol) and flag truncation.
    """
    attributes: dict[str, Any] = {
        "edges": frame.edges,
        "duration_ms": frame.duration_ms,
    }
    if len(frame.timings) <= EVENT_TIMINGS_LIMIT:
        attributes["timings"] = list(frame.timings)
    else:
        attributes["timings"] = list(frame.timings[:EVENT_TIMINGS_LIMIT])
        attributes["timings_truncated"] = True
    return attributes


def describe_device(info: DeviceInfo) -> str:
    """Human-readable summary of the dongle's reported capabilities."""
    carrier = f"{info.carrier_hz:.0f} Hz" if info.carrier_hz else "unknown"
    emver = info.emulator_version if info.emulator_version is not None else "?"
    return (
        f"emulator v{emver}, TX ports={info.num_txports}, "
        f"RX sensors={info.num_rxports}, carrier={carrier}, "
        f"RX timeout={info.timeout_ms} ms"
    )


class MCEUSBHub:
    """Owns the background thread that reads frames from the USB dongle.

    All listener callbacks are invoked through ``call_soon`` (by default
    synchronously; the integration passes ``hass.loop.call_soon_threadsafe``)
    so entity callbacks always run on the event loop.
    """

    def __init__(
        self,
        *,
        min_timings: int = DEFAULT_MIN_TIMINGS,
        idle_gap_ms: int = DEFAULT_IDLE_GAP_MS,
        device_factory: Callable[[], Any] | None = None,
        call_soon: Callable[[Callable[..., Any], Any], None] | None = None,
        retry_delay_s: float = RETRY_DELAY_S,
    ) -> None:
        self.min_timings = max(1, int(min_timings))
        self.idle_gap_ms = max(10, int(idle_gap_ms))
        self._device_factory = device_factory
        self._call_soon = call_soon or (lambda callback, arg: callback(arg))
        self._retry_delay_s = retry_delay_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._available = False
        self._frame_listeners: set[Callable[[ReceivedFrame], None]] = set()
        self._availability_listeners: set[Callable[[bool], None]] = set()

    # -- state -------------------------------------------------------------
    @property
    def available(self) -> bool:
        return self._available

    def _make_device(self) -> MCEUSB:
        if self._device_factory is not None:
            return self._device_factory()
        return MCEUSB(
            debug=_LOGGER.isEnabledFor(logging.DEBUG),
            idle_gap_s=self.idle_gap_ms / 1000.0,
        )

    # -- listeners ---------------------------------------------------------
    def add_frame_listener(
        self, listener: Callable[[ReceivedFrame], None]
    ) -> Callable[[], None]:
        self._frame_listeners.add(listener)

        def remove() -> None:
            self._frame_listeners.discard(listener)

        return remove

    def add_availability_listener(
        self, listener: Callable[[bool], None]
    ) -> Callable[[], None]:
        self._availability_listeners.add(listener)

        def remove() -> None:
            self._availability_listeners.discard(listener)

        return remove

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="mceusb-ir-reader", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout)
        self._set_available(False)

    # -- internals ---------------------------------------------------------
    def _set_available(self, available: bool) -> None:
        available = bool(available)
        changed = available != self._available
        self._available = available
        if not changed:
            return
        for listener in list(self._availability_listeners):
            self._call_soon(listener, available)

    def _publish_frame(self, raw: IRFrame) -> None:
        timings = list(raw.timings)
        if len(timings) < self.min_timings:
            _LOGGER.debug(
                "Ignoring short frame (%d timings < %d): %s",
                len(timings),
                self.min_timings,
                timings,
            )
            return
        frame = ReceivedFrame(
            timings=timings,
            edges=len(timings),
            duration_ms=round(sum(abs(value) for value in timings) / 1000.0, 2),
        )
        _LOGGER.debug(
            "Received IR frame: %d edges, %s ms", frame.edges, frame.duration_ms
        )
        for listener in list(self._frame_listeners):
            self._call_soon(listener, frame)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                with self._make_device() as device:
                    device.initialize()
                    if self._stop.is_set():
                        return
                    _LOGGER.info("SRM5100 receiver ready (%s)", describe_device(device.info))
                    self._set_available(True)
                    while not self._stop.is_set():
                        frame = device.wait_for_frame(0.5)
                        if frame is not None:
                            self._publish_frame(frame)
            except MCEUSBError as exc:
                _LOGGER.warning("IR receiver unavailable: %s", exc)
            except Exception:  # noqa: BLE001 - keep the reader alive
                _LOGGER.exception("Unexpected error in IR receiver loop")
            finally:
                self._set_available(False)
            if self._stop.is_set():
                return
            _LOGGER.info("Retrying IR receiver in %.0f s", self._retry_delay_s)
            self._stop.wait(self._retry_delay_s)
