"""The stock/ETF parser streams: same bars as the whole-file parser, bounded memory.

``FirstRateCsvParser.iter_chunks`` reads a file in fixed-size chunks. Its bars must be exactly
what the old whole-file ``parse_file`` produced (frozen in ``_legacy_equity_parser``): one
price precision per file (the widest decimal count, not float rounding), duplicates resolved
to the LAST occurrence wherever they fall, close stamps, validation totals.
"""

import random
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from nautilus_trader.model.data import Bar, BarType

from src.services.firstrate.parsers.firstrate_csv_parser import FirstRateCsvParser
from tests.component.services.firstrate._legacy_equity_parser import legacy_parse

pytestmark = pytest.mark.component

MINUTE = BarType.from_str("SPY.ARCA-1-MINUTE-LAST-EXTERNAL")
DAILY = BarType.from_str("SPY.ARCA-1-DAY-LAST-EXTERNAL")
CHUNK_SIZES = (1, 3, 7, 50, 391, 1_000, 250_000)


def signature(bar: Bar) -> tuple:
    """Everything that reaches the catalog, with precisions."""
    prices = (bar.open, bar.high, bar.low, bar.close)
    return (
        str(bar.bar_type),
        bar.ts_event,
        bar.ts_init,
        tuple((str(p), p.precision) for p in prices),
        str(bar.volume),
        bar.volume.precision,
    )


def write(path: Path, lines: Iterable[str], newline: str = "\n") -> Path:
    path.write_bytes((newline.join(lines) + newline).encode())
    return path


def stream(path: Path, bar_type: BarType, chunk_rows: int) -> list[Bar]:
    parser = FirstRateCsvParser(chunk_rows=chunk_rows)
    return [bar for chunk in parser.iter_chunks(path, bar_type) for bar in chunk.bars]


def session(day: datetime, rng: random.Random, decimals: int = 2) -> list[str]:
    """One regular session of 1-minute rows (09:30-16:00) around a random price."""
    price = rng.uniform(20, 480)
    rows = []
    for minute in range(391):
        stamp = day.replace(hour=9, minute=30) + timedelta(minutes=minute)
        o = price
        c = price + rng.uniform(-0.4, 0.4)
        h = max(o, c) + rng.uniform(0, 0.3)
        lo = min(o, c) - rng.uniform(0, 0.3)
        price = c
        vol = rng.choice([str(rng.randint(100, 90_000)), f"{rng.randint(1, 900)}.0"])
        prices = ",".join(f"{v:.{decimals}f}" for v in (o, h, lo, c))
        rows.append(f"{stamp:%Y-%m-%d %H:%M:%S},{prices},{vol}")
    return rows


def edge_case_lines(seed: int = 11) -> list[str]:
    """A messy file: DST days, mixed decimals, junk rows, and duplicates in every position."""
    rng = random.Random(seed)
    days = [
        datetime(2024, 3, 8),
        datetime(2024, 3, 11),
        datetime(2024, 11, 1),
        datetime(2024, 11, 4),
    ]
    lines: list[str] = []
    for day in days:
        lines.extend(session(day, rng, decimals=rng.choice([1, 2, 2, 2])))
    lines += [
        "",  # blank
        "   ",  # whitespace only
        "2024-03-08 09:30:00,1,2,3",  # 4 columns
        "2024-03-08 09:31:00,1,2,3,4,5,6",  # 7 columns
        "not-a-date,10,11,9,10,5",  # unparseable stamp
        "2024-13-45 09:30:00,10,11,9,10,5",  # impossible date
        "2024-03-08 09:32:00,x,11,9,10,5",  # unparseable price
        "2024-03-08 09:33:00,10,9,11,10,5",  # high < low
        "2024-03-08 09:34:00,10,11,9,10,-5",  # negative volume
        "2024-03-08 09:35:00,-10,11,9,10,5",  # negative price
        "2024-03-08 09:36:00,10.5,11.25,9.125,10.0625,1.5e3",  # four decimals, e-notation volume
        "2024-03-08 09:37:00,10.1234567891,11,9,10,7",  # past the nine-decimal cap
        "2024-03-08 09:38:00,1e1,1.1e1,9,10,7",  # scientific prices
        # DST edges: a non-existent and an ambiguous wall-clock time
        "2024-03-10 02:30:00,10,11,9,10,5",
        "2024-11-03 01:30:00,10,11,9,10,5",
        "2024-11-03 01:31:00,10,11,9,10,5",
        # the same stamp twice: the later copy wins ...
        "2024-03-08 10:00:00,300,301,299,300.5,1",
        "2024-03-08 10:00:00,310,311,309,310.5,2",
        # ... unless the later copy is not a valid bar (the earlier one survives)
        "2024-03-08 10:01:00,300,301,299,300.5,1",
        "2024-03-08 10:01:00,310,309,311,310.5,2",
        # a row from long before everything else, appended at the end
        "2024-03-08 09:29:00,5,6,4,5,5",
    ]
    # FirstRate repeats the final day at the end of a file, corrected
    final_day = [r for r in lines if r.startswith("2024-11-04")][:120]
    lines += final_day
    lines += [f"{r.split(',')[0]},1,2,0.5,1.5,9" for r in final_day[:30]]  # corrections win
    return lines


