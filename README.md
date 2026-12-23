# Philips SRM5100 userspace IR driver, PoC CLI and Home Assistant integration

A **userspace driver** for the Philips SRM5100 eHome infrared dongle
(`0471:060d`, reported as `SF+ Dongle(e.d)`) plus:

- **`custom_components/mceusb_ir/`** — a Home Assistant custom integration
  (HACS-compatible), exposing the dongle as a native MQTT-free infrared
  receiver and a generic IR signal event entity
- **`ir_poc.py`** — a CLI for capture/replay/sniff experiments

Everything talks to the USB device directly through libusb/pyusb — **no kernel
driver is required** (the Linux `mceusb` module can be absent, as on Home
Assistant OS). The eHome/MCE protocol is reimplemented from the kernel
`drivers/media/rc/mceusb.c` driver.

## Hardware reality: this dongle is receive-only

Tested against this specific `0471:060d`:

- USB interface 0 is vendor-specific with endpoint `0x01` interrupt OUT and
  `0x82` interrupt IN.
- The firmware reports `9f 16 00 01` → **0 TX ports, 1 RX sensor**, initial TX
  mask `0x00`; it accepts carrier/TX-mask commands but **emits no IR** (a
  phone camera sees nothing from the dongle, while it clearly sees working
  remotes). The visible blinking light is a status LED.
- **Receive works great**: NEC/LG, Roku, Kaseikyo-style Daikin, MCE, etc. are
  captured cleanly.

So this unit is an IR **receiver**. The driver still contains the full eHome
TX implementation for transceivers with real emitters; the CLI `replay`
works at the protocol level but cannot make this receiver emit IR.

## Repository layout

- `custom_components/mceusb_ir/` — canonical HACS custom integration:
  - `manifest.json` — domain `mceusb_ir`, USB matcher `0471:060D`,
    `requirements: ["pyusb==1.3.1"]`
  - `__init__.py` — config-entry setup/unload, hub lifecycle, options reload
  - `config_flow.py` — USB discovery + manual add + options flow
  - `hub.py` — pure-Python background reader thread, retry/availability,
    frame fan-out (no HA imports, unit-testable)
  - `infrared.py` — native `InfraredReceiverEntity`
  - `event.py` — `EventEntity` firing `signal` events with timings attributes
  - `entity.py`, `const.py`, `translations/en.json`
  - `mceusb.py` — canonical userspace driver
- `hacs.json` — HACS metadata (integration category; custom repository ready)
- `mceusb.py` — root compatibility shim that loads the canonical driver by path
- `ir_poc.py` — CLI (`info`, `record`, `replay`, `sniff`)
- `tests/` — 31 tests:
  - `test_mceusb.py` — parser/packetizer/helpers
  - `test_device_fake.py` — `MCEUSB` lifecycle against a fake libusb device
  - `test_hub.py` — hub listener fan-out, availability, retry, unsubscribe
