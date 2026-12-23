#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""PoC CLI: capture an IR signal from a remote with a Philips SRM5100 and replay it.

The transceiver is driven entirely from userspace via libusb; the kernel mceusb
driver does not need to be loaded (and is temporarily detached if present).

Usage (with uv):
    uv run ir_poc.py info
    uv run ir_poc.py record button.json
    uv run ir_poc.py replay button.json
    uv run ir_poc.py sniff
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

from mceusb import (
    CommandResponse,
    DEFAULT_CARRIER_HZ,
    IRFrame,
    MCEUSB,
    MCEUSBError,
    MCE_CMD_PORT_IR,
    MCE_CMD_PORT_SYS,
    MCE_RSP_CMD_ILLEGAL,
    MCE_RSP_TX_TIMEOUT,
)

log = logging.getLogger("ir_poc")


def emit(text: str) -> None:
    print(text, flush=True)


def note(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def cmd_info(args: argparse.Namespace) -> int:
    with MCEUSB(debug=args.debug) as dev:
        responses = dev.initialize()
        info = dev.info
        emit("USB device      : 0471:060d (SRM5100 eHome transceiver)")
        emit(f"Init responses  : {len(responses)}")
        for response in responses:
            emit(f"  {response}")
        emit("Capabilities:")
        emit(f"  emulator ver  : {info.emulator_version}")
        emit(f"  TX ports      : {info.num_txports}")
        emit(f"  RX sensors    : {info.num_rxports}")
        if info.txports_cabled:
            emit(f"  TX cabled mask: {info.txports_cabled:#04x}")
        if info.carrier_hz is not None:
            emit(f"  carrier       : {info.carrier_hz:.0f} Hz")
        if info.timeout_ms is not None:
            emit(f"  RX timeout    : {info.timeout_ms:.0f} ms")
        if info.rx_port_mask is not None:
            which = "short-range" if info.rx_port_mask & 0x02 else "long-range"
            emit(f"  RX port mask  : {info.rx_port_mask:#04x} ({which} active)")
        if dev.tx_mask is not None:
            emit(f"  TX mask set   : {dev.tx_mask:#04x}")
        else:
            emit("  TX mask set   : n/a")
    return 0


def cmd_record(args: argparse.Namespace) -> int:
    idle_gap_s = args.idle_gap_ms / 1000.0
    with MCEUSB(debug=args.debug, idle_gap_s=idle_gap_s) as dev:
        dev.initialize()
        # Throw away anything that arrived during init.
        dev.drain_events(0.05)

        note(f"Listening for an IR signal (timeout {args.timeout:g}s); point a remote and press a button...")
        started = time.monotonic()
        deadline = started + args.timeout
        frame = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            candidate = dev.wait_for_frame(remaining)
            if candidate is None:
                break
            if len(candidate.timings) < args.min_timings:
                note(f"Ignoring short glitch frame ({len(candidate.timings)} timings)")
                continue
            frame = candidate
            break
        if frame is None:
            note("No valid IR signal received before timeout.")
            return 1
        elapsed_ms = (time.monotonic() - started) * 1000.0
        payload = frame.to_dict(modulation=args.carrier)
        args.output.write_text(json.dumps(payload, indent=2) + "\n")
        emit(
            f"Captured {len(frame.timings)} timings in {elapsed_ms:.0f} ms -> {args.output}"
        )
        emit(f"timings (us): {frame.timings}")
        note(
            f"Saved carrier modulation {args.carrier} Hz. The long-range receiver does not "
            "measure carrier frequency; use --carrier when recording if your remote "
            "uses something other than 38 kHz (NEC/Samsung=38k, RC5/RC6=36k, Sony=40k)."
        )
    return 0


def _load_capture(path: Path) -> tuple[list[int], int | None]:
    payload = json.loads(path.read_text())
    if isinstance(payload, dict):
        timings = payload.get("timings")
        modulation = payload.get("modulation")
    else:
        timings, modulation = payload, None
    if not isinstance(timings, list) or not timings:
        raise ValueError(f"{path}: missing or empty 'timings' list")
    try:
        timings = [int(t) for t in timings]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{path}: timings must be integers") from exc
    if modulation is not None:
        modulation = int(modulation)
    return timings, modulation


def cmd_replay(args: argparse.Namespace) -> int:
    try:
        timings, saved_modulation = _load_capture(args.input)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        note(f"Could not load {args.input}: {exc}")
        return 2

    modulation = args.carrier if args.carrier is not None else saved_modulation
    if modulation is None:
        modulation = DEFAULT_CARRIER_HZ

    with MCEUSB(debug=args.debug) as dev:
        dev.initialize()
        if args.tx_mask is not None:
            dev.configure_tx_mask(args.tx_mask)
        note(
            f"Transmitting {len(timings)} timings, carrier {modulation} Hz, "
            f"{args.repeat + 1} frame(s)..."
        )
        dev.transmit(
            timings,
            modulation=modulation,
            repeat_count=args.repeat,
            repeat_interval_ms=args.interval_ms,
        )
        # Give the device time to report TX errors (e.g. TX underrun/trailer problems).
        events = dev.drain_events(0.2)
        errors = []
        for event in events:
            if not isinstance(event, CommandResponse):
                continue
            if event.cmd == MCE_CMD_PORT_IR and event.subcmd == MCE_RSP_TX_TIMEOUT:
                errors.append(event)
            elif event.subcmd == MCE_RSP_CMD_ILLEGAL:
                errors.append(event)
        if errors:
            for event in errors:
                note(f"Device reported an error: {event}")
            return 1

        emit(
            f"Sent {len(timings)} timings (carrier {modulation} Hz, "
            f"repeats {args.repeat}) using TX mask {dev.tx_mask:#04x}."
        )
    return 0


def cmd_sniff(args: argparse.Namespace) -> int:
    with MCEUSB(debug=args.debug) as dev:
        dev.initialize()
        note("Listening for IR frames (Ctrl-C to stop)...")
        count = 0
        try:
            while args.count == 0 or count < args.count:
                frame = dev.wait_for_frame(1.0)
                if frame is None:
                    continue
                count += 1
                emit(json.dumps(frame.to_dict(modulation=args.carrier)))
        except KeyboardInterrupt:
            note("Stopped.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Userspace IR capture/replay PoC for the Philips SRM5100 (0471:060d)."
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="log driver details (repeat for more)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="log raw USB transfers and protocol events",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_info = sub.add_parser("info", help="initialise the device and print its capabilities")
    p_info.set_defaults(func=cmd_info)

    p_rec = sub.add_parser("record", help="capture one IR frame from a remote into a JSON file")
    p_rec.add_argument("output", type=Path, help="path of the JSON capture to write")
    p_rec.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="seconds to wait for a signal (default: 30)",
    )
    p_rec.add_argument(
        "--carrier",
        type=int,
        default=DEFAULT_CARRIER_HZ,
        help="modulation stored with the capture (the long-range receiver cannot measure it; default: 38000)",
    )
    p_rec.add_argument(
        "--idle-gap-ms",
        type=float,
        default=150.0,
        help="treat a quiet period longer than this as end of frame (default: 150)",
    )
    p_rec.add_argument(
        "--min-timings",
        type=int,
        default=8,
        help="ignore frames with fewer alternating timings as glitches (default: 8)",
    )
    p_rec.set_defaults(func=cmd_record)

    p_rep = sub.add_parser("replay", help="transmit a captured JSON frame")
    p_rep.add_argument("input", type=Path, help="JSON capture from 'record'")
    p_rep.add_argument(
        "--carrier",
        type=int,
        default=None,
        help="carrier frequency in Hz (default: modulation from the file, else 38000)",
    )
    p_rep.add_argument(
        "--repeat",
        type=int,
        default=0,
        help="number of extra frame repetitions (default: 0 -> send once)",
    )
    p_rep.add_argument(
        "--interval-ms",
        type=float,
        default=100.0,
        help="gap between repeated frames in ms (default: 100)",
    )
    p_rep.add_argument(
        "--tx-mask",
        type=lambda value: int(value, 0),
        default=None,
        help="raw SETIRTXPORTS mask override, e.g. 0x06 (default: kernel-compatible value)",
    )
    p_rep.set_defaults(func=cmd_replay)

    p_sniff = sub.add_parser("sniff", help="continuously print received IR frames as JSON lines")
    p_sniff.add_argument(
        "--carrier",
        type=int,
        default=DEFAULT_CARRIER_HZ,
        help="modulation included in printed JSON (default: 38000)",
    )
    p_sniff.add_argument(
        "--count",
        type=int,
        default=0,
        help="stop after this many frames (0 = run until Ctrl-C)",
    )
    p_sniff.set_defaults(func=cmd_sniff)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    level = logging.WARNING
    if args.debug:
        level = logging.DEBUG
    elif args.verbose >= 2:
        level = logging.DEBUG
    elif args.verbose == 1:
        level = logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        return int(args.func(args))
    except MCEUSBError as exc:
        note(f"Error: {exc}")
        return 1
    except KeyboardInterrupt:
        note("Interrupted.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
