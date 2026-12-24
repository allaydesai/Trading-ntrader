"""Per-trade metadata: normalisation, the validating recorder and the collection step.

The spec is ``openspec/changes/add-trade-metadata``. Examples use generic domain names
(``signal_score``, ``regime``, ``sma_crossover``).
"""

from __future__ import annotations

import ast
import json
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone, tzinfo
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

from src.core import trade_annotations
from src.core.trade_annotations import (
    AnnotationError,
    TradeAnnotations,
    collect_annotations,
    normalize_metadata,
)

pytestmark = pytest.mark.unit


class TestNormalizeDecimals:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (Decimal("1.10"), "1.1"),
            (Decimal("1E+2"), "100"),
            (Decimal("100"), "100"),
            (Decimal("0.0100"), "0.01"),
            (Decimal("-2.50"), "-2.5"),
            (Decimal("0"), "0"),
            (Decimal("-0.000"), "0"),
            (Decimal("123456789.123456789"), "123456789.123456789"),
            (Decimal("1E-7"), "0.0000001"),
        ],
    )
    def test_canonical_plain_string(self, value, expected):
        assert normalize_metadata({"signal_score": value}) == {"signal_score": expected}

    def test_thirty_digits_survive_a_reduced_context(self):
        value = Decimal("1.23456789012345678901234567891")  # 30 significant digits
        with localcontext() as ctx:
            ctx.prec = 10
            stored = normalize_metadata({"signal_score": value})["signal_score"]
        assert stored == "1.23456789012345678901234567891"

    def test_never_converted_through_a_float(self):
        value = Decimal("0.1000000000000000055511151231257827")
        assert normalize_metadata({"x": value})["x"] == "0.1000000000000000055511151231257827"

    def test_plain_form_over_64_characters_is_refused(self):
        with pytest.raises(AnnotationError, match=r"signal_score.*64"):
            normalize_metadata({"signal_score": Decimal("1E+80")})
        with pytest.raises(AnnotationError, match=r"signal_score.*64"):
            normalize_metadata({"signal_score": Decimal("1E-80")})

    def test_huge_exponent_is_refused_without_expanding(self):
        with pytest.raises(AnnotationError, match="signal_score"):
            normalize_metadata({"signal_score": Decimal("1E+999999999")})

    @pytest.mark.parametrize("bad", ["NaN", "sNaN", "Infinity", "-Infinity"])
    def test_non_finite_decimal_is_refused(self, bad):
        with pytest.raises(AnnotationError, match="flags.momentum"):
            normalize_metadata({"flags": {"momentum": Decimal(bad)}})


class TestNormalizeScalars:
    def test_plain_values_pass_through(self):
        value = {"a": 1, "b": 1.5, "c": True, "d": "text", "e": None, "f": -(2**63), "g": 2**63 - 1}
        assert normalize_metadata(value) == value

    def test_bool_is_kept_as_a_boolean(self):
        assert normalize_metadata({"flag": True})["flag"] is True

    @pytest.mark.parametrize("value", [2**63, -(2**63) - 1])
    def test_out_of_range_int_is_refused(self, value):
        with pytest.raises(AnnotationError, match="count"):
            normalize_metadata({"count": value})

    @pytest.mark.parametrize("value", [1e15, -1e15, 1.2345678901234567e20])
    def test_float_of_magnitude_1e15_or_more_is_refused(self, value):
        with pytest.raises(AnnotationError, match="level"):
            normalize_metadata({"level": value})

    def test_float_just_below_the_limit_is_kept(self):
        assert normalize_metadata({"level": 999999999999999.0}) == {"level": 999999999999999.0}

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_float_is_refused_with_its_path(self, value):
        with pytest.raises(AnnotationError, match=r"flags\.momentum"):
            normalize_metadata({"flags": {"momentum": value}})

    def test_small_float_round_trips_through_json(self):
        out = normalize_metadata({"a": 1e-05, "b": 123456.789})
        assert json.loads(json.dumps(out)) == {"a": 1e-05, "b": 123456.789}

    def test_unsupported_type_names_the_type_and_path(self):
        with pytest.raises(AnnotationError, match=r"tags\[1\].*set"):
            normalize_metadata({"tags": ["a", {1, 2}]})

    def test_bytes_and_sets_and_objects_are_refused(self):
        for bad in (b"raw", {1}, object(), 1 + 2j):
            with pytest.raises(AnnotationError, match="unsupported"):
                normalize_metadata({"x": bad})

    def test_tuples_become_lists_and_nested_values_are_normalised(self):
        out = normalize_metadata({"a": (1, Decimal("2.0")), "b": {"c": [Decimal("0.50")]}})
        assert out == {"a": [1, "2"], "b": {"c": ["0.5"]}}

    def test_empty_object_is_kept(self):
        assert normalize_metadata({}) == {}

    def test_top_level_must_be_a_mapping(self):
        with pytest.raises(AnnotationError, match="mapping"):
            normalize_metadata([1, 2])  # type: ignore[arg-type]

    def test_non_string_key_is_refused(self):
        with pytest.raises(AnnotationError, match=r"key.*int"):
            normalize_metadata({"a": {1: "x"}})


