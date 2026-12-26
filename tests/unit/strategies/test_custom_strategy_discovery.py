"""Every public module in the ``custom/`` strategies submodule survives ``discover()``.

``StrategyRegistry.discover()`` turns an ``ImportError`` into a warning, so a submodule pin
whose strategy cannot be imported only shows up as a name missing from the registry. This
fails on that warning instead, on any other exception, and on a strategy that imports but
never registers.

Discovery runs in a fresh interpreter: decorators fire once per process, so a module that
another test already imported would register nothing here, and clearing the shared registry
would break the tests that run after this one.
"""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

PROJECT_ROOT = Path(__file__).resolve().parents[3]
CUSTOM_DIR = PROJECT_ROOT / "src" / "core" / "strategies" / "custom"
PACKAGE = "src.core.strategies.custom"
MARKER = "DISCOVERY:"

#: Runs discovery and prints what happened. Only strategy classes *defined* in a module count
#: for it, so a shared helper module, or one that imports a strategy, need not register any.
#: Deprecations are ignored as in ``pytest.ini``: they come from libraries and core models.
PROBE = f"""
import json, sys, warnings
from nautilus_trader.trading.strategy import Strategy
from src.core.strategy_registry import StrategyRegistry

with warnings.catch_warnings(record=True) as caught:
    warnings.simplefilter("always")
    warnings.simplefilter("ignore", DeprecationWarning)
    warnings.simplefilter("ignore", PendingDeprecationWarning)
    StrategyRegistry.discover()

loaded = [name for name in sys.modules if name.startswith("{PACKAGE}.")]
print("{MARKER}" + json.dumps({{
    "warnings": [f"{{w.category.__name__}}: {{w.message}}" for w in caught],
    "loaded": loaded,
    "defining": [
        name for name in loaded
        if any(
            isinstance(obj, type) and issubclass(obj, Strategy) and obj.__module__ == name
            for obj in vars(sys.modules[name]).values()
        )
    ],
    "registered": [
        definition.strategy_class.__module__
        for definition in StrategyRegistry.get_all().values()
    ],
}}))
"""


def _public_modules(directory: Path) -> set[str]:
    """Dotted names of the modules ``discover()`` imports from ``directory``."""
    return {
        f"{PACKAGE}.{path.stem}" for path in directory.glob("*.py") if not path.name.startswith("_")
    }


def _discover_in_a_fresh_interpreter() -> dict[str, Any]:
    done = subprocess.run(
        [sys.executable, "-c", PROBE],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, f"discover() raised:\n{done.stderr}"
    line = next(line for line in done.stdout.splitlines() if line.startswith(MARKER))
    return json.loads(line.removeprefix(MARKER))


def test_every_public_custom_module_imports_and_registers_cleanly():
    public = _public_modules(CUSTOM_DIR)
    if not public:
        # A private repo that CI does not check out: the directory is empty or missing there.
        pytest.skip("the strategies submodule is not checked out")

    seen = _discover_in_a_fresh_interpreter()

    assert seen["warnings"] == []
    assert public - set(seen["loaded"]) == set(), "public modules that were not imported"
    unregistered = (public & set(seen["defining"])) - set(seen["registered"])
    assert unregistered == set(), "modules that define a strategy but register none"
    assert public & set(seen["registered"]), "no custom strategy was registered"


def test_an_absent_submodule_has_no_public_modules(tmp_path):
    """What the skip above relies on, for each shape an unusable checkout can take."""
    assert _public_modules(tmp_path / "missing") == set()
    assert _public_modules(tmp_path) == set()

    (tmp_path / "__init__.py").touch()
    (tmp_path / "_private.py").touch()
    assert _public_modules(tmp_path) == set()
