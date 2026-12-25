# AGENTS.md

Instructions for coding agents working on this repository.

## Project summary

- `custom_components/mceusb_ir/` is a Home Assistant custom integration
  (Marketplace / HACS compatible) for eHome / Windows Media Center USB IR
  receivers, tested with the Philips SRM5100 (`0471:060d`, "SF+ Dongle(e.d)").
- `mceusb.py` inside that folder is a userspace libusb implementation of the
  eHome protocol (reimplemented from the Linux kernel `mceusb` driver). No
  kernel module and no MQTT broker are required.
- The SRM5100 **reports 0 TX ports** and is receive-only: it accepts
  carrier/TX-mask commands but emits no IR. Do not treat "replay does nothing"
  as a driver bug for this dongle. TX support stays for transceivers with real
  emitters.
- The integration exposes a native Home Assistant `infrared` receiver entity
  plus a generic `IR signal` event entity (`event_type: signal`, attributes
  `timings`, `edges`, `duration_ms`, `timings_truncated`).
- `ir_poc.py` is a standalone CLI PoC (`info`, `record`, `replay`, `sniff`).
- Do not reintroduce the old MQTT add-on/app or paho-mqtt dependency.

## Repository layout and invariants

- `custom_components/mceusb_ir/mceusb.py` is the **canonical** driver. The
  root `mceusb.py` is a compatibility shim that loads it by file path without
  importing the package (the package `__init__.py` imports Home Assistant,
  which is not installed in the dev/test venv). If you move the driver, update
  the shim.
- Keep everything the integration needs at runtime inside
  `custom_components/mceusb_ir/`. The Marketplace installs only the first
  folder under `custom_components/`. Do not add a second integration folder.
- `custom_components/mceusb_ir/hub.py` is deliberately pure Python with **no
  Home Assistant imports** so it can be unit-tested offline. Put testable
  device lifecycle / listener / attribute logic there. HA-dependent code lives
  in `__init__.py`, `config_flow.py`, `infrared.py`, `event.py`, `entity.py`.
- Threading model: `MCEUSBHub` runs a daemon reader thread and owns the
  `MCEUSB` instance. Listener callbacks are dispatched through `call_soon`
  (`hass.loop.call_soon_threadsafe` in HA, synchronous in tests). Never block
  the HA event loop with USB reads; `async_unload_entry` stops the hub in an
  executor. Entities register/unregister hub listeners in
  `async_added_to_hass` with `async_on_remove`.
- `MCEUSB` protocol details that matter:
  - interface 0; interrupt OUT `0x01`, interrupt IN `0x82`; 16-byte packets.
  - kernel `mce_command_out()` waits 10 ms after every command; keep
    `COMMAND_DELAY_S = 0.010` and use `_send_command` for commands.
  - RX raw packets are `0x80|count` followed by samples: bit 7 = pulse, low 7
    bits = 50 µs units; long pulses/spaces are split and merged back; `0x80`
    alone ends a frame. `idle_gap_ms` (default 150) is a fallback frame
    boundary when no trailer arrives.
  - The long-range receiver cannot measure carrier frequency, so received
    frames carry no modulation.
  - Signed timing convention: positive = carrier on (pulse), negative = off
    (space), starting and ending with a pulse (same as HA MQTT Infrared).
- Event attribute size: Home Assistant refuses to record event attributes over
  16384 bytes. `event_attributes()` in `hub.py` caps `timings` at
  `EVENT_TIMINGS_LIMIT = 200` and sets `timings_truncated: true`. Keep this if
  adding attributes to the event entity.
- Noise/glitches: the dongle can receive continuous garbage IR in noisy
  electrical/optical environments; `min_timings` (default 8) filters short
  glitches. Don't add protocol-specific filtering that could reject valid
  remotes.

## Dev environment and commands

Dependencies are managed by `uv` (`pyusb` only; standard-library `unittest`;
no paho, no Home Assistant in the dev venv).

```sh
uv sync
uv run python -m unittest discover -s tests -v   # 32+ tests, must pass
uv run python -m compileall -q custom_components mceusb.py ir_poc.py tests
```

- `tests/test_mceusb.py`: parser, packetizer, carrier/mask helpers.
- `tests/test_device_fake.py`: `MCEUSB` lifecycle against a fake libusb device.
- `tests/test_hub.py`: hub lifecycle/listeners/availability/event attributes.
  It loads `hub.py`/`mceusb.py` via a synthetic package so the integration's
  HA-importing `__init__.py` is not executed. Follow that pattern for tests
  that import integration internals.
- CLI checks: `uv run ir_poc.py --help`, `info`, `sniff`, `record`, `replay`.
  On a machine with kernel `mceusb` bound or root-only `/dev/bus/usb`, use
  sudo or a udev rule; the driver detaches/reattaches `mceusb` itself.

## Home Assistant integration conventions

- `manifest.json` keys **must be sorted**: `domain`, `name`, then all remaining
  keys alphabetically, or `hassfest` fails (`Manifest keys are not sorted
  correctly`).
- Required manifest fields: `domain`, `name`, `version`, `documentation`,
  `issue_tracker`, `codeowners` (`["@romaia"]`), plus valid `categories`
  (`buttons_remotes`) and `connectivity` (`infrared`). USB matcher is
  `{"vid": "0471", "pid": "060D"}` (uppercase hex for `pid`).
- `requirements` must be exact pins (`pyusb==1.3.1`). Do not add dependencies
  already provided by Home Assistant.
- Config entry: single instance via fixed `UNIQUE_ID`; USB discovery
  (`async_step_usb`) and manual setup both confirm and store `{device: path}`.
  Options are `min_timings` and `idle_gap_ms`; options update triggers reload.
- `Platform.INFRARED` and `Platform.EVENT` are forwarded in `__init__.py`.
  Entities use `_attr_has_entity_name`, `_attr_device_info` from `entity.py`.
- Do not use `strings.json` in custom integrations; use
  `translations/en.json`.
- Brand icons live in `custom_components/mceusb_ir/brand/` (`icon.png`
  256×256 required, `icon@2x.png` 512×512). Do not use Home Assistant logos.
- License is GPL-2.0-or-later (`LICENSE` at root; keep SPDX headers in source).

## Marketplace / release checklist

- `hacs.json` at repo root must keep a `name`; it also sets minimum
  `homeassistant` (`2026.7.0`) for native infrared entities.
- Validation workflows in `.github/workflows/validate.yml` run:
  - `home-assistant/actions/hassfest@master`
  - `hacs/action@main` with `category: integration`
  Both must pass without `ignore`. Also run hassfest locally when changing
  integration files:
  ```sh
  docker run --rm -v "$PWD":/github/workspace ghcr.io/home-assistant/hassfest
  ```
- Versions: `manifest.json` `version` must match a published **full GitHub
  release** (e.g. tag `v0.1.0` → manifest `0.1.0`). Bump both for changes and
  publish a release after workflows pass. Do not move/delete published
  releases.
- The repo description, topics, Issues, README, LICENSE, and brand assets are
  required for the Marketplace catalog. The catalog itself is the
  `hacs/default` `integration` JSON list (PR with links to passing workflow
  runs and the latest release); link-based installs already work on HA
  2026.11+ via Settings → Marketplace.

## When making changes

- Keep the integration self-contained and update `README.md` when behavior,
  options, or install steps change.
- Run the full unittest suite and hassfest before committing. If touching the
  GitHub workflows or manifest, push and confirm both workflows pass.
- Never commit credentials, local HA tokens, or machine-specific paths.
- Preserve existing user-facing entity names/IDs and option keys unless a
  deliberate breaking change is documented.
