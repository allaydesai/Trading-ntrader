# Tasks

## 1. Shared series writer
- [x] 1.1 Move `write_series`, `verify_series`, tally, marker and coverage helpers out of
      `futures_import_service` into `series_writer`; field maps to `coverage`. Existing
      futures/FX/crypto tests stay green (no behaviour change).
- [x] 1.2 Unit (failing first): `tests/unit/services/firstrate/test_series_writer.py` (tally
      samples, row-count / sample / precision mismatch, `series_complete`, damaged footer).

## 2. Streaming parser
- [x] 2.1 Frozen whole-file parser as the oracle (`_legacy_equity_parser.py`).
- [x] 2.2 Component (failing first): `test_equity_parser_streaming.py`: parity on an
      edge-case file (DST edges, mixed and past-cap decimals, junk rows, repeats everywhere,
      CRLF, blank lines, daily rows) at chunk sizes 1..250k; precision set by the last chunk;
      keep-LAST across chunk boundaries; bounded hold-back; unreadable bytes raise first.
- [x] 2.3 Implement `FirstRateCsvParser.iter_chunks` (scan + bounded hold-back).

## 3. Import service
- [x] 3.1 Component (failing first): `test_equity_streaming_import.py`: one part per chunk,
      metadata from the tally, interrupted write leaves the marker, next run reimports,
      empty/undecodable source keeps the series, validation totals across chunks.
- [x] 3.2 Implement the streamed `_import_ticker`; marker-aware classifier.

## 4. Records
- [x] 4.1 Size-cap baseline (`ImportService` 370 -> 297, `_import_ticker` entry dropped).
- [x] 4.2 README and `docs/agent/data-pipeline.md`.
- [x] 4.3 Peak-RSS and wall-time benchmark in the PR description.