def assert_same_as_legacy(path: Path, bar_type: BarType, chunk_rows: int) -> None:
    expected, expected_validation = legacy_parse(path, bar_type)
    parser = FirstRateCsvParser(chunk_rows=chunk_rows)
    chunks = list(parser.iter_chunks(path, bar_type))
    got = [bar for chunk in chunks for bar in chunk.bars]
    assert [signature(b) for b in got] == [signature(b) for b in expected]
    assert [b.ts_init for b in got] == sorted({b.ts_init for b in got})  # ascending, unique
    # parts must not overlap: each chunk starts after the previous one ended
    spans = [(c.bars[0].ts_init, c.bars[-1].ts_init) for c in chunks if c.bars]
    assert all(a[1] < b[0] for a, b in zip(spans, spans[1:]))
    validation = parser.last_validation
    assert validation is not None and expected_validation is not None
    assert (validation.row_count, validation.invalid_rows, validation.valid) == (
        expected_validation.row_count,
        expected_validation.invalid_rows,
        expected_validation.valid,
    )
    assert validation.errors == expected_validation.errors[: len(validation.errors)]


class TestParityWithTheWholeFileParser:
    @pytest.mark.parametrize("chunk_rows", CHUNK_SIZES)
    def test_edge_case_minute_file(self, tmp_path, chunk_rows):
        path = write(tmp_path / "SPY_full_1min.txt", edge_case_lines())
        assert_same_as_legacy(path, MINUTE, chunk_rows)

    @pytest.mark.parametrize("chunk_rows", (13, 391, 1_000))
    def test_several_days_with_the_last_one_repeated_and_corrected(self, tmp_path, chunk_rows):
        rng = random.Random(21)
        days = [datetime(2024, 6, 3) + timedelta(days=d) for d in range(4)]
        lines = [row for day in days for row in session(day, rng)]
        last = lines[-391:]
        lines += [row.rsplit(",", 1)[0] + ",777" for row in last]  # the correction
        path = write(tmp_path / "SPY.txt", lines)
        assert_same_as_legacy(path, MINUTE, chunk_rows)

    @pytest.mark.parametrize("chunk_rows", (3, 1_000))
    def test_crlf_and_leading_blank_lines(self, tmp_path, chunk_rows):
        lines = ["", "", *edge_case_lines(seed=5)[:900]]
        path = write(tmp_path / "SPY_crlf.txt", lines, newline="\r\n")
        assert_same_as_legacy(path, MINUTE, chunk_rows)

    @pytest.mark.parametrize("chunk_rows", (1, 4, 250_000))
    def test_daily_file_with_date_only_labels(self, tmp_path, chunk_rows):
        rng = random.Random(3)
        lines = []
        for offset in range(60):  # across the March DST change
            day = datetime(2024, 2, 20) + timedelta(days=offset)
            lines.append(f"{day:%Y-%m-%d},{rng.uniform(100, 110):.3f},112.5,98.25,105.5,{offset}.0")
        lines += [lines[10].replace("112.5", "113.5"), "2024-03-15,1,2,3"]
        path = write(tmp_path / "SPY_full_1day.txt", lines)
        assert_same_as_legacy(path, DAILY, chunk_rows)

    @pytest.mark.parametrize("seed", range(4))
    def test_random_files_with_scattered_duplicates(self, tmp_path, seed):
        rng = random.Random(seed)
        lines = session(datetime(2024, 5, 6), rng)
        extra = [lines[rng.randrange(len(lines))] for _ in range(rng.randint(5, 60))]
        # duplicates anywhere, some shifted so their OHLC differs from the original
        extra = [
            f"{r.split(',')[0]},{rng.randint(1, 9)},20,0.5,{rng.randint(1, 20)},3" for r in extra
        ]
        rng.shuffle(extra)
        for row in extra:
            lines.insert(rng.randrange(len(lines) + 1), row)
        path = write(tmp_path / "SPY.txt", lines)
        for chunk_rows in (2, 17, 128, 10_000):
            assert_same_as_legacy(path, MINUTE, chunk_rows)

    def test_empty_and_blank_files_yield_nothing(self, tmp_path):
        for name, body in (("empty", ""), ("blank", "\n  \r\n\n")):
            path = tmp_path / f"{name}.txt"
            path.write_text(body)
            parser = FirstRateCsvParser(chunk_rows=2)
            assert [b for c in parser.iter_chunks(path, MINUTE) for b in c.bars] == []
            assert parser.last_validation is not None
            assert parser.last_validation.row_count == 0

    def test_parse_file_is_the_flattened_stream(self, tmp_path):
        path = write(tmp_path / "SPY.txt", edge_case_lines(seed=2)[:700])
        whole = FirstRateCsvParser(chunk_rows=64).parse_file(path, MINUTE.instrument_id, MINUTE)
        assert [signature(b) for b in whole] == [
            signature(b) for b in legacy_parse(path, MINUTE)[0]
        ]


