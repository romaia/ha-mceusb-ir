# SPDX-License-Identifier: GPL-2.0-or-later
"""End-to-end tests for MCEUSB against a fake libusb device (no hardware)."""

from __future__ import annotations

import errno
import queue
import threading
import time
import unittest
from unittest import mock

import usb.core

from mceusb import (
    MCEUSB,
    build_ir_writes,
    encode_timing_entries,
)


class FakeEndpointIn:
    def __init__(self, device: "FakeDevice", max_chunk: int = 16):
        self.device = device
        self.bEndpointAddress = 0x82
        self.bmAttributes = 0x03
        self.max_chunk = max_chunk
        self._buf = bytearray()
        self._cond = threading.Condition()

    def push(self, data: bytes) -> None:
        with self._cond:
            self._buf.extend(data)
            self._cond.notify_all()

    def read(self, size: int, timeout: int | None = None):
        limit = min(size, self.max_chunk)
        deadline = time.monotonic() + min((timeout or 50) / 1000.0, 0.01)
        with self._cond:
            while not self._buf:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise usb.core.USBTimeoutError(
                        "Operation timed out", errno=errno.ETIMEDOUT
                    )
                self._cond.wait(remaining)
            take = min(limit, len(self._buf))
            chunk = bytes(self._buf[:take])
            del self._buf[:take]
            return chunk


class FakeEndpointOut:
    def __init__(self, device: "FakeDevice"):
        self.device = device
        self.bEndpointAddress = 0x01
        self.bmAttributes = 0x03
        self.writes: list[bytes] = []
        self._lock = threading.Lock()

    def write(self, data, timeout: int | None = None) -> int:
        data = bytes(data)
        with self._lock:
            self.writes.append(data)
        self.device._on_write(data)
        return len(data)


class FakeInterface(list):
    pass


class FakeConfig:
    def __init__(self, intf: FakeInterface):
        self.intf = intf

    def __getitem__(self, key):
        if key == (0, 0):
            return self.intf
        raise KeyError(key)


class FakeDevice:
    def __init__(self, driver_active: bool = False):
        self.driver_active = driver_active
        self.detach_calls = 0
        self.attach_calls = 0
        self.ep_in = FakeEndpointIn(self, max_chunk=3)
        self.ep_out = FakeEndpointOut(self)
        self.interface = FakeInterface([self.ep_in, self.ep_out])
        self.config = FakeConfig(self.interface)
        self.configuration_set = False

    # USB device API used by MCEUSB
    def is_kernel_driver_active(self, interface: int) -> bool:
        assert interface == 0
        return self.driver_active

    def detach_kernel_driver(self, interface: int) -> None:
        assert interface == 0
        self.driver_active = False
        self.detach_calls += 1

    def attach_kernel_driver(self, interface: int) -> None:
        assert interface == 0
        self.driver_active = True
        self.attach_calls += 1

    def get_active_configuration(self):
        return self.config

    def set_configuration(self) -> None:
        self.configuration_set = True

    # Simulated firmware: answer the init/query commands.
    def _on_write(self, data: bytes) -> None:
        if data == b"\xff\x22":
            self.ep_in.push(b"\xff\x22\x02")
        elif data == b"\xff\x18":
            self.ep_in.push(b"\xff\x18\x01\x02\x03\x04")
        elif data == b"\x9f\x16":
            self.ep_in.push(b"\x9f\x16\x02\x02")
        elif data == b"\x9f\x07":
            self.ep_in.push(b"\x9f\x06\x01\x41")  # 38 kHz-ish carrier
        elif data == b"\x9f\x13":
            self.ep_in.push(b"\x9f\x08\x03")
        elif data == b"\x9f\x0d":
            self.ep_in.push(b"\x9f\x0c\x07\xd0")
        elif data == b"\x9f\x15":
            self.ep_in.push(b"\x9f\x14\x01")
        elif data[:2] == b"\xff\x11":
            port = data[2]
            self.ep_in.push(bytes((0xFF, 0x11, port, 0, 0, 0, 0)))


