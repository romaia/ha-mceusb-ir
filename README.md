# SRM5100 userspace IR capture/replay PoC

A small **userspace driver + CLI** for the Philips SRM5100 eHome infrared
transceiver (`0471:060d`, the device that reports itself as
`SF+ Dongle(e.d)`).

It talks to the USB device directly through libusb/pyusb — **no kernel driver
is required** (the Linux `mceusb` module can be absent, as it is on Home
Assistant OS). The eHome/MCE protocol is reimplemented from the kernel
`drivers/media/rc/mceusb.c` driver.

What it does:

- initialises the device, prints its capabilities (`info`)
- captures a raw IR signal from a remote into a JSON timing list (`record`)
- replays a captured signal (`replay`)
- continuously dumps received frames as JSON lines (`sniff`)

The timings use the same convention as Home Assistant's MQTT infrared
entities: alternating signed microseconds, **positive = carrier on (pulse)**,
**negative = carrier off (space)**.

## Files

- `mceusb.py` — the userspace driver: USB claim/init, stream parser, command
  helpers, raw IR TX encoder.
- `ir_poc.py` — CLI (`info`, `record`, `replay`, `sniff`).
- `tests/test_mceusb.py` — unit tests for the parser, packetizer and helpers.
- `tests/test_device_fake.py` — integration tests of `MCEUSB` (open, init,
  detach/reattach, RX, TX) against a fake libusb device.