class TestPricePrecisionIsOnePerFile:
    """TRAP: the widest decimal count of the WHOLE file, padded exactly (no float rounding)."""

    def test_the_widest_row_may_sit_in_the_last_chunk(self, tmp_path):
        lines = [f"2024-05-06 09:{30 + i}:00,10.5,11,10,10.5,100" for i in range(6)]
        lines.append("2024-05-06 09:40:00,10.123,11,10,10.5,100")
        path = write(tmp_path / "SPY.txt", lines)
        bars = stream(path, MINUTE, chunk_rows=2)
        assert {p.precision for b in bars for p in (b.open, b.high, b.low, b.close)} == {3}
        assert [str(b.open) for b in bars][:2] == ["10.500", "10.500"]
        assert str(bars[-1].open) == "10.123"

    def test_a_row_that_never_becomes_a_bar_still_sets_the_precision(self, tmp_path):
        lines = [
            "2024-05-06 09:30:00,10.5,11,10,10.5,100",
            "2024-05-06 09:31:00,10.12345,10,11,10.5,100",  # high < low: dropped, 5 decimals
        ]
        path = write(tmp_path / "SPY.txt", lines)
        bars = stream(path, MINUTE, chunk_rows=1)
        assert [str(b.open) for b in bars] == ["10.50000"]

    def test_past_the_cap_rounds_half_even_like_decimal(self, tmp_path):
        lines = [
            "2024-05-06 09:30:00,10.0000000005,11,10,10.5,100",  # 10 decimals, tie -> even
            "2024-05-06 09:31:00,10.0000000015,11,10,10.5,100",
        ]
        path = write(tmp_path / "SPY.txt", lines)
        bars = stream(path, MINUTE, chunk_rows=1)
        assert [str(b.open) for b in bars] == ["10.000000000", "10.000000002"]
        assert bars[0].open.precision == 9

    def test_float_unrepresentable_values_stay_exact(self, tmp_path):
        value = "0.30000000000000004"  # 17 decimals, rounds to the 9-decimal cap
        lines = [
            f"2024-05-06 09:30:00,{value},0.4,0.1,0.2,1",
            "2024-05-06 09:31:00,1.1,1.2,1,1.1,1",
        ]
        path = write(tmp_path / "SPY.txt", lines)
        assert [signature(b) for b in stream(path, MINUTE, 1)] == [
            signature(b) for b in legacy_parse(path, MINUTE)[0]
        ]