class TestNormalizeDatetimes:
    def test_aware_datetime_keeps_its_own_offset(self):
        tz = timezone(timedelta(hours=-5))
        out = normalize_metadata({"at": datetime(2024, 3, 1, 9, 30, tzinfo=tz)})
        assert out == {"at": "2024-03-01T09:30:00-05:00"}

    def test_utc_datetime_is_iso_8601(self):
        out = normalize_metadata({"at": datetime(2024, 3, 1, 14, 30, tzinfo=timezone.utc)})
        assert out == {"at": "2024-03-01T14:30:00+00:00"}

    def test_naive_datetime_is_not_given_a_zone(self):
        out = normalize_metadata({"at": datetime(2024, 3, 1, 14, 30)})
        assert out == {"at": "2024-03-01T14:30:00"}

    def test_pandas_timestamp_is_a_datetime(self):
        pd = pytest.importorskip("pandas")
        out = normalize_metadata({"at": pd.Timestamp("2024-03-01 14:30", tz="UTC")})
        assert out == {"at": "2024-03-01T14:30:00+00:00"}

    def test_nat_is_refused_not_written_as_text(self):
        pd = pytest.importorskip("pandas")
        with pytest.raises(AnnotationError, match="at"):
            normalize_metadata({"at": pd.NaT})

    def test_a_tzinfo_that_raises_is_refused_not_crashed_on(self):
        class BrokenZone(tzinfo):
            def utcoffset(self, dt):
                raise RuntimeError("no offset")

        broken = BrokenZone()
        with pytest.raises(AnnotationError, match="at"):
            normalize_metadata({"at": datetime(2024, 1, 1, tzinfo=broken)})


class TestNormalizeText:
    def test_nul_in_a_string_is_refused_with_its_path(self):
        with pytest.raises(AnnotationError, match="note"):
            normalize_metadata({"note": "a\x00b"})

    def test_nul_in_a_key_gives_an_ascii_escaped_path(self):
        with pytest.raises(AnnotationError) as caught:
            normalize_metadata({"bad\x00key": 1})
        message = str(caught.value)
        assert message.isascii()
        assert "\\x00" in message
        assert "\x00" not in message

    def test_lone_surrogate_in_a_value_is_refused_with_an_ascii_message(self):
        with pytest.raises(AnnotationError, match="note") as caught:
            normalize_metadata({"note": "a\ud800"})
        assert str(caught.value).isascii()

    def test_lone_surrogate_in_a_key_gives_an_escaped_path(self):
        with pytest.raises(AnnotationError) as caught:
            normalize_metadata({"a\ud800": 1})
        assert str(caught.value).isascii()
        assert "\\ud800" in str(caught.value)

    def test_non_ascii_text_is_kept(self):
        assert normalize_metadata({"setup": "breakout é"}) == {"setup": "breakout é"}

    def test_a_very_long_path_segment_keeps_the_message_short(self):
        with pytest.raises(AnnotationError) as caught:
            normalize_metadata({"k" * 5000: float("nan")})
        assert len(str(caught.value)) < 600


class TestNormalizeLimits:
    def test_cycle_in_a_list_is_refused_without_recursion_error(self):
        loop: list = []
        loop.append(loop)
        with pytest.raises(AnnotationError, match=r"loop.*cycle"):
            normalize_metadata({"loop": loop})

    def test_cycle_in_a_mapping_is_refused(self):
        loop: dict = {}
        loop["me"] = loop
        with pytest.raises(AnnotationError, match="cycle"):
            normalize_metadata(loop)

    def test_same_container_twice_is_not_a_cycle(self):
        shared = [1, 2]
        assert normalize_metadata({"a": shared, "b": shared}) == {"a": [1, 2], "b": [1, 2]}

    def test_nesting_of_32_levels_is_allowed_and_33_is_refused(self):
        def nest(levels: int) -> dict:
            value: dict = {"leaf": 1}
            for _ in range(levels - 1):
                value = {"k": value}
            return value

        assert normalize_metadata(nest(32))
        with pytest.raises(AnnotationError, match="32"):
            normalize_metadata(nest(33))

    def test_deeply_nested_input_never_raises_recursion_error(self):
        value: list = []
        for _ in range(5000):
            value = [value]
        with pytest.raises(AnnotationError):
            normalize_metadata({"deep": value})

    def test_doubling_graph_is_refused_before_it_is_expanded(self):
        previous: list = ["x"]
        for _ in range(30):  # 2**30 leaves if expanded; within the depth limit
            previous = [previous, previous]
        with pytest.raises(AnnotationError, match="16 KiB"):
            normalize_metadata({"graph": previous})

    def test_oversized_annotation_is_refused(self):
        with pytest.raises(AnnotationError, match="16 KiB"):
            normalize_metadata({f"k{i}": "x" * 100 for i in range(200)})

    def test_one_huge_string_is_refused_without_encoding_it(self):
        with pytest.raises(AnnotationError, match="16 KiB"):
            normalize_metadata({"note": "x" * (10 * 1024 * 1024)})

    def test_annotation_just_under_the_cap_is_kept(self):
        value = {"note": "x" * (16 * 1024 - 20)}
        assert normalize_metadata(value) == value

    def test_size_counts_utf8_bytes_not_characters(self):
        with pytest.raises(AnnotationError, match="16 KiB"):
            normalize_metadata({"note": "é" * 9000})  # 18000 bytes, 9000 characters

    def test_input_is_not_mutated(self):
        original = {"a": [Decimal("1.0")], "b": {"c": 1}}
        normalize_metadata(original)
        assert original == {"a": [Decimal("1.0")], "b": {"c": 1}}


