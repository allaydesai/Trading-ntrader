"""Trade metadata on the research server's reads, and the reads it must leave alone.

``get_trades`` and the run ``<slug>.trades.csv`` use ``BACKTEST_TRADE_COLUMNS``; the paper
reads and both REST trade endpoints keep exactly the keys they had before metadata existed.
"""

import csv
import json
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from src.api.models.chart_trades import TradeMarker, TradesResponse
from src.mcp_server import export
from src.mcp_server.errors import ToolFailure
from src.mcp_server.export import (
    BACKTEST_TRADE_COLUMNS,
    MAX_EXPORT_METADATA_BYTES,
    TRADE_COLUMNS,
    check_metadata_budget,
    export_target,
    metadata_cell,
    write_export,
)
from src.mcp_server.paper import reads as paper_reads
from src.mcp_server.settings import McpSettings
from src.models.trade import Trade as TradeModel
from src.models.trade import TradeListResponse

pytestmark = pytest.mark.unit

# The keys as they are on origin/main, before trade metadata: a change here is a contract change.
PAPER_TRADE_COLUMNS = (
    "instrument_id",
    "order_side",
    "quantity",
    "entry_price",
    "exit_price",
    "commission_amount",
    "fees_amount",
    "profit_loss",
    "profit_pct",
    "holding_period_seconds",
    "entry_timestamp",
    "exit_timestamp",
)


@pytest.fixture
def vault(tmp_path):
    (tmp_path / "Lab" / "results").mkdir(parents=True)
    return tmp_path


def _target(vault, slug="demo"):
    settings = McpSettings(_env_file=None, vault_path=vault)
    return export_target(settings, "Lab/results", slug, overwrite=False)


class TestColumns:
    def test_backtest_columns_add_only_the_metadata_field(self):
        assert BACKTEST_TRADE_COLUMNS == (*PAPER_TRADE_COLUMNS, "trade_metadata")

    def test_the_shared_trade_columns_are_unchanged(self):
        assert TRADE_COLUMNS == PAPER_TRADE_COLUMNS
        assert paper_reads.TRADE_COLUMNS is TRADE_COLUMNS

    def test_paper_session_trades_have_no_metadata_key(self):
        row = {c: None for c in (*TRADE_COLUMNS, "trade_metadata")}
        rows = paper_reads.trade_rows(_FakeSession([SimpleNamespace(**row)]), 1)
        assert tuple(rows[0]) == PAPER_TRADE_COLUMNS

    def test_rest_trade_models_are_unchanged(self):
        assert sorted(TradeModel.model_fields) == [
            "backtest_run_id",
            "client_order_id",
            "commission_amount",
            "commission_currency",
            "created_at",
            "entry_price",
            "entry_timestamp",
            "exit_price",
            "exit_timestamp",
            "fees_amount",
            "holding_period_seconds",
            "id",
            "instrument_id",
            "order_side",
            "profit_loss",
            "profit_pct",
            "quantity",
            "session_id",
            "trade_id",
            "venue_order_id",
        ]
        assert sorted(TradeListResponse.model_fields) == ["pagination", "sorting", "trades"]
        assert sorted(TradesResponse.model_fields) == ["run_id", "trade_count", "trades"]
        assert sorted(TradeMarker.model_fields) == ["pnl", "price", "quantity", "side", "time"]


class _FakeSession:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self, _stmt):
        return iter(self._rows)


class TestMetadataCell:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (None, "null"),
            ({}, "{}"),
            ({"b": 1, "a": {"z": 1, "y": [1, 2]}}, '{"a":{"y":[1,2],"z":1},"b":1}'),
            ({"note": "é"}, '{"note":"é"}'),
        ],
    )
    def test_compact_key_sorted_json_and_null(self, value, expected):
        assert metadata_cell(value) == expected
        assert json.loads(metadata_cell(value)) == value

    def test_non_ascii_text_is_not_expanded_to_escapes(self):
        # Escaping would cost 6-12 bytes a character against 2-4 in UTF-8, past the byte budget.
        assert len(metadata_cell({"note": "é" * 100}).encode("utf-8")) < 220

    def test_already_encoded_text_is_kept(self):
        assert metadata_cell('{"a":1}') == '{"a":1}'