class TestDuplicatesKeepTheLastOccurrence:
    """A duplicate in a LATER chunk replaces the earlier bar (futures keeps the first)."""

    def rows(self, count: int) -> list[str]:
        start = datetime(2024, 5, 6, 9, 30)
        return [
            f"{start + timedelta(minutes=i):%Y-%m-%d %H:%M:%S},10,11,9,10,{i}" for i in range(count)
        ]

    @pytest.mark.parametrize("chunk_rows", (1, 2, 3, 5))
    def test_a_correction_in_a_later_chunk_wins(self, tmp_path, chunk_rows):
        lines = self.rows(12) + [
            "2024-05-06 09:31:00,20,21,19,20,999",  # far from the original (chunk apart)
            "2024-05-06 09:41:00,30,31,29,30,555",
        ]
        path = write(tmp_path / "SPY.txt", lines)
        bars = stream(path, MINUTE, chunk_rows)
        by_close = {b.ts_init: b for b in bars}
        assert len(bars) == 12 == len(by_close)
        second = by_close[bars[1].ts_init]
        assert (str(second.open), str(second.volume)) == ("20", "999")
        last = bars[11]
        assert (str(last.open), str(last.volume)) == ("30", "555")
        assert [signature(b) for b in bars] == [signature(b) for b in legacy_parse(path, MINUTE)[0]]

    def test_a_repeat_of_the_final_day_at_the_end_of_the_file(self, tmp_path):
        day = self.rows(40)
        repeat = [r.replace(",10,11,9,10,", ",12,13,11,12,") for r in day]
        path = write(tmp_path / "SPY.txt", day + repeat)
        bars = stream(path, MINUTE, chunk_rows=7)
        assert len(bars) == 40
        assert {str(b.open) for b in bars} == {"12"}

    def test_the_same_stamp_straddling_a_chunk_boundary(self, tmp_path):
        lines = self.rows(4)
        lines[3:3] = ["2024-05-06 09:32:00,50,51,49,50,1"]  # 3rd and 4th lines, boundary at 2/3
        path = write(tmp_path / "SPY.txt", lines)
        bars = stream(path, MINUTE, chunk_rows=3)
        assert str(bars[2].open) == "50"

    def test_every_chunk_holds_bars_strictly_after_the_last(self, tmp_path):
        lines = self.rows(30)
        lines += ["2024-05-06 09:45:00,60,61,59,60,1"]
        path = write(tmp_path / "SPY.txt", lines)
        chunks = list(FirstRateCsvParser(chunk_rows=4).iter_chunks(path, MINUTE))
        stamps = [b.ts_init for c in chunks for b in c.bars]
        assert stamps == sorted(set(stamps))


class TestMemoryIsBoundedByTheChunk:
    def test_an_ordered_file_never_holds_more_than_a_chunk_and_the_last_stamp(self, tmp_path):
        lines = [
            f"2024-05-06 {9 + i // 60:02d}:{i % 60:02d}:00,10,11,9,10,1" for i in range(60 * 6)
        ]
        lines += lines[-30:]  # the usual end-of-file repeat
        path = write(tmp_path / "SPY.txt", lines)
        sizes = [len(c.bars) for c in FirstRateCsvParser(chunk_rows=25).iter_chunks(path, MINUTE)]
        assert max(sizes) <= 25 + 30 + 1

    def test_row_counts_total_every_well_formed_row(self, tmp_path):
        path = write(tmp_path / "SPY.txt", edge_case_lines(seed=3))
        parser = FirstRateCsvParser(chunk_rows=100)
        chunks = list(parser.iter_chunks(path, MINUTE))
        assert sum(c.row_count for c in chunks) == parser.last_validation.row_count
        assert sum(c.invalid_rows for c in chunks) == parser.last_validation.invalid_rows

    def test_unreadable_bytes_fail_before_any_bar_is_yielded(self, tmp_path):
        path = tmp_path / "SPY.txt"
        good = "2024-05-06 09:30:00,10,11,9,10,1\n" * 5
        path.write_bytes(good.encode() + b"\xff\xfe\n")
        parser = FirstRateCsvParser(chunk_rows=2)
        with pytest.raises(UnicodeDecodeError):
            next(iter(parser.iter_chunks(path, MINUTE)))

    def test_rejects_a_non_positive_chunk_size(self):
        with pytest.raises(ValueError):
            FirstRateCsvParser(chunk_rows=0)


class TestFarOutOfOrderFile:
    def test_a_stray_old_row_still_gives_exact_output_and_warns(self, tmp_path):
        import structlog

        lines = [f"2024-05-06 09:{30 + i:02d}:00,10,11,9,10,1" for i in range(30)]
        lines.insert(10, "2024-01-02 09:30:00,5,6,4,5,1")  # months out of order
        path = write(tmp_path / "SPY.txt", lines)
        with structlog.testing.capture_logs() as logs:
            bars = stream(path, MINUTE, chunk_rows=4)
        assert [signature(b) for b in bars] == [signature(b) for b in legacy_parse(path, MINUTE)[0]]
        assert any(e["event"] == "firstrate_file_far_out_of_order" for e in logs)
