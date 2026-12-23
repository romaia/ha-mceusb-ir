# SPDX-License-Identifier: GPL-2.0-or-later
"""Offline unit tests for the userspace eHome (mceusb) protocol codec."""

from __future__ import annotations

import unittest

from mceusb import (
    CommandResponse,
    IRFrame,
    MCEStreamParser,
    build_ir_writes,
    carrier_params,
    carrier_from_params,
    command_response_size,
    encode_timing_entries,
    kernel_default_tx_mask,
)


def raw_packets(entries: list[int], group_size: int = 30) -> bytes:
    """Encode raw sample bytes with 0x80|count headers and a 0x80 trailer."""
    out = bytearray()
    for start in range(0, len(entries), group_size):
        group = entries[start : start + group_size]
        out.append(0x80 | len(group))
        out.extend(group)
    out.append(0x80)
    return bytes(out)


def sample(pulse: bool, units: int) -> int:
    assert 0 < units <= 127
    return units | (0x80 if pulse else 0)


class ParserTests(unittest.TestCase):
    def test_parses_simple_frame_in_tiny_chunks(self) -> None:
        # 9000us = 180 units -> two entries (127 + 53), as the hardware sends it.
        entries = [
            sample(True, 127),
            sample(True, 53),
            sample(False, 90),   # 4500us
            sample(True, 11),    # 550us
            sample(False, 33),   # 1650us
            sample(True, 11),
            sample(False, 11),
            sample(True, 11),
        ]
        stream = raw_packets(entries, group_size=4)
        parser = MCEStreamParser()
        events: list[object] = []
        for i in range(0, len(stream), 1):
            events.extend(parser.feed(stream[i : i + 1]))
        frames = [e for e in events if isinstance(e, IRFrame)]
        self.assertEqual(len(frames), 1)
        self.assertEqual(
            frames[0].timings,
            [9000, -4500, 550, -1650, 550, -550, 550],
        )

    def test_merges_split_long_space_and_pulse(self) -> None:
        # 10000us pulse = 200 units -> 127 + 73; 10000us space likewise.
        entries = [
            sample(True, 127), sample(True, 73),
            sample(False, 127), sample(False, 73),
            sample(True, 20),
            sample(False, 20),
            sample(True, 20),
        ]
        parser = MCEStreamParser()
        events = parser.feed(raw_packets(entries), now=10.0)
        self.assertEqual(len(events), 1)
        frame = events[0]
        self.assertIsInstance(frame, IRFrame)
        self.assertEqual(frame.timings, [10000, -10000, 1000, -1000, 1000])

    def test_trims_trailing_space_and_stray_leading_space(self) -> None:
        entries = [
            sample(False, 20),  # stray leading space
            sample(True, 20),
            sample(False, 60),
            sample(True, 20),
            sample(False, 200 - 127),  # trailing space continues...
        ]
        parser = MCEStreamParser()
        events = parser.feed(raw_packets(entries), now=10.0)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].timings, [1000, -3000, 1000])

    def test_multiple_frames_and_interleaved_commands(self) -> None:
        frame1 = raw_packets(
            [sample(True, 20), sample(False, 20), sample(True, 20)]
        )
        emver = bytes((0xFF, 0x22, 0x02))
        numports = bytes((0x9F, 0x16, 0x02, 0x02))
        frame2 = raw_packets(
            [sample(True, 30), sample(False, 10), sample(True, 10)]
        )
        stream = emver + frame1 + numports + frame2
        parser = MCEStreamParser()
        events: list[object] = []
        for i in range(0, len(stream), 2):
            events.extend(parser.feed(stream[i : i + 2], now=10.0))

        responses = [e for e in events if isinstance(e, CommandResponse)]
        frames = [e for e in events if isinstance(e, IRFrame)]
        self.assertEqual([r.raw for r in responses], [emver, numports])
        self.assertEqual(responses[0].data, b"\x02")
        self.assertEqual(responses[1].data, b"\x02\x02")
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0].timings, [1000, -1000, 1000])
        self.assertEqual(frames[1].timings, [1500, -500, 500])

    def test_many_samples_spanning_packets(self) -> None:
        entries = []
        expected = []
        for i in range(70):
            pulse = (i % 2) == 0
            entries.append(sample(pulse, 10 + (i % 5)))
            expected.append((1 if pulse else -1) * (10 + (i % 5)) * 50)
        # The frame has an even number of samples, so it ends with a space,
        # which the parser trims.
        parser = MCEStreamParser()
        events = parser.feed(raw_packets(entries), now=10.0)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].timings, expected[:-1])

    def test_command_response_spanning_reads(self) -> None:
        # Port status response: cmd ff, subcmd 11, five data bytes.
        raw = bytes((0xFF, 0x11, 0x00, 0x00, 0x00, 0x00, 0x00))
        parser = MCEStreamParser()
        events: list[object] = []
        for b in raw:
            events.extend(parser.feed(bytes((b,)), now=10.0))
        self.assertEqual(len(events), 1)
        resp = events[0]
        self.assertIsInstance(resp, CommandResponse)
        self.assertEqual((resp.cmd, resp.subcmd), (0xFF, 0x11))
        self.assertEqual(resp.data, b"\x00\x00\x00\x00\x00")
        self.assertEqual(resp.raw, raw)

    def test_zero_data_length_responses(self) -> None:
        parser = MCEStreamParser()
        events = parser.feed(bytes((0x9F, 0x81, 0xFF, 0xFE)), now=10.0)
        self.assertEqual(len(events), 2)
        self.assertEqual((events[0].cmd, events[0].subcmd), (0x9F, 0x81))
        self.assertEqual(events[0].data, b"")
        self.assertEqual((events[1].cmd, events[1].subcmd), (0xFF, 0xFE))
        self.assertEqual(events[1].data, b"")

    def test_idle_flush_ends_partial_frame(self) -> None:
        parser = MCEStreamParser(idle_gap_s=0.15)
        stream = raw_packets([sample(True, 20), sample(False, 20), sample(True, 20)])
        # Remove the trailer so only the idle timeout can end the frame.
        partial = stream[:-1]
        events = parser.feed(partial, now=100.0)
        self.assertEqual(events, [])
        self.assertIsNone(parser.flush_idle(now=100.1))
        frame = parser.flush_idle(now=100.2)
        self.assertIsInstance(frame, IRFrame)
        self.assertEqual(frame.timings, [1000, -1000, 1000])
        # Feeding the next frame after the gap must not glue it onto the old one.
        events = parser.feed(
            raw_packets([sample(True, 10), sample(False, 10), sample(True, 10)]),
            now=100.5,
        )
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], IRFrame)
        self.assertEqual(events[0].timings, [500, -500, 500])
        self.assertIsNone(parser.flush_idle(now=100.7))

    def test_feed_flushes_frame_before_new_frame_after_gap(self) -> None:
        parser = MCEStreamParser(idle_gap_s=0.15)
        first = raw_packets([sample(True, 20), sample(False, 20), sample(True, 20)])
        second = raw_packets([sample(True, 10), sample(False, 10), sample(True, 10)])
        self.assertEqual(parser.feed(first[:-1], now=100.0), [])
        events = parser.feed(second, now=100.5)
        frames = [e for e in events if isinstance(e, IRFrame)]
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0].timings, [1000, -1000, 1000])
        self.assertEqual(frames[1].timings, [500, -500, 500])

    def test_unknown_or_empty_payloads_do_not_emit_frames(self) -> None:
        parser = MCEStreamParser()
        events = parser.feed(bytes((0x80,)), now=10.0)
        self.assertEqual(events, [])
        # A raw header with a zero sample byte produces no timings.
        events = parser.feed(bytes((0x81, 0x00, 0x80)), now=10.0)
        self.assertEqual(events, [])


