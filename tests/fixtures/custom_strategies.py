"""Where the ``custom/`` strategies submodule lives and which of its modules are public.

Pure filesystem code with no Nautilus import, so the unit tier can test it.
"""

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CUSTOM_DIR = PROJECT_ROOT / "src" / "core" / "strategies" / "custom"
PACKAGE = "src.core.strategies.custom"


def public_modules(directory: Path) -> set[str]:
    """Dotted names of the modules ``StrategyRegistry.discover()`` imports from ``directory``.

    Empty when the submodule is not checked out, which is what its tests skip on.
    """
    return {
        f"{PACKAGE}.{path.stem}" for path in directory.glob("*.py") if not path.name.startswith("_")
    }
