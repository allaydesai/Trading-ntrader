"""A position correction is not mistaken for an old fill (nautilus 1.231).

Story 4.2's harness: a real ``LiveExecutionEngine``, ``Cache`` and ``Portfolio``.
The runs that must absorb a split are ``test_live_corporate_actions_engine.py``;
here is the defect they would meet without the patch, and the patch's own edges.
"""

import ast
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.core import live_node_builder
from src.core.live_exec_order_reuse import SEARCH_ATTRIBUTE, install_no_order_reuse
from tests.component.core.test_live_startup_reconcile_engine import NVDA, STRATEGY, _Harness

pytestmark = pytest.mark.component


@pytest.fixture(params=[True, False], ids=["stock", "patched"])
def split(request):
    """The strategy's ``+10 @ 200``; overnight a 2:1 split leaves ``+20 @ 100``."""
    harness = _Harness({NVDA.id: (20, 100.0)}, stock_order_reuse=request.param)
    harness.seed(NVDA, 10, px="200.00")
    yield SimpleNamespace(harness=harness, stock=request.param)
    harness.close()


class TestTheUpstreamDefect:
    def test_the_engine_reports_success_and_corrects_nothing(self, split):
        """The canary (``stock``): when it absorbs the split unaided, the module can go."""
        assert split.harness.native() is True

        added = {} if split.stock else {"EXTERNAL": Decimal(10)}
        assert split.harness.open_positions() == {str(STRATEGY): Decimal(10), **added}


class TestInstall:
    def test_the_engine_calls_it_by_keyword(self, split):
        """The replacement takes keywords only, as every caller in the engine passes."""
        source = Path(__import__("nautilus_trader.live.execution_engine", fromlist=["x"]).__file__)
        calls = [
            node
            for node in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == SEARCH_ATTRIBUTE
        ]

        assert calls
        assert all(not call.args for call in calls)

    def test_an_engine_without_the_method_is_loud_at_build_time(self):
        with pytest.raises(AttributeError, match=SEARCH_ATTRIBUTE):
            install_no_order_reuse(SimpleNamespace())

    @pytest.mark.parametrize(
        "call",
        [
            "install_no_order_reuse(node.kernel.exec_engine)",
            "install_fill_order_id(node.kernel.exec_engine, node.cache)",
        ],
    )
    def test_the_builder_installs_both_engine_patches(self, call):
        assert call in Path(live_node_builder.__file__).read_text(encoding="utf-8")