- `pyproject.toml` / `uv.lock` — project metadata and pinned dependencies,
  managed by [uv](https://docs.astral.sh/uv/).

## Setup

Dependencies are managed with `uv` (`pyusb` is the only one). This creates
`.venv` from the lock file:

```sh
uv sync
```

`libusb-1.0.so.0` must be installed on the system (it already is on this
machine, and on HAOS the add-on image would install it).

## Quick start

Run the script with `uv run`:

```sh
# 1. Initialise, query capabilities, no IR sent
uv run ir_poc.py info

# 2. Point a remote at the dongle and press a button
#    (saves JSON with timings + modulation; default carrier 38000)
uv run ir_poc.py record button.json

# 3. Replay it (e.g. at a TV/AC/receiver)
uv run ir_poc.py replay button.json

# Useful variations
uv run ir_poc.py record rc6-button.json --carrier 36000
uv run ir_poc.py replay rc6-button.json --repeat 2 --interval-ms 40
uv run ir_poc.py replay button.json --carrier 36000   # override carrier
uv run ir_poc.py replay button.json --tx-mask 0x06    # override SETIRTXPORTS
uv run ir_poc.py sniff                                # keep listening
```

**On this machine**, the device node is currently root-only
(`crw-rw-r-- root root`) and the USB interface is claimed by the `mceusb`
kernel driver, so the USB access needs root. Run the same script inside uv's
environment via the uv-managed `.venv`:

```sh
sudo .venv/bin/python ir_poc.py info
sudo .venv/bin/python ir_poc.py record button.json
sudo .venv/bin/python ir_poc.py replay button.json
```

(If your `sudo` setup can find `uv` and the project environment is already
synced, `sudo uv run --no-sync ir_poc.py ...` works too — `sudo` usually
resets `PATH`, which is why the direct `.venv` path is shown here.)

The tool detects the kernel driver, detaches it for the duration of the run,
and tries to reattach it on exit.

Add `-v` for driver logs and `--debug` to see raw USB packets and parsed
protocol events.

`record` writes:

```json
{
  "timings": [9000, -4500, 562, -1687, ...],
  "modulation": 38000
}
```

The long-range receive sensor does **not** measure carrier frequency, so the
saved modulation is just what you pass via `--carrier` (or the 38 kHz
default). Typical carriers: NEC/Samsung 38 kHz, RC5/RC6 36 kHz, Sony 40 kHz.
Use `--carrier` on `replay` if needed. The default 38 kHz is enough for NEC
remotes and most TVs/ACs.

The `TX mask` default reproduces the kernel's gen2 calculation for this
dongle (`0x06` from logical mask `0x03`). If transmission does not work on
your unit, try `--tx-mask` values `0x06`, `0x02`, `0x04`, `0x01`.

## Driver handling / permissions

If the kernel `mceusb` driver is bound, libusb detaches it via
`USBDEVFS_DISCONNECT`. Nothing else is needed on a system where the driver is
not loaded (e.g. HAOS); if the device is not claimed by any driver, libusb
just claims interface 0.

After running with `sudo`, the tool tries to reattach the kernel driver. If a
run is interrupted and the device is left without its kernel driver, rebind
it with:

```sh
echo 3-2.3.2:1.0 | sudo tee /sys/bus/usb/drivers/mceusb/bind
```

(on this machine the USB interface is `3-2.3.2:1.0`; after a replug the bus
path can change).

For non-root use on a machine without the kernel driver, a udev rule such as

```
SUBSYSTEM=="usb", ATTR{idVendor}=="0471", ATTR{idProduct}=="060d", MODE="0660", GROUP="plugdev"
```

allows the `plugdev` group to open the device (re-login or `udevadm control
--reload-rules` afterwards). With the kernel driver bound, root is still
needed to detach it.

## Protocol notes (from `mceusb.c`)

- Interface 0, vendor-specific; endpoint `0x01` interrupt OUT (16-byte packets)
  and `0x82` interrupt IN (16-byte packets), 1 ms interval.
- Commands are 2–4 bytes starting with `0x9f` (IR port) or `0xff` (system
  port); responses use the same header form (e.g. `9f 16 <tx> <rx>`,
  `9f 0c <hi> <lo>`, `ff 22 <emver>`).
- Init sequence: `ff 22` (emulator version), `00 ff aa` (resume), `ff 18`,
  `9f 05`, then parameter queries `9f 16`, `9f 07`, `9f 13`, `9f 0d`, `9f 15`,
  `ff 11 <port>`; then set RX timeout `9f 0c 07 d0` (100 ms) and TX mask
  `9f 08 <mask>`.
- Received IR arrives as `0x80|count` raw-data packets: each sample byte has
  bit 7 set for a pulse, bits 0–6 = duration in 50 µs units. Durations longer
  than 6350 µs are split over multiple consecutive samples (merged back in the
  parser). A zero-length header `0x80` ends the frame; a 150 ms idle gap is
  used as a fallback frame boundary.
- Transmit: set carrier with `9f 06 <prescaler> <divisor>` (for 38 kHz:
  `01 41`; actual carrier = `10 MHz >> (2*p) / (d+1)`), set ports with
  `9f 08 <mask>`, then send raw packets (`0x80|n` headers, max 30 samples per
  header), quantised to 50 µs and split into ≤128-byte interrupt transfers,
  ending with `0x80`.

## Tests

```sh
uv run python -m unittest discover -s tests -v
```

All 26 offline tests pass: the parser/codec suite covers stream parsing
across arbitrary byte boundaries, merging of split long pulses/spaces, inline
command responses, 30-sample packet framing, the 128-byte transfer limit,
carrier calculation and the kernel-compatible TX-mask default. The fake-USB
suite exercises `MCEUSB` end-to-end (kernel driver detach/reattach, init
queries, frame reception and transmit writes).

## Status

- Offline parser/codec tests: passing (26 tests).
- Live hardware validation: pending a sudo run on this machine
  (`sudo .venv/bin/python ir_poc.py info`, then `record` + `replay`).
  The `mceusb` kernel driver is currently bound to the device and the USB
  device node is root-only, so this step needs your password (or a udev rule
  plus an unbind); everything else is ready.
- This is the protocol core intended to be wrapped next in a HAOS add-on
  exposing Home Assistant's MQTT `infrared` emitter/receiver entities.

License: GPL-2.0-or-later (protocol logic derived from the Linux kernel
`mceusb` driver).
