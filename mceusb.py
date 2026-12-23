# SPDX-License-Identifier: GPL-2.0-or-later
"""Compatibility shim for the userspace eHome driver.

The canonical implementation lives in
``custom_components/mceusb_ir/mceusb.py`` so the HACS integration folder is
self-contained.  The PoC CLI, tests and scripts at the repository root import
it through this shim.

It is loaded by file path (instead of ``from custom_components... import``)
so the CLI and unit tests do not execute the integration's ``__init__.py``,
which depends on Home Assistant being installed.
"""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys

_SOURCE = Path(__file__).resolve().parent / "custom_components" / "mceusb_ir" / "mceusb.py"
_MODULE_NAME = "_mceusb_ir_driver"
if _MODULE_NAME in sys.modules:
    _module = sys.modules[_MODULE_NAME]
else:
    _spec = spec_from_file_location(_MODULE_NAME, _SOURCE)
    assert _spec is not None and _spec.loader is not None
    _module = module_from_spec(_spec)
    sys.modules[_MODULE_NAME] = _module
    _spec.loader.exec_module(_module)

for _name, _value in vars(_module).items():
    if not _name.startswith("_"):
        globals()[_name] = _value
