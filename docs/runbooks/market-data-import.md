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
root, `GLIBC_TUNABLES` passed on if you set it, `uv` from `PATH`, log in
`${XDG_STATE_HOME:-~/.local/state}/ntrader/import-logs/`. A log under `/tmp`, `/var/tmp`,
`/dev/shm` or `/run` is refused: they are tmpfs, so they count against RAM.

It waits, then prints peak memory (`Memory peak:`, or `n/a` on a systemd too old to report it
with `--wait`) and wall time, and exits
with the import's status: `0` ok, `1` partial, `2` fatal, `137` killed at the memory cap, `125`
the unit never started (`systemd-run` reports both of those as `1`, the same as a partial
import, so the wrapper remaps them).

The unit does not inherit your shell's environment. The settings that choose the target
(`DATABASE_URL`, `CATALOG_BASE_PATH`, `DEFAULT_CATALOG_NAME`, ... the full list is in `--help`)
are forwarded by name when set, so the import writes where your backup looked, and the
`target:` line says which; everything else comes from `<workdir>/.env`. Pass an extra variable
as `--env NAME` (secret-looking names must be given this way, never as `NAME=VALUE`).

- **`--user` (default)**: a unit under your own user manager. Needs no privileges; use it.
- **`--system`**: `sudo -n systemd-run --uid=<you> --gid=<your group>`, for a host with no user
  manager (no login session or linger). sudo resets the environment, so it cannot forward the
  settings above and refuses to start while any is set: unset them and let `<workdir>/.env`
  decide. It needs a passwordless sudo rule for `systemd-run`,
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

A rebuild deletes and rewrites each series, so snapshot first: **on disk, never `/tmp`**, and
into a new directory every time (`mkdir` without `-p` refuses an existing one, so a second
backup after a failed import cannot be mixed into the first). Save each block as a file and run
it with `bash`: `set -e` is silently off inside a pasted `&&`/`||` list.

Resolve the catalog directory with the importer's own settings (`.env` included), from the
directory the wrapper runs in (`--workdir`, the repo root by default); the backup must look at
the files the import will rewrite:

```bash
CATALOG=firstrate-etf
CATALOG_DIR="$(uv run python -c 'from pathlib import Path; from src.config import get_settings; print(Path(get_settings().catalog.catalog_base_path).resolve())')/$CATALOG"
ls "$CATALOG_DIR/data/bar" | head -3        # look at it before going on
```

```bash
# backup.sh   run: CATALOG=... CATALOG_DIR=... BACKUP_ROOT=/path/on/disk BAR_SPEC=1-MINUTE-LAST bash backup.sh
# BAR_SPEC is what the import rewrites: 5-MINUTE-LAST, ..., 1-MINUTE-MID (fx), or '*' for a run
# with no --timeframe (every series of the catalog).
set -euo pipefail
: "${CATALOG:?}" "${CATALOG_DIR:?}" "${BACKUP_ROOT:?}" "${BAR_SPEC:?}" "${DATABASE_URL:?}"
bar_dir="$CATALOG_DIR/data/bar"
[[ -n "$(find "$bar_dir" -mindepth 1 -maxdepth 1 -type d -name "*-$BAR_SPEC-EXTERNAL" -print -quit)" ]] ||
  { echo "no $BAR_SPEC series in $bar_dir" >&2; exit 1; }
BACKUP="$BACKUP_ROOT/$CATALOG-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$BACKUP_ROOT"
mkdir "$BACKUP"                                   # no -p: an existing snapshot is an error
mkdir "$BACKUP/data" "$BACKUP/data/bar"
find "$bar_dir" -mindepth 1 -maxdepth 1 -type d -name "*-$BAR_SPEC-EXTERNAL" \
  -exec cp -a -t "$BACKUP/data/bar" {} +          # batched: no argument-list limit
for t in catalog_instruments catalog_dividends catalog_stock_splits; do
  psql "$DATABASE_URL" -v ON_ERROR_STOP=1 \
    -c "\copy (SELECT * FROM $t WHERE catalog_name = '$CATALOG') TO '$BACKUP/$t.csv' CSV HEADER"
done
# Shared between catalogs, so kept for review only; rollback.sh does not restore it.
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -c "\copy (SELECT * FROM instrument_metadata WHERE ticker IN (SELECT ticker FROM catalog_instruments WHERE catalog_name = '$CATALOG')) TO '$BACKUP/instrument_metadata.csv' CSV HEADER"
# Written last: only a snapshot that has a MANIFEST is complete.
printf 'catalog=%s\nbar_spec=%s\ncreated=%s\n' "$CATALOG" "$BAR_SPEC" "$(date -u +%FT%TZ)" > "$BACKUP/MANIFEST"
du -sh "$BACKUP"; wc -l "$BACKUP"/*.csv; echo "snapshot: $BACKUP"
```