class MCEUSBFakeDeviceTests(unittest.TestCase):
    def open_device(self, fake: FakeDevice) -> MCEUSB:
        dev = MCEUSB(debug=False, idle_gap_s=0.05)
        patches = [
            mock.patch("usb.core.find", return_value=fake),
            mock.patch("usb.util.claim_interface"),
            mock.patch("usb.util.release_interface"),
            mock.patch("usb.util.dispose_resources"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        dev.open()
        self.addCleanup(dev.close)
        return dev

    def test_initialize_queries_and_configures_device(self) -> None:
        fake = FakeDevice()
        dev = self.open_device(fake)
        responses = dev.initialize(response_wait_s=0.12, port_wait_s=0.08)

        info = dev.info
        self.assertEqual(info.emulator_version, 2)
        self.assertEqual(info.num_txports, 2)
        self.assertEqual(info.num_rxports, 2)
        self.assertEqual(info.reported_tx_mask, 0x03)
        self.assertEqual(info.rx_port_mask, 0x01)
        self.assertAlmostEqual(info.timeout_ms, 100.0)
        self.assertAlmostEqual(info.carrier_hz, 2_500_000 / 66)
        self.assertEqual(set(info.port_status), {0, 1})
        self.assertEqual(info.txports_cabled, 0x03)
        self.assertEqual(dev.tx_mask, 0x06)
        self.assertEqual(info.tx_mask, 0x06)

        # The exact kernel default TX mask was written, plus the 100 ms timeout.
        self.assertIn(b"\x9f\x08\x06", fake.ep_out.writes)
        self.assertIn(b"\x9f\x0c\x07\xd0", fake.ep_out.writes)
        raws = [r.raw for r in responses]
        self.assertIn(b"\xff\x22\x02", raws)
        self.assertIn(bytes((0xFF, 0x11, 0, 0, 0, 0, 0)), raws)
        self.assertIn(bytes((0xFF, 0x11, 1, 0, 0, 0, 0)), raws)

    def test_detaches_and_reattaches_kernel_driver(self) -> None:
        fake = FakeDevice(driver_active=True)
        dev = MCEUSB()
        with mock.patch("usb.core.find", return_value=fake), \
             mock.patch("usb.util.claim_interface") as claim, \
             mock.patch("usb.util.release_interface") as release, \
             mock.patch("usb.util.dispose_resources"):
            dev.open()
            self.assertEqual(fake.detach_calls, 1)
            self.assertFalse(fake.driver_active)
            claim.assert_called_once_with(fake, 0)
            self.assertTrue(dev._detached_kernel_driver)
            dev.close()
            release.assert_called_once_with(fake, 0)
            self.assertEqual(fake.attach_calls, 1)
            self.assertTrue(fake.driver_active)

    def test_receives_frame_from_fake_endpoint(self) -> None:
        fake = FakeDevice()
        dev = self.open_device(fake)
        dev.initialize(response_wait_s=0.1, port_wait_s=0.06)
        dev.drain_events(0.02)

        frame_bytes = bytes((
            0x85,              # 5 samples
            0x80 | 20, 20,     # pulse 1000us, space 1000us
            0x80 | 11, 33,     # pulse 550us, space 1650us
            0x80 | 11,         # pulse 550us
            0x80,              # end of signal
        ))
        fake.ep_in.push(frame_bytes)
        frame = dev.wait_for_frame(1.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.timings, [1000, -1000, 550, -1650, 550])

    def test_transmit_writes_carrier_mask_and_repeats(self) -> None:
        fake = FakeDevice()
        dev = self.open_device(fake)
        dev.initialize(response_wait_s=0.1, port_wait_s=0.06)
        before = len(fake.ep_out.writes)

        timings = [9000, -4500, 562, -562, 562]
        dev.transmit(timings, modulation=36000, repeat_count=1, repeat_interval_ms=5)
        new_writes = fake.ep_out.writes[before:]
        expected_ir = build_ir_writes(timings)

        self.assertEqual(new_writes[0], b"\x9f\x06\x01\x45")  # 36 kHz: p=1, d=69
        self.assertEqual(new_writes[1], b"\x9f\x08\x06")
        self.assertEqual(len(new_writes), 2 + 2 * len(expected_ir))
        self.assertEqual(new_writes[2:2 + len(expected_ir)], expected_ir)
        self.assertEqual(
            new_writes[2 + len(expected_ir):], expected_ir
        )
        # The raw IR write contains the computed entries and the 0x80 trailer.
        self.assertEqual(
            expected_ir[0][1:-1],
            bytes(encode_timing_entries(timings)),
        )

    def test_wait_for_frame_times_out_without_data(self) -> None:
        fake = FakeDevice()
        dev = self.open_device(fake)
        started = time.monotonic()
        self.assertIsNone(dev.wait_for_frame(0.1))
        self.assertLess(time.monotonic() - started, 0.8)

    def test_tx_mask_override(self) -> None:
        fake = FakeDevice()
        dev = self.open_device(fake)
        dev.initialize(response_wait_s=0.08, port_wait_s=0.04)
        dev.configure_tx_mask(0x02)
        self.assertEqual(dev.tx_mask, 0x02)
        self.assertEqual(fake.ep_out.writes[-1], b"\x9f\x08\x02")


if __name__ == "__main__":
    unittest.main()