class TestRecorder:
    def test_record_and_snapshot(self):
        recorder = TradeAnnotations()
        recorder.record("O-1", {"signal_score": Decimal("2.50"), "regime": "trend"})
        recorder.record("O-2", {})
        assert recorder.snapshot() == {
            "O-1": {"signal_score": "2.5", "regime": "trend"},
            "O-2": {},
        }

    def test_snapshot_is_a_copy(self):
        recorder = TradeAnnotations()
        recorder.record("O-1", {"tags": ["a"]})
        recorder.snapshot()["O-1"]["tags"].append("b")
        assert recorder.snapshot() == {"O-1": {"tags": ["a"]}}

    def test_record_validates_immediately_and_stores_nothing_on_failure(self):
        recorder = TradeAnnotations()
        with pytest.raises(AnnotationError, match=r"flags\.momentum"):
            recorder.record("O-1", {"flags": {"momentum": float("nan")}})
        assert recorder.snapshot() == {}

    def test_record_refuses_a_repeated_opening_order_id(self):
        recorder = TradeAnnotations()
        recorder.record("O-1", {"a": 1})
        with pytest.raises(AnnotationError, match="O-1"):
            recorder.record("O-1", {"a": 2})
        assert recorder.snapshot() == {"O-1": {"a": 1}}

    @pytest.mark.parametrize("bad", ["", "a\x00b", "a\ud800", 5, None, b"O-1"])
    def test_record_refuses_a_bad_order_id(self, bad):
        with pytest.raises(AnnotationError, match="order id"):
            TradeAnnotations().record(bad, {})

    def test_record_refuses_a_native_order_id_object_naming_its_type(self):
        class ClientOrderId:
            def __str__(self) -> str:
                return "O-1"

        with pytest.raises(AnnotationError, match="ClientOrderId"):
            TradeAnnotations().record(ClientOrderId(), {})  # type: ignore[arg-type]


class _Strategy:
    """A stand-in for a Nautilus strategy: only the port matters here."""

    def __init__(self, annotations):
        self._annotations = annotations

    def trade_annotations(self):
        return self._annotations


class TestCollect:
    def test_strategy_without_the_port_contributes_nothing(self):
        assert collect_annotations([object(), _Strategy({})]) == {}

    def test_empty_strategy_list(self):
        assert collect_annotations([]) == {}

    def test_values_are_normalised_again(self):
        got = collect_annotations([_Strategy({"O-1": {"signal_score": Decimal("1.10")}})])
        assert got == {"O-1": {"signal_score": "1.1"}}

    def test_malformed_snapshot_that_bypassed_record_is_refused(self):
        strategy = _Strategy({"O-1": {"flags": {"momentum": float("nan")}}})
        with pytest.raises(AnnotationError, match=r"O-1.*flags\.momentum"):
            collect_annotations([strategy])

    def test_one_id_from_two_strategies_is_refused_naming_the_id(self):
        with pytest.raises(AnnotationError, match="O-1"):
            collect_annotations([_Strategy({"O-1": {}}), _Strategy({"O-1": {"a": 1}})])

    @pytest.mark.parametrize("bad", ["", "a\x00b", "a\ud800", 5, None])
    def test_bad_order_id_key_is_refused(self, bad):
        with pytest.raises(AnnotationError, match="order id"):
            collect_annotations([_Strategy({bad: {}})])

    def test_native_order_id_object_is_refused_naming_its_type(self):
        class ClientOrderId:
            pass

        with pytest.raises(AnnotationError, match="ClientOrderId"):
            collect_annotations([_Strategy({ClientOrderId(): {}})])

    def test_non_mapping_snapshot_is_refused(self):
        with pytest.raises(AnnotationError, match="mapping"):
            collect_annotations([_Strategy([("O-1", {})])])

    def test_a_snapshot_that_raises_becomes_an_annotation_error(self):
        class Raises:
            def trade_annotations(self):
                raise RuntimeError("boom")

        with pytest.raises(AnnotationError, match="Raises.*RuntimeError"):
            collect_annotations([Raises()])

    def test_a_non_callable_port_attribute_is_refused(self):
        class Shadowed:
            trade_annotations = {"O-1": {}}  # an attribute where the method belongs

        with pytest.raises(AnnotationError, match="Shadowed.*method"):
            collect_annotations([Shadowed()])

    def test_none_snapshot_means_no_annotations(self):
        assert collect_annotations([_Strategy(None)]) == {}

    def test_recorder_snapshot_round_trips(self):
        recorder = TradeAnnotations()
        recorder.record("O-1", {"regime": "range"})
        assert collect_annotations([_Strategy(recorder.snapshot())]) == {"O-1": {"regime": "range"}}


