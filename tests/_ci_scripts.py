"""Loading the Python scripts under ``.github/scripts`` in tests.

The scripts are not a package (CI runs each one as ``python3 <path>``), so a
test loads one by path. The module is registered in ``sys.modules`` under the
script's file name, so ``monkeypatch.setattr(module, ...)`` patches the module
the script's own functions look names up in.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / ".github" / "scripts"


def load_ci_script(name: str) -> ModuleType:
    """Import ``.github/scripts/<name>.py`` once and return the module."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module
