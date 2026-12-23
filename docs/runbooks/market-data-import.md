# Runbook: large market-data imports

For a 1-minute series, a whole-catalog rebuild or any import you cannot watch. The stock/ETF
importer streams in 250k-row chunks and stays well under 1 GB, but a cap turns a surprise into
a killed unit instead of a starved host. Command reference: the README's *Import Commands*;
bar-stamping rules: [`docs/agent/data-pipeline.md`](../agent/data-pipeline.md).

## 1. Run it capped: `scripts/import-unit.sh`

```bash
scripts/import-unit.sh --dry-run -- "$SOURCE_DIR" --format firstrate --catalog firstrate-etf  # the systemd-run command, nothing runs
scripts/import-unit.sh -- "$SOURCE_DIR" --format firstrate --asset-class etf \
    --catalog firstrate-etf --timeframe 1min
tail -f ~/.local/state/ntrader/import-logs/<unit>.log     # path and unit name are printed first
```

Everything after `--` is the importer's own arguments (its `--dry-run` goes there; the
wrapper's `--dry-run` goes before `--`). Defaults, each a flag or an `IMPORT_UNIT_*` variable
(`scripts/import-unit.sh --help`): `MemoryMax=2G`, `MemorySwapMax=0`, working directory = repo
root, `GLIBC_TUNABLES=glibc.rtld.execstack=2`, `uv` from `PATH`, log in
`${XDG_STATE_HOME:-~/.local/state}/ntrader/import-logs/`. A log under `/tmp`, `/var/tmp`,
`/dev/shm` or `/run` is refused: they are tmpfs, so they count against RAM.

It waits, then prints peak memory (`Memory peak:`, or `n/a` on a systemd too old to report it
with `--wait`) and wall time, and exits
with the import's status: `0` ok, `1` partial, `2` fatal, `137` killed at the memory cap
(`systemd-run` itself reports that kill as `1`, so the wrapper remaps it).

- **`--user` (default)**: a unit under your own user manager. Needs no privileges; use it.
- **`--system`**: `sudo -n systemd-run --uid=<you> --gid=<your group>`, for a host with no user
  manager (no login session or linger). It needs a passwordless sudo rule for `systemd-run`,
  and such a rule is root-equivalent: `systemd-run` can start any unit, and a `*` in the rule
  does not pin `--uid`. Add one only where that user already has full sudo.

## 2. Headroom check (before you start)

```bash
U=/sys/fs/cgroup/user.slice/user-$(id -u).slice
cat $U/memory.current $U/memory.max       # bytes in use now / this user's cap ("max" = none)
free -m; cat /proc/pressure/memory        # "some avg10" should be near 0.00
df -h /tmp "$CATALOG_DIR" "$BACKUP_ROOT"  # /tmp is tmpfs here: nothing of the import goes there
ps -u "$USER" -o rss=,cmd= --sort=-rss | head
```

`memory.current` + `--memory-max` must fit under `memory.max`; otherwise lower the cap or wait
for the other sessions. Do not start a second capped import beside a running one.

## 3. Backup (before a rebuild)

A rebuild deletes and rewrites each series, so copy first, **on disk, never `/tmp`**:

```bash
CATALOG=firstrate-etf
CATALOG_DIR="${CATALOG_BASE_PATH:-./data/catalogs}/$CATALOG"
BACKUP="$BACKUP_ROOT/$CATALOG-1min-$(date -u +%F)"      # BACKUP_ROOT: a directory on disk
mkdir -p "$BACKUP/data/bar"
cp -a "$CATALOG_DIR"/data/bar/*-1-MINUTE-LAST-EXTERNAL "$BACKUP/data/bar/"   # the bar dirs you rebuild
psql "$DATABASE_URL" -c "\copy (SELECT * FROM catalog_instruments WHERE catalog_name = '$CATALOG') TO '$BACKUP/catalog_instruments.csv' CSV HEADER"
du -sh "$BACKUP"; wc -l "$BACKUP/catalog_instruments.csv"
```

`catalog_instruments` is the gatekeeper for what counts as imported, so the bars and their rows
must be restored together. Nothing references the table by foreign key.

**Rollback** (first make sure the import is gone: `systemctl --user list-units 'ntrader-import-*'`;
the globs are the ones the backup used):

```bash
rm -rf "$CATALOG_DIR"/data/bar/*-1-MINUTE-LAST-EXTERNAL
cp -a "$BACKUP"/data/bar/. "$CATALOG_DIR"/data/bar/
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 --single-transaction <<SQL
DELETE FROM catalog_instruments WHERE catalog_name = '$CATALOG';
\copy catalog_instruments FROM '$BACKUP/catalog_instruments.csv' CSV HEADER
SQL
```

## 4. Verify from the Parquet footers

Never call `catalog.bars()` (or `query_bars`) on a multi-million-row 1-minute series: it builds
every `Bar` object in memory. A footer holds the row count and the min/max of every column.
Save as `footer_check.py`, run `uv run python -I footer_check.py <bar dir>`:

```python
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pyarrow.parquet as pq

bar_dir = Path(sys.argv[1])  # <catalog>/data/bar/<INSTRUMENT>-<BAR-SPEC>-EXTERNAL
if (bar_dir / ".import-incomplete").exists():
    sys.exit(f"{bar_dir.name}: .import-incomplete is present, re-run the import")
rows, first, last = 0, None, None
for part in sorted(bar_dir.glob("*.parquet")):
    md = pq.ParquetFile(part).metadata  # the footer only, no row data
    col = md.schema.names.index("ts_init")
    rows += md.num_rows
    for i in range(md.num_row_groups):
        stats = md.row_group(i).column(col).statistics
        first = stats.min if first is None else min(first, stats.min)
        last = stats.max if last is None else max(last, stats.max)
ny = ZoneInfo("America/New_York")
at = lambda ns: datetime.fromtimestamp(ns / 1e9, tz=timezone.utc).astimezone(ny)  # noqa: E731
print(f"{bar_dir.name}: {rows:,} rows, first close {at(first):%F %T %Z}, last close {at(last):%F %T %Z}")
```

Expect: the row count equals `catalog_instruments.bar_count_minute` (`_5min`, `_hourly`, ...)
for the ticker; the first and last closes are one bar after the source file's first and last
labels (the file names under the bar directory carry the same bounds, so `ls | head -1; ls |
tail -1` is a free sanity check); no `.import-incomplete`. To read a few bars, filter on `ts_init`
with `pq.read_table(part, filters=[...])` for a day, not the series.

## 5. Re-running after bars became close-stamped

`import` with no `--timeframe` (all five for `etf`, `futures`, `fx`, `crypto`; `daily` for
`stock`) classifies every series per timeframe by comparing the close of the source file's last
row with `catalog_instruments.date_range_end_<timeframe>`:

- **First run after a catalog was imported open-stamped:** a series whose DB
  `date_range_end_*` still holds the old start-stamped time never matches, so it is
  **re-imported** at its close (slow: a full rewrite, so back up first). A timeframe already
  rebuilt (say `--timeframe 1min`) already matches and is skipped.
- **Second run:** every complete series now matches and is **skipped**. In the import summary
  `New:` and `Re-imported:` should be `0` and `Skipped:` the full count; anything else means a
  source file changed or a series is incomplete.

To predict the first run, look at the ends: `SELECT ticker, date_range_end_daily,
date_range_end_minute FROM catalog_instruments WHERE catalog_name = '<name>'`. A close-stamped
daily end of a stock or ETF sits at 16:00 New York; an open-stamped one at 00:00.
