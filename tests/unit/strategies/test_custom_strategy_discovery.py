"""The skip condition of the custom strategy discovery test, without importing Nautilus.

Discovery itself runs in ``tests/integration/strategies/test_custom_strategy_discovery.py``.
"""

import pytest

from tests.fixtures.custom_strategies import PACKAGE, public_modules

pytestmark = pytest.mark.unit


def test_an_absent_submodule_has_no_public_modules(tmp_path):
    """Each shape an unusable checkout can take makes the integration test skip."""
    assert public_modules(tmp_path / "missing") == set()
    assert public_modules(tmp_path) == set()

    (tmp_path / "__init__.py").touch()
    (tmp_path / "_private.py").touch()
    assert public_modules(tmp_path) == set()


def test_a_checked_out_submodule_lists_only_its_public_modules(tmp_path):
    """Otherwise the integration test would skip even when there is something to check."""
    for name in ("__init__.py", "_private.py", "README.md", "example.py"):
        (tmp_path / name).touch()

    assert public_modules(tmp_path) == {f"{PACKAGE}.example"}