`catalog_instruments` is the gatekeeper for what counts as imported, so the bars and their rows
are restored together, and `BAR_SPEC` must cover every timeframe the import rewrites (the rows
carry all of them). The import also replaces the catalog's dividend and split rows when it
discovers supplementary files, hence the other two tables. None of the three is the target of
a foreign key. An ETF import also writes `instrument_metadata` (FMP resolutions, venue
overrides); a rollback leaves those rows alone, so if a ticker's venue changed, compare it with
`instrument_metadata.csv` and review it as `docs/agent/code-review.md` describes for venues.

**Rollback.** First make sure the import is gone: `systemctl --user is-active <unit>` with the
unit name the wrapper printed (`sudo systemctl is-active <unit>` for `--system`) must not say
`active`. The restore insists on a complete snapshot of this catalog, stages every copy beside
the live series, swaps them in by rename, and puts the previous series back if the database
step fails:

```bash
# rollback.sh   run: CATALOG=... CATALOG_DIR=... BACKUP=<the snapshot line> bash rollback.sh
set -euo pipefail
: "${CATALOG:?}" "${CATALOG_DIR:?}" "${BACKUP:?}" "${DATABASE_URL:?}"
grep -qx "catalog=$CATALOG" "$BACKUP/MANIFEST"    # a complete snapshot of this catalog, or stop
shopt -s nullglob
dirs=("$BACKUP"/data/bar/*/)
((${#dirs[@]})) || { echo "no series in $BACKUP" >&2; exit 1; }
for t in catalog_instruments catalog_dividends catalog_stock_splits; do test -s "$BACKUP/$t.csv"; done
bar_dir="$CATALOG_DIR/data/bar"
stage="$CATALOG_DIR/.rollback-$(date -u +%Y%m%dT%H%M%SZ)"   # same filesystem: the moves are renames
mkdir "$stage" "$stage/new" "$stage/old"
for d in "${dirs[@]}"; do cp -a "${d%/}" "$stage/new/"; done # every copy is staged before any swap
swap() {
  local d n
  for d in "${dirs[@]}"; do
    n=$(basename "$d")
    if [[ -e "$bar_dir/$n" ]]; then mv "$bar_dir/$n" "$stage/old/$n" || return 1; fi
    mv "$stage/new/$n" "$bar_dir/$n" || return 1
  done
}
undo() {
  local d n
  for d in "${dirs[@]}"; do
    n=$(basename "$d")
    if [[ -e "$stage/old/$n" ]]; then rm -rf "${bar_dir:?}/$n"; mv "$stage/old/$n" "$bar_dir/$n"; fi
  done
}
swap || { echo "swap failed: restoring the previous series" >&2; undo; exit 1; }
if ! psql "$DATABASE_URL" -v ON_ERROR_STOP=1 --single-transaction <<SQL
DELETE FROM catalog_instruments  WHERE catalog_name = '$CATALOG';
DELETE FROM catalog_dividends    WHERE catalog_name = '$CATALOG';
DELETE FROM catalog_stock_splits WHERE catalog_name = '$CATALOG';
\copy catalog_instruments  FROM '$BACKUP/catalog_instruments.csv'  CSV HEADER
\copy catalog_dividends    FROM '$BACKUP/catalog_dividends.csv'    CSV HEADER
\copy catalog_stock_splits FROM '$BACKUP/catalog_stock_splits.csv' CSV HEADER
SQL
then
  echo "database restore failed: restoring the previous series" >&2
  undo
  exit 1
fi
echo "restored. The replaced series are in $stage/old; delete $stage once section 4 checks out."
```

A series the import created that the snapshot does not hold is not removed; delete it by hand.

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