def test_module_imports_no_nautilus_module():
    tree = ast.parse(Path(trade_annotations.__file__).read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert not [name for name in imported if name.split(".")[0] == "nautilus_trader"]


class TestStorageSafeErrors:
    """Messages end up in ``backtest_runs.error_message`` (PostgreSQL text: no NUL, UTF-8)."""

    def test_an_annotation_error_raised_by_a_strategy_is_made_storage_safe(self):
        class Raises:
            def trade_annotations(self):
                raise AnnotationError("bad\x00key \ud800 caf\u00e9")

        with pytest.raises(AnnotationError) as caught:
            collect_annotations([Raises()])
        message = str(caught.value)
        assert message.isascii() and "\x00" not in message
        assert "bad\\x00key" in message

    def test_already_escaped_key_paths_are_not_escaped_twice(self):
        with pytest.raises(AnnotationError) as caught:
            normalize_metadata({"bad\x00key": 1})
        assert "bad\\x00key" in str(caught.value)
        assert "\\\\x00" not in str(caught.value)
        assert str(AnnotationError(str(caught.value))) == str(caught.value)

    def test_a_very_long_message_is_shortened(self):
        assert len(str(AnnotationError("x" * 50_000))) <= 1_100


class TestPortPresence:
    def test_a_none_attribute_is_a_shadowed_method_not_a_missing_port(self):
        class Shadowed:
            trade_annotations = None

        with pytest.raises(AnnotationError, match="Shadowed.*method"):
            collect_annotations([Shadowed()])

    def test_a_missing_attribute_is_a_strategy_without_the_port(self):
        assert collect_annotations([object()]) == {}


class TestBrokenPorts:
    """A malformed strategy must fail the run with a storage-safe error, never pass silently."""

    def test_a_property_that_raises_attribute_error_is_not_a_missing_port(self):
        class Uninitialised:
            @property
            def trade_annotations(self):
                return self._recorder.snapshot  # _recorder was never set: AttributeError

        with pytest.raises(AnnotationError, match="Uninitialised.*AttributeError"):
            collect_annotations([Uninitialised()])

    def test_a_snapshot_whose_iteration_raises_is_refused_and_storage_safe(self):
        class Lazy(Mapping):
            def __getitem__(self, key):
                raise KeyError(key)

            def __iter__(self):
                raise RuntimeError("bad\x00text")

            def __len__(self):
                return 1

        with pytest.raises(AnnotationError) as caught:
            collect_annotations([_Strategy(Lazy())])
        assert "RuntimeError" in str(caught.value)
        assert str(caught.value).isascii() and "\x00" not in str(caught.value)

    def test_an_annotation_that_cannot_be_read_is_refused_with_its_order_id(self):
        class Lazy(Mapping):
            def __getitem__(self, key):
                raise KeyError(key)

            def __iter__(self):
                raise RuntimeError("boom\x00")

            def __len__(self):
                return 1

        with pytest.raises(AnnotationError, match=r"O-1.*RuntimeError") as caught:
            collect_annotations([_Strategy({"O-1": Lazy()})])
        assert "\x00" not in str(caught.value)

    def test_a_recorder_attribute_shadowing_the_method_is_refused(self):
        class Shadow:
            def __init__(self):
                self.trade_annotations = TradeAnnotations()

        with pytest.raises(AnnotationError, match="Shadow.*method"):
            collect_annotations([Shadow()])


class TestBoundedEscaping:
    def test_a_huge_key_is_not_escaped_in_full_to_build_the_message(self):
        key = "\U0001f600" * 1_000_000
        with pytest.raises(AnnotationError) as caught:
            normalize_metadata({key: 1})
        assert len(str(caught.value)) < 600
