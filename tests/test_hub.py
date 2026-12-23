# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for the Home Assistant integration hub (custom_components/mceusb_ir/hub.py).

The hub is deliberately free of Home Assistant imports so it can be tested
with plain unittest using a fake MCEUSB device and a synchronous call_soon.
"""

from __future__ import annotations

import importlib
import sys
import threading
import time
import types
import unittest
from pathlib import Path

# Load the integration's pure-Python hub/mceusb modules without executing
# custom_components/mceusb_ir/__init__.py (which imports Home Assistant).
_PACKAGE_DIR = (
    Path(__file__).resolve().parent.parent / "custom_components" / "mceusb_ir"
)
_PACKAGE_NAME = "_mceusb_ir_testpkg"
if _PACKAGE_NAME not in sys.modules:
    _pkg = types.ModuleType(_PACKAGE_NAME)
    _pkg.__path__ = [str(_PACKAGE_DIR)]
    sys.modules[_PACKAGE_NAME] = _pkg
_hub_module = importlib.import_module(f"{_PACKAGE_NAME}.hub")
_mceusb_module = importlib.import_module(f"{_PACKAGE_NAME}.mceusb")

MCEUSBHub = _hub_module.MCEUSBHub
ReceivedFrame = _hub_module.ReceivedFrame
event_attributes = _hub_module.event_attributes
EVENT_TIMINGS_LIMIT = _hub_module.EVENT_TIMINGS_LIMIT
DeviceInfo = _mceusb_module.DeviceInfo
IRFrame = _mceusb_module.IRFrame
MCEUSBError = _mceusb_module.MCEUSBError


class FakeDevice:
    """Minimal MCEUSB stand-in used by the hub."""

    def __init__(self, frames, stop_event, info=None, fail_initialize=False):
        self._frames = list(frames)
        self._stop_event = stop_event
        self.info = info or DeviceInfo(
            emulator_version=2,
            num_txports=0,
            num_rxports=1,
            carrier_hz=37878.0,
            timeout_ms=100.0,
        )
        self.fail_initialize = fail_initialize
        self.initialized = False
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.closed = True
        return False

    def initialize(self):
        if self.fail_initialize:
            raise MCEUSBError("device not found")
        self.initialized = True
        return []

    def wait_for_frame(self, timeout):
        if self._frames:
            frame = self._frames.pop(0)
            if isinstance(frame, Exception):
                raise frame
            return frame
        self._stop_event.wait(min(timeout, 0.01))
        return None


class CallbackRecorder:
    """Synchronous call_soon that records the dispatch results."""

    def __init__(self):
        self.frames: list[ReceivedFrame] = []
        self.availability: list[bool] = []

    def call_soon(self, callback, arg):
        callback(arg)


class HubTests(unittest.TestCase):
    FRAME = [9100, -4450, 600, -550, 600, 600, 600, -1650, 600]

    def _wait_for(self, predicate, timeout=1.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.005)
        return predicate()

    def test_frame_dispatch_filtering_and_availability(self) -> None:
        recorder = CallbackRecorder()
        stop_seen = threading.Event()
        # The fake sets stop_seen when its frames are exhausted, so the hub
        # thread will exit after the last frame.
        frames = [IRFrame(self.FRAME), IRFrame([100]), IRFrame(self.FRAME)]
        holder: dict = {}

        def factory():
            device = FakeDevice(frames, stop_seen)
            holder["device"] = device
            return device

        hub = MCEUSBHub(
            min_timings=8,
            device_factory=factory,
            call_soon=recorder.call_soon,
            retry_delay_s=0.01,
        )
        got_frames = []
        got_avail = []
        hub.add_frame_listener(got_frames.append)
        hub.add_availability_listener(got_avail.append)
        hub.start()

        # Once the 3 frames are consumed the fake returns None forever; stop
        # the hub once the two valid frames have been delivered.
        self.assertTrue(
            self._wait_for(lambda: len(got_frames) == 2),
            f"frames not delivered: {got_frames}",
        )
        hub.stop()

        self.assertTrue(holder["device"].initialized)
        self.assertTrue(holder["device"].closed)
        self.assertEqual(
            [frame.timings for frame in got_frames],
            [self.FRAME, self.FRAME],
        )
        self.assertEqual(got_frames[0].edges, len(self.FRAME))
        self.assertAlmostEqual(
            got_frames[0].duration_ms,
            round(sum(abs(v) for v in self.FRAME) / 1000.0, 2),
        )
        self.assertEqual(got_avail, [True, False])
        self.assertFalse(hub.available)

    def test_unsubscribe_stops_delivery(self) -> None:
        stop = threading.Event()
        hub = MCEUSBHub(
            min_timings=1,
            device_factory=lambda: FakeDevice([IRFrame(self.FRAME)], stop),
            retry_delay_s=0.01,
        )
        got = []
        remove = hub.add_frame_listener(got.append)
        remove()
        hub.add_availability_listener(lambda available: stop.set() if available else None)
        hub.start()
        self.assertTrue(self._wait_for(lambda: stop.is_set()))
        hub.stop()
        self.assertEqual(got, [])

    def test_availability_recovers_after_errors(self) -> None:
        stop = threading.Event()
        calls = {"n": 0}
        frames = [MCEUSBError("unplugged"), IRFrame(self.FRAME)]
        factory_devices = []

        def factory():
            index = calls["n"]
            calls["n"] += 1
            if index == 0:
                device = FakeDevice([], stop, fail_initialize=True)
            elif index == 1:
                device = FakeDevice(frames, stop)
            else:
                device = FakeDevice([], stop)
            factory_devices.append(device)
            return device

        events = []
        hub = MCEUSBHub(
            min_timings=1,
            device_factory=factory,
            retry_delay_s=0.01,
        )
        hub.add_availability_listener(events.append)
        hub.start()
        self.assertTrue(
            self._wait_for(
                lambda: len(events) >= 3 and events[:3] == [True, False, True]
            ),
            f"devices={len(factory_devices)} events={events}",
        )
        hub.stop()
        self.assertEqual(events[:3], [True, False, True])
        self.assertEqual(events[-1], False)
        self.assertEqual(factory_devices[0].closed, True)
        self.assertEqual(factory_devices[1].closed, True)

    def test_stop_before_start_is_safe(self) -> None:
        hub = MCEUSBHub(device_factory=lambda: (_ for _ in ()).throw(AssertionError))
        hub.stop()  # must not raise or try to open the device
        self.assertFalse(hub.available)

    def test_event_attributes_are_bounded(self) -> None:
        short = ReceivedFrame(timings=[1000, -500, 500], edges=3, duration_ms=2.0)
        attrs = event_attributes(short)
        self.assertEqual(attrs["timings"], [1000, -500, 500])
        self.assertEqual(attrs["edges"], 3)
        self.assertEqual(attrs["duration_ms"], 2.0)
        self.assertNotIn("timings_truncated", attrs)

        long_timings = [500] * (EVENT_TIMINGS_LIMIT + 37)
        long = ReceivedFrame(
            timings=long_timings,
            edges=len(long_timings),
            duration_ms=round(sum(long_timings) / 1000.0, 2),
        )
        attrs = event_attributes(long)
        self.assertEqual(len(attrs["timings"]), EVENT_TIMINGS_LIMIT)
        self.assertTrue(attrs["timings_truncated"])
        self.assertEqual(attrs["edges"], len(long_timings))

    def test_availability_not_repeated_when_unchanged(self) -> None:
        hub = MCEUSBHub(device_factory=lambda: (_ for _ in ()).throw(AssertionError))
        got = []
        hub.add_availability_listener(got.append)
        hub._set_available(False)
        ws = []
        hub.add_availability_listener(ws.append)
        hub._set_available(True)
        hub._set_available(True)
        hub._set_available(False)
        self.assertEqual(got, [True, False])
        self.assertEqual(ws, [True, False])


if __name__ == "__main__":
    unittest.main()
