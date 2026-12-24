"""``save_trades_from_positions(..., annotations=...)`` stores per-trade metadata.

The annotation is looked up by the position's opening order id (``venue_order_id`` on the
row). Rows without one keep SQL NULL (``None`` on a ``JSONB(none_as_null=True)`` column), and an
annotation that is an empty object stays ``{}``.
"""

from unittest.mock import AsyncMock

import pandas as pd
import pytest
from sqlalchemy.dialects.postgresql import JSONB

from src.db.models.trade import Trade
from src.services.backtest_persistence import (
    BacktestPersistenceService,
    commission_from_report,
)

pytestmark = pytest.mark.unit


def _row(position_id: str, opening: str, **extra) -> dict:
    return {
        "position_id": position_id,
        "instrument_id": "IVV.ARCA",
        "opening_order_id": opening,
        "closing_order_id": f"{opening}-close",
        "entry": "BUY",
        "peak_qty": 10,
        "avg_px_open": 100.0,
        "avg_px_close": 110.0,
        "ts_opened": pd.Timestamp("2020-01-01", tz="UTC"),
        "ts_closed": pd.Timestamp("2020-01-10", tz="UTC"),
        "duration_ns": 777_600_000_000_000,
        "realized_pnl": "100.00 USD",
        "commissions": ["1.50 USD"],
        **extra,
    }


def _frame(*rows: dict) -> pd.DataFrame:
    return pd.DataFrame(list(rows)).set_index("position_id")


async def _save(frame, **kwargs) -> list:
    repository = AsyncMock()
    service = BacktestPersistenceService(repository)
    count = await service.save_trades_from_positions(
        backtest_run_id=1, positions_report_df=frame, **kwargs
    )
    return repository.bulk_create_trades.call_args.args[0] if count else []


class TestAnnotationLookup:
    async def test_the_matching_row_gets_its_annotation(self):
        frame = _frame(_row("P-1", "O-1"), _row("P-2", "O-2"))
        saved = await _save(frame, annotations={"O-1": {"signal_score": "2.5", "regime": "trend"}})
        by_order = {t.venue_order_id: t.trade_metadata for t in saved}
        assert by_order == {"O-1": {"signal_score": "2.5", "regime": "trend"}, "O-2": None}

    async def test_an_empty_object_is_kept(self):
        saved = await _save(_frame(_row("P-1", "O-1")), annotations={"O-1": {}})
        assert saved[0].trade_metadata == {}

    async def test_omitting_annotations_behaves_as_before(self):
        saved = await _save(_frame(_row("P-1", "O-1")))
        assert saved[0].trade_metadata is None

    async def test_an_annotation_for_an_order_that_opened_nothing_is_ignored(self):
        saved = await _save(_frame(_row("P-1", "O-1")), annotations={"O-CANCELLED": {"a": 1}})
        assert [t.trade_metadata for t in saved] == [None]

    async def test_a_numeric_looking_order_id_still_matches_its_string_key(self):
        saved = await _save(_frame(_row("P-1", "1001")), annotations={"1001": {"a": 1}})
        assert saved[0].trade_metadata == {"a": 1}

    async def test_two_positions_never_share_one_annotation_object(self):
        shared = {"tags": ["a"]}
        saved = await _save(
            _frame(_row("P-1", "O-1"), _row("P-2", "O-2")),
            annotations={"O-1": shared, "O-2": shared},
        )
        saved[0].trade_metadata["tags"].append("b")
        assert saved[1].trade_metadata == {"tags": ["a"]}

    async def test_other_row_fields_are_unchanged_by_annotations(self):
        plain = (await _save(_frame(_row("P-1", "O-1"))))[0]
        annotated = (await _save(_frame(_row("P-1", "O-1")), annotations={"O-1": {"a": 1}}))[0]
        for column in ("profit_loss", "profit_pct", "quantity", "entry_price", "exit_price"):
            assert getattr(plain, column) == getattr(annotated, column)


class TestColumn:
    def test_column_is_a_nullable_jsonb_that_stores_sql_null(self):
        column = Trade.__table__.c.trade_metadata
        assert isinstance(column.type, JSONB)
        assert column.type.none_as_null is True
        assert column.nullable is True
        assert column.server_default is None

    def test_trade_create_and_the_rest_models_do_not_grow_the_field(self):
        from src.models.trade import Trade as TradeModel
        from src.models.trade import TradeCreate

        assert "trade_metadata" not in TradeCreate.model_fields
        assert "trade_metadata" not in TradeModel.model_fields


class TestCommissionParsing:
    """The commission-parsing block extracted from ``save_trades_from_positions``."""

    @pytest.mark.parametrize(
        ("commissions", "expected"),
        [
            (["1.50 USD"], ("1.50", "USD")),
            (["0.75"], ("0.75", "USD")),
            (["2.00 EUR", "9.00 USD"], ("2.00", "EUR")),
            ([], ("0.00", "USD")),
            (None, ("0.00", "USD")),
            ("[3.25 USD]", ("3.25", "USD")),
            ("[4.00]", ("4.00", "USD")),
            ("[]", ("0.00", "USD")),
            ("", ("0.00", "USD")),
        ],
    )
    def test_parses_every_shape_the_report_produces(self, commissions, expected):
        amount, currency = commission_from_report(commissions)
        assert (str(amount), currency) == expected
