# Proposal: Stream the FirstRate stock/ETF importer

## Why

Re-importing `firstrate-etf` after close-stamping (#114) ran the 4 GB host into its cgroup
limit: SPY 5-minute took 7 hours under throttling, GLD 1-minute was OOM-killed at 2.0 GB, and
TLT 1-minute (2.57M rows) reached 1.54 GB and was still growing. SPY 1-minute (4.56M rows,
249 MB of text) needs 3-4 GB. The stock/ETF path holds a file in memory several times over
(the text, every line, every parsed row, every `Bar`, a sorted copy, an Arrow table, and then
the whole series read back for verification). The futures, FX and crypto importers already
stream (#50); the stock/ETF importer is the last one that does not.

## What changes

- `FirstRateCsvParser.iter_chunks` reads the file in `chunk_rows` (250k) at a time and yields
  ascending, non-overlapping bar batches. `ImportService` writes each as one Parquet part
  through the shared series writer, verifies from the Parquet footers plus sampled bars read
  back by timestamp (no full read-back), and records metadata from a tally.
- The write/verify/record helpers move from `futures_import_service` to
  `src/services/firstrate/series_writer.py` so all four importers share one implementation;
  the timeframe field maps move to `coverage.py`; the batch dataclass is `BarChunk`
  (`FuturesChunk` stays as an alias).
- The re-run classifier stays metadata-driven (ADR-5) but treats a pending
  `.import-incomplete` marker as "reimport", so a rewrite that dies after deleting the old
  parts is healed instead of trusted.
- Out of scope: futures, FX and crypto behaviour, the close-stamp rules, CLI flags, and any
  change to catalogs already on disk.

## Impact

- Peak RSS of one stock/ETF import is bounded by the chunk size, not the file size.
- A series is now several Parquet parts (one per chunk; ~19 for SPY 1-minute) instead of one.
  No reader in the repository assumes one file per bar type (audited, see `design.md`).
- Output is bar-for-bar identical to the whole-file parser (parity-tested against a frozen
  copy of it), including the single per-file price precision and keep-LAST de-duplication.