- `button*.json`, `roku-down.json` — real captures used during bring-up
- `pyproject.toml` / `uv.lock` — dev environment managed by
  [uv](https://docs.astral.sh/uv/) (`pyusb` only)

## Home Assistant integration

### What you get

One device **Philips SRM5100** with two entities:

| Entity | Type | Purpose |
|---|---|---|
| `Infrared receiver` (`infrared.*`) | native `InfraredReceiverEntity` | Standard Home Assistant infrared receiver for consumer integrations (LG Infrared, HAIR, ...) |
| `IR signal` (`event.*`) | `EventEntity` | Fires `event_type: signal` for every received frame, with `timings`, `edges`, `duration_ms` attributes — usable directly in automations without any consumer integration. `timings` is capped at 200 entries (`timings_truncated: true` when cut) so Home Assistant's recorder accepts the state attributes. |

Availability follows the USB device: offline before setup/unplug, online once
initialised, with a 5 s retry loop and clean shutdown on integration unload.
Options (Configure on the integration page): `min_timings` (default 8,
filters glitches) and `idle_gap_ms` (default 150, silence that ends a frame).

The native receiver only updates HA state when an infrared consumer
integration subscribes to it (e.g. built-in LG Infrared with an LG TV remote,
or HAIR). The `IR signal` event entity fires for every valid frame regardless,
so remotes for unknown protocols still appear immediately.

### Install via HACS (distribution)

The repository is laid out as a HACS custom repository:

1. Push this repository to GitHub (with a release/tag, e.g. `v0.1.0`) so HACS
   can track versions.
2. In HACS: **⋯ → Custom repositories**, URL = your repo, category
   **Integration**, Add.
3. Download **MCEUSB IR Receiver (SRM5100)**, restart Home Assistant.
4. **Settings → Devices & services**: the dongle is USB-discovered
   (`0471:060D`); click **Configure/Add** on the discovered MCEUSB IR Receiver
   (or **Add integration** → MCEUSB IR Receiver) and confirm.

`hacs.json` sets `homeassistant: "2026.7.0"` (minimum for native infrared
entities).

### Install manually (if HACS is not installed yet)

Copy `custom_components/mceusb_ir` into `/config/custom_components/` on
HAOS/Supervised, restart Core, then add/confirm the integration as above.
`libusb-1.0.so.0` is already present in the Home Assistant OS Core container;
on other installation types the Core process needs `/dev/bus/usb` access and
libusb available.

> The integration runs inside Home Assistant Core and claims the USB dongle
> directly. It needs **no MQTT broker and no add-on/app container**. Do not run
> the old MCEUSB MQTT app or the kernel `mceusb` driver at the same time.

### Received signal format

Frames forwarded internally use signed microseconds, positive = carrier on
(pulse), negative = carrier off (space), starting and ending with a pulse —
the same convention as Home Assistant's MQTT infrared schema. Long pulses
(> 6350 µs) are merged; multi-frame button presses (NEC repeat markers etc.)
are kept together as one frame by the driver. Since the long-range receive
sensor cannot measure carrier frequency, no modulation is reported.

## CLI / dev environment

Dependencies are managed with `uv` (`pyusb` only); `uv sync` creates `.venv`.

```sh
uv sync
uv run ir_poc.py info                  # initialise/query the dongle
uv run ir_poc.py record button.json    # capture one button press
uv run ir_poc.py sniff                 # print every frame as JSON lines
# TX is for other eHome transceivers with real emitters:
uv run ir_poc.py replay button.json
```

Add `-v` for driver logs and `--debug` for raw USB packets. On a dev machine
with the kernel `mceusb` driver bound and the device node root-only, either run
as root or use a udev rule; the tool detaches/reattaches `mceusb` itself. On
HAOS this is irrelevant — Core opens the device directly and there is no
`mceusb` module.

`record` writes:

```json
{
  "timings": [9100, -4450, 600, -550, ...],
  "modulation": 38000
}
```

The carrier value is just a default/recording hint (not measured by the
receiver); protocol carriers: NEC/Samsung 38 kHz, RC5/RC6 36 kHz, Sony 40 kHz,
Kaseikyo/Panasonic 37 kHz.

## Tests

```sh
uv run python -m unittest discover -s tests -v
```

31 tests pass: parser/packetizer (split reads, merged pulses, interleaved
commands, 30-sample packets, 128-byte writes, carrier math, kernel TX-mask
default), fake-USB driver lifecycle (open, init, detach/reattach, RX, TX), and
hub behaviour (frame filtering/fan-out, availability changes, retry after
errors, unsubscribe, safe stop).

## Status

- Hardware receive: verified live with the PoC against LG NEC, Roku and
  Daikin-style remotes.
- Hardware transmit: **not functional on this dongle** (0 TX ports, no IR
  output on phone camera). TX code remains for real eHome transceivers.
- Home Assistant integration: created, unit tests pass, files deployed to
  HAOS `/config/custom_components/mceusb_ir`; Core restarted and the custom
  integration is loaded (pending final in-UI confirmation/live capture test).

License: GPL-2.0-or-later (protocol logic derived from the Linux kernel
`mceusb` driver).