class CodecTests(unittest.TestCase):
    NEC_LIKE = [9000, -4500, 562, -1687, 562, -562, 562]

    def test_round_trip_through_parser(self) -> None:
        writes = build_ir_writes(self.NEC_LIKE)
        self.assertTrue(all(len(w) <= 128 for w in writes))
        parser = MCEStreamParser()
        events: list[object] = []
        stream = b"".join(writes)
        for i in range(0, len(stream), 3):
            events.extend(parser.feed(stream[i : i + 3], now=10.0))
        frames = [e for e in events if isinstance(e, IRFrame)]
        self.assertEqual(len(frames), 1)
        # Durations are quantised down to multiples of 50us by division, as in
        # the kernel driver.
        expected = [9000, -4500, 550, -1650, 550, -550, 550]
        self.assertEqual(frames[0].timings, expected)

    def test_long_durations_are_split_into_chunks(self) -> None:
        entries = encode_timing_entries([10000, -10000, 7000, 100])
        self.assertEqual(
            entries,
            [
                0xFF, 0x80 | 73,        # pulse 127 + 73 = 200 units
                0x7F, 73,               # space 127 + 73 = 200 units
                0xFF, 0x80 | 13,        # pulse 127 + 13 = 140 units
                0x82,                   # pulse 2 units (100us -> 2 units)
            ],
        )
        # Note: 7000 is a pulse immediately followed by another pulse (100),
        # which the parser will merge. Check write round-trip below instead.
        writes = build_ir_writes([10000, -10000, 7000, -7000, 1000])
        parser = MCEStreamParser()
        events = parser.feed(b"".join(writes), now=10.0)
        self.assertEqual(len(events), 1)
        self.assertEqual(
            events[0].timings, [10000, -10000, 7000, -7000, 1000]
        )

    def test_packet_header_every_30_samples(self) -> None:
        timings: list[int] = []
        for i in range(75):
            timings.append(500 if i % 2 == 0 else -500)
        if timings[-1] < 0:
            timings.append(500)
        writes = build_ir_writes(timings)
        self.assertTrue(all(len(w) <= 128 for w in writes))
        blob = b"".join(writes)
        self.assertEqual(blob[-1], 0x80)
        # Walk the packets and check every header's count matches its payload.
        pos = 0
        packet_count = 0
        while pos < len(blob) - 1:
            header = blob[pos]
            self.assertEqual(header & 0xE0, 0x80)
            self.assertNotEqual(header, 0x80)
            count = header & 0x1F
            self.assertGreater(count, 0)
            self.assertLessEqual(count, 30)
            pos += 1 + count
            packet_count += 1
        self.assertEqual(pos, len(blob) - 1)
        self.assertEqual(packet_count, 3)  # 76 entries -> 30 + 30 + 16

    def test_writes_never_exceed_buffer_limit(self) -> None:
        timings = []
        for i in range(300):
            timings.append(2000 if i % 2 == 0 else -2000)
        timings.append(1000)
        writes = build_ir_writes(timings)
        self.assertTrue(writes)
        self.assertTrue(all(0 < len(w) <= 128 for w in writes))
        self.assertEqual(writes[-1][-1], 0x80)

    def test_empty_timings_only_emits_trailer(self) -> None:
        self.assertEqual(build_ir_writes([]), [b"\x80"])

    def test_sub_50us_values_are_dropped(self) -> None:
        self.assertEqual(encode_timing_entries([49, -49, 50, -50]), [0x81, 0x01])