class TestCsv:
    def test_mixed_run_cells_all_parse_as_json(self, vault):
        target = _target(vault)
        trades = [
            {"run_id": "r1", "profit_loss": 5.0, "trade_metadata": {"signal_score": "2.5"}},
            {"run_id": "r1", "profit_loss": 1.0, "trade_metadata": None},
            {"run_id": "r1", "profit_loss": 2.0, "trade_metadata": {}},
        ]
        write_export(target, slug="demo", runs=[], trades=trades, missing=[], git={})

        rows = list(csv.DictReader(target.csv_path.open()))
        assert [r["trade_metadata"] for r in rows] == ['{"signal_score":"2.5"}', "null", "{}"]
        assert [json.loads(r["trade_metadata"]) for r in rows] == [
            {"signal_score": "2.5"},
            None,
            {},
        ]

    def test_metadata_is_never_written_as_a_python_repr(self, vault):
        target = _target(vault)
        trades = [{"run_id": "r1", "trade_metadata": {"flag": True, "none": None}}]
        write_export(target, slug="demo", runs=[], trades=trades, missing=[], git={})
        cell = list(csv.DictReader(target.csv_path.open()))[0]["trade_metadata"]
        assert "True" not in cell and "'" not in cell
        assert json.loads(cell) == {"flag": True, "none": None}

    def test_other_cells_are_written_as_before(self, vault):
        target = _target(vault)
        trades = [
            {
                "run_id": "r1",
                "profit_loss": Decimal("5.5"),
                "exit_timestamp": datetime(2020, 1, 2, tzinfo=timezone.utc),
                "trade_metadata": None,
            }
        ]
        write_export(target, slug="demo", runs=[], trades=trades, missing=[], git={})
        row = list(csv.DictReader(target.csv_path.open()))[0]
        assert row["profit_loss"] == "5.5"
        assert row["exit_timestamp"] == "2020-01-02T00:00:00+00:00"

    def test_rows_without_the_field_get_no_column(self, vault):
        target = _target(vault)
        write_export(target, slug="demo", runs=[], trades=[{"run_id": "r1"}], missing=[], git={})
        assert "trade_metadata" not in target.csv_path.read_text().splitlines()[0]


class TestBudget:
    def test_under_the_cap_returns_the_running_total(self):
        assert check_metadata_budget(1_000, 2_000) == 3_000

    def test_the_cap_itself_is_allowed(self):
        assert check_metadata_budget(MAX_EXPORT_METADATA_BYTES - 1, 1) == MAX_EXPORT_METADATA_BYTES

    def test_over_the_cap_is_refused_with_a_fix(self):
        with pytest.raises(ToolFailure) as caught:
            check_metadata_budget(MAX_EXPORT_METADATA_BYTES, 1)
        assert caught.value.code == "export_too_large"
        assert "fewer runs" in caught.value.fix

    def test_the_cap_is_modest_for_a_four_gigabyte_host(self):
        assert MAX_EXPORT_METADATA_BYTES <= 64 * 1024 * 1024
        assert export.MAX_EXPORT_METADATA_BYTES == MAX_EXPORT_METADATA_BYTES


class TestPaperSessionExport:
    """A linked run over the metadata budget must refuse before any session file is written."""

    def test_nothing_is_written_when_the_linked_run_is_too_big(self, vault, monkeypatch):
        from contextlib import contextmanager

        from src.mcp_server.paper import record

        @contextmanager
        def session():
            yield object()

        monkeypatch.setattr(record.reads, "read_only_session", session)
        monkeypatch.setattr(record.reads, "resolve_session", lambda db, key: SimpleNamespace(id=1))
        monkeypatch.setattr(
            record,
            "session_report",
            lambda *a, **k: {"link": {"compare_to": "r-1"}, "session": {"name": "s"}},
        )
        monkeypatch.setattr(record, "g4_thresholds", lambda settings: None)
        monkeypatch.setattr(record.reads, "trade_rows", lambda db, pk: [{"instrument_id": "X"}])

        def too_big(run_ids):
            raise ToolFailure("export_too_large", "too big", fix="fewer runs")

        monkeypatch.setattr(record, "check_runs_metadata", too_big)
        settings = McpSettings(_env_file=None, vault_path=vault)

        with pytest.raises(ToolFailure) as caught:
            record.export_session(
                settings, "s", slug="paper", folder="Lab/results", overwrite=False
            )

        assert caught.value.code == "export_too_large"
        assert list((vault / "Lab" / "results").iterdir()) == []