class SupportingTests(unittest.TestCase):
    def test_carrier_params(self) -> None:
        self.assertEqual(carrier_params(38000), (1, 65))
        self.assertEqual(carrier_params(36000), (1, 69))
        # Prescaler 0 is selected whenever the divisor fits in 8 bits.
        self.assertEqual(carrier_params(40000), (0, 250))
        self.assertEqual(carrier_params(56000), (0, 178))
        # Actual carrier matches the kernel's (p, d) encoding.
        self.assertAlmostEqual(carrier_from_params(1, 65), 2_500_000 / 66)
        self.assertAlmostEqual(carrier_from_params(0, 250), 10_000_000 / 251)
        with self.assertRaises(ValueError):
            carrier_params(0)
        with self.assertRaises(ValueError):
            carrier_params(-100)

    def test_command_response_sizes(self) -> None:
        self.assertEqual(command_response_size(0xFF, 0x22), 1)
        self.assertEqual(command_response_size(0xFF, 0x11), 5)
        self.assertEqual(command_response_size(0xFF, 0x0B), 4)
        self.assertEqual(command_response_size(0xFF, 0x18), 4)
        self.assertEqual(command_response_size(0x9F, 0x16), 2)
        self.assertEqual(command_response_size(0x9F, 0x06), 2)
        self.assertEqual(command_response_size(0x9F, 0x0C), 2)
        self.assertEqual(command_response_size(0x9F, 0x08), 1)
        self.assertEqual(command_response_size(0x9F, 0x14), 1)
        self.assertEqual(command_response_size(0x9F, 0x81), 0)
        self.assertEqual(command_response_size(0x9F, 0xFE), 0)
        self.assertEqual(command_response_size(0x00, 0xFF), 1)

    def test_kernel_default_tx_mask(self) -> None:
        self.assertEqual(kernel_default_tx_mask(2, None), 0x06)
        self.assertEqual(kernel_default_tx_mask(2, 0x03), 0x06)
        # With only one emitter the kernel keeps the hardware-reported value.
        self.assertEqual(kernel_default_tx_mask(1, 0x01), 0x01)
        self.assertEqual(kernel_default_tx_mask(1, None), 0x00)

    def test_response_description(self) -> None:
        r = CommandResponse(0xFF, 0x22, b"\x02", b"\xff\x22\x02")
        self.assertIn("version 2", r.describe())
        r = CommandResponse(0x9F, 0x16, b"\x02\x02", b"\x9f\x16\x02\x02")
        self.assertIn("num TX ports", r.describe())
        r = CommandResponse(0x9F, 0x0C, b"\x07\xd0", b"\x9f\x0c\x07\xd0")
        self.assertIn("100.0 ms", r.describe())
        r = CommandResponse(0x9F, 0x81, b"", b"\x9f\x81")
        self.assertIn("TX timeout", r.describe())


if __name__ == "__main__":
    unittest.main()
