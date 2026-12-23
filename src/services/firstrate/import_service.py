"""Import pipeline orchestrator for FirstRate data.

Coordinates the per-ticker import loop: parse CSV -> validate -> write Parquet
-> verify integrity -> upsert metadata. Handles error isolation so that a
single ticker failure does not abort the batch.

A file is streamed, never held whole: the parser yields bars a chunk at a time and each chunk
becomes one Parquet part (:mod:`src.services.firstrate.series_writer`), so peak memory depends
on the chunk size, not the file size.
"""

import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Optional

import structlog
from nautilus_trader.model.data import BarType

from src.models.catalog import AssetClass, ImportResult
from src.services.bar_timestamps import US_EQUITY_CLOSE, DailyClose, close_stamp
from src.services.firstrate.catalog_manager import CatalogManager
from src.services.firstrate.coverage import (
    bar_count_field_for_timeframe as _bar_count_field_for_timeframe,
)
from src.services.firstrate.coverage import (
    date_range_end_field_for_timeframe as _date_range_end_field_for_timeframe,
)
from src.services.firstrate.coverage import from_ns

# Reuse the pure filename→timeframe inference from the dry-run scanner so the
# import filter and the dry-run scan agree on which file belongs to which
# timeframe (single source of truth; no third copy of the suffix map).
from src.services.firstrate.dry_run import _UNKNOWN_TIMEFRAME, _infer_timeframe
from src.services.firstrate.import_verification import collect_ohlc_warnings
from src.services.firstrate.instrument_mapper import InstrumentMapper
from src.services.firstrate.metadata_service import MetadataService
from src.services.firstrate.parsers.base import get_parser
from src.services.firstrate.parsers.firstrate_futures_parser import DEFAULT_CHUNK_ROWS
from src.services.firstrate.series_writer import (
    DEFAULT_SAMPLE_SIZE,
    INCOMPLETE_MARKER,
    SeriesTally,
    bar_directory,
    record_timeframe,
    rewrite_pending,
    verify_series,
    write_series,
)
from src.services.firstrate.source_probe import compute_source_last_date

if TYPE_CHECKING:
    from nautilus_trader.model.identifiers import InstrumentId

    from src.models.catalog import ValidationResult
    from src.models.instrument_metadata import InstrumentMetadata
    from src.services.metadata.instrument_metadata_service import (
        InstrumentMetadataService,
    )

logger = structlog.get_logger(__name__)

#: Decisions returned by :meth:`ImportService._classify_ticker`.
ClassifierDecision = Literal["new", "reimported", "skipped"]


class ImportService:
    """Orchestrates per-ticker import from CSV to Parquet catalog.

    Pure orchestrator — delegates parsing, writing, mapping, and metadata
    to injected dependencies. Owns the import loop and error isolation.

    Args:
        catalog_manager: Resolves named catalogs to ParquetDataCatalog.
        metadata_service: CRUD for catalog instrument metadata.
        instrument_mapper: Resolves tickers to Nautilus InstrumentIds.
        metadata_resolver: Optional Epic-1 ``InstrumentMetadataService`` used to
            resolve each parsed ticker's instrument metadata cache-first (Story
            2.4 AC4). ``None`` (the default) disables resolution — the Phase-1
            stocks path and existing call sites pass nothing and are unaffected.
        chunk_rows: Rows the parser reads (and one Parquet part holds) per chunk.
        sample_size: Bars read back by timestamp to verify a written series.
    """

    #: Session close of a daily bar; the parser's (``FirstRateCsvParser.daily_close``).
    daily_close: DailyClose = US_EQUITY_CLOSE

    def __init__(
        self,
        catalog_manager: CatalogManager,
        metadata_service: MetadataService,
        instrument_mapper: InstrumentMapper,
        metadata_resolver: "InstrumentMetadataService | None" = None,
        *,
        chunk_rows: int = DEFAULT_CHUNK_ROWS,
        sample_size: int = DEFAULT_SAMPLE_SIZE,
    ) -> None:
        self._chunk_rows = chunk_rows
        self._sample_size = sample_size
        self._catalog_manager = catalog_manager
        self._metadata_service = metadata_service
        self._instrument_mapper = instrument_mapper
        self._metadata_resolver = metadata_resolver
        # Tickers whose metadata has already been resolved this instance's
        # lifetime. The CLI reuses one ImportService across all timeframe passes,
        # so this dedups resolution to at-most-once per ticker per run — without
        # it, a ticker present in N timeframes (e.g. the 5-timeframe ETF default)
        # would re-invoke resolve() N times, re-hitting the provider for every
        # not-yet-RESOLVED ticker on each pass.
        self._resolved_tickers: set[str] = set()
        # Story 2.7 AC2: the domain InstrumentMetadata returned by the Epic-1
        # cache-first resolver, captured per ticker (deduped), so the CLI can
        # fold a ResolutionSummary (resolved / descriptive-gaps / venue-
        # unresolved) into the end-of-run summary. Keyed by ticker so a ticker
        # spanning multiple timeframe passes is recorded exactly once.
        self._resolved_metadata: dict[str, "InstrumentMetadata"] = {}
        # Tickers already venue-qualified this run, mapped to their computed
        # identity (Story 3.1). The resolved venue is stable within a run
        # (cache-first), so qualification — a catalog_instruments read+write —
        # runs at most once per ticker even across the 5 ETF timeframe passes,
        # mirroring the _resolved_tickers dedup. ``None`` records a deliberately
        # unqualified (VENUE_UNRESOLVED) ticker so later passes re-skip it
        # without re-nulling the row every pass.
        self._qualified_ids: dict[str, "InstrumentId | None"] = {}

    @property
    def resolved_metadata(self) -> "list[InstrumentMetadata]":
        """Domain metadata resolved this run, deduped per ticker (Story 2.7 AC2).

        Empty when no metadata resolver is injected (the Phase-1 stocks path) or
        when every resolution faulted. Consumed by the CLI to build the
        end-of-run ``ResolutionSummary``.
        """
        return list(self._resolved_metadata.values())

    def import_directory(
        self,
        source_dir: Path,
        catalog_name: str,
        asset_class: AssetClass,
        timeframe: str = "1-DAY-LAST",
    ) -> list[ImportResult]:
        """Import all ticker CSV files from a source directory.

        Args:
            source_dir: Root directory containing alphabetical subdirectories.
            catalog_name: Target catalog name for Parquet output.
            asset_class: Asset class for parser selection and metadata.
            timeframe: Bar timeframe spec (default: "1-DAY-LAST").

        Returns:
            List of ImportResult for each discovered ticker.

        Raises:
            FileNotFoundError: If source_dir does not exist.
            ValueError: If instrument mapper profiles are not loaded.
        """
        if not source_dir.exists():
            raise FileNotFoundError(f"Source directory does not exist: {source_dir}")

        if not self._instrument_mapper.is_loaded(catalog_name):
            raise ValueError(
                f"Instrument mapper not loaded for catalog '{catalog_name}'. "
                "Load company profiles before importing."
            )

        tickers = self._discover_tickers(source_dir, timeframe)
        logger.info(
            "import_directory_start",
            source_dir=str(source_dir),
            catalog_name=catalog_name,
            asset_class=asset_class.value,
            ticker_count=len(tickers),
        )

        results: list[ImportResult] = []
        # Running counts for the per-ticker progress line (Story 2.7 AC1).
        running = {"success": 0, "failed": 0, "skipped": 0}
        total = len(tickers)
        for index, (ticker, file_path) in enumerate(tickers, start=1):
            result = self._import_ticker(
                ticker=ticker,
                file_path=file_path,
                catalog_name=catalog_name,
                asset_class=asset_class,
                timeframe=timeframe,
            )
            results.append(result)

            # Story 2.7 AC1: report progress (current ticker, running counts,
            # errors) via structured logging so a long batch is observable as it
            # runs — complementing the start/complete bookends. "skipped" is its
            # own bucket; any non-success/non-skipped status counts as failed.
            if result.status == "success":
                running["success"] += 1
            elif result.status == "skipped":
                running["skipped"] += 1
            else:
                running["failed"] += 1
            logger.info(
                "import_progress",
                ticker=ticker,
                timeframe=timeframe,
                index=index,
                total=total,
                success=running["success"],
                failed=running["failed"],
                skipped=running["skipped"],
                error=result.error if result.status == "failed" else None,
            )

        success = sum(1 for r in results if r.status == "success")
        failed = sum(1 for r in results if r.status == "failed")
        skipped = sum(1 for r in results if r.outcome == "skipped")
        reimported = sum(1 for r in results if r.outcome == "reimported")
        new = sum(1 for r in results if r.outcome == "new")
        logger.info(
            "import_directory_complete",
            total=len(results),
            success=success,
            failed=failed,
            skipped=skipped,
            reimported=reimported,
            new=new,
        )
        return results

    def _import_ticker(
        self,
        ticker: str,
        file_path: Path,
        catalog_name: str,
        asset_class: AssetClass,
        timeframe: str = "1-DAY-LAST",
    ) -> ImportResult:
        """Execute the full import loop for a single ticker.

        Story 1-7 adds an idempotent re-run short-circuit: ``_classify_ticker``
        decides whether this ticker is ``"skipped"``, ``"reimported"``, or
        ``"new"``. Skipped tickers exit immediately with no parser, no
        ``catalog.write_data``, and no metadata upsert. Reimported / new
        tickers go through the full import path and have their result tagged
        with an ``outcome`` field for the CLI summary.

        The file is never held whole: :meth:`_stream_ticker` writes one Parquet part per chunk
        and verifies from the Parquet footers, so peak memory depends on the chunk size.

        Args:
            ticker: Trading symbol (e.g., "SPY").
            file_path: Path to the ticker's CSV file.
            catalog_name: Target catalog name.
            asset_class: Asset class for parser selection.
            timeframe: Bar timeframe spec.

        Returns:
            ImportResult with status, row_count, duration, and outcome.
        """
        start = time.perf_counter()
        try:
            # 0. Classify (story 1-7): metadata is the source of truth.
            decision = self._classify_ticker(
                ticker=ticker,
                file_path=file_path,
                catalog_name=catalog_name,
                timeframe=timeframe,
            )
            if decision == "skipped":
                logger.info(
                    "ticker_import_skipped",
                    ticker=ticker,
                    catalog=catalog_name,
                    timeframe=timeframe,
                    reason="already complete",
                )
                return self._result(ticker, start, status="skipped", outcome="skipped")

            # 1a. Resolve instrument metadata (Story 2.4 AC4). Moved ahead of
            #     identity resolution (Story 3.1): the qualified venue must be
            #     known before parsing, because bars are stamped with the
            #     instrument id and written under {INSTRUMENT_ID}/{BAR_TYPE}/ — a
            #     later venue change would orphan them. Cache-first, deduped, and
            #     fault-isolated inside the helper (a metadata hiccup never fails
            #     an otherwise-good bar import).
            self._resolve_metadata(ticker)

            # 1b. Qualify (Story 3.1): source the venue from the resolved
            #     instrument_metadata and sync catalog_instruments.nautilus_id
            #     (ADR-3). A VENUE_UNRESOLVED ticker returns None — left
            #     unqualified, no nautilus_id fabricated (AC3). Its exclude/flag/
            #     keep-bars handling is Story 3.5; here it is skipped this run.
            instrument_id = self._qualify_ticker(ticker, catalog_name)
            if instrument_id is None:
                logger.info(
                    "ticker_unqualified",
                    ticker=ticker,
                    catalog=catalog_name,
                    timeframe=timeframe,
                    reason="venue unresolved — deferred to Story 3.5",
                )
                # A reason distinguishes this deliberate venue-unresolved skip from an
                # idempotent "already complete" skip in the per-ticker progress line (error
                # is not surfaced as a failure — the summary/exit-code key on status, which
                # stays "skipped").
                return self._result(
                    ticker,
                    start,
                    status="skipped",
                    outcome="skipped",
                    error="venue unresolved — deferred to Story 3.5",
                )

            bar_type = BarType.from_str(f"{instrument_id}-{timeframe}-EXTERNAL")
            return self._stream_ticker(
                ticker, file_path, catalog_name, asset_class, bar_type, timeframe, decision, start
            )
        except Exception as e:
            logger.error(
                "ticker_import_failed",
                ticker=ticker,
                asset_class=asset_class.value
                if isinstance(asset_class, AssetClass)
                else str(asset_class),
                error=str(e),
                exc_info=True,
            )
            return self._result(ticker, start, status="failed", error=str(e))

    def _result(self, ticker: str, start: float, **fields) -> ImportResult:
        """An :class:`ImportResult` for ``ticker`` timed from ``start``."""
        return ImportResult(ticker=ticker, duration=time.perf_counter() - start, **fields)

    def _stream_ticker(
        self,
        ticker: str,
        file_path: Path,
        catalog_name: str,
        asset_class: AssetClass,
        bar_type: BarType,
        timeframe: str,
        decision: ClassifierDecision,
        start: float,
    ) -> ImportResult:
        """Stream the file into the catalog, verify it, and record it (steps 3-7).

        :func:`write_series` reads the file up to its first valid bar before deleting
        anything, so an empty or unreadable file fails here with the existing partition
        untouched, and leaves the ``.import-incomplete`` marker until the series is verified
        and recorded: a crash or a failed check means the next run re-imports.
        """
        parser = get_parser(asset_class, chunk_rows=self._chunk_rows)
        catalog = self._catalog_manager.resolve_catalog(catalog_name)

        # 3-4. Parse and write one Parquet part per chunk. Any existing bars for this exact
        #      bar_type are deleted first so a re-import (or an orphan-heal where the
        #      metadata row was lost but the Parquet partition survived) overwrites rather
        #      than appends: Nautilus `write_data` always appends a new part, and the
        #      duplicated rows would double-count in every backtest.
        tally = write_series(catalog, parser, file_path, bar_type, None)
        if tally.count == 0:
            logger.warning("no_bars_parsed", ticker=ticker)
            return self._result(ticker, start, status="failed", error="No bars parsed from file")

        # 4a. OHLC sanity (Story 2.5 AC1). Nautilus rejects out-of-range OHLC at Bar
        #     construction, so high<low / negative-volume rows are dropped before they become
        #     bars: the parser's raw-row validation (totalled over every chunk) is the only
        #     place they stay visible. Non-blocking, but never silent: logged here and
        #     threaded into ImportResult.warnings for the summary (AC4).
        ohlc_warnings = self._log_ohlc_flags(ticker, bar_type, parser.last_validation)

        # 5-6. Verify the row count from the Parquet footers and sampled bars read back by
        #      timestamp (never the whole series).
        failure = verify_series(catalog, bar_type, tally, self._sample_size)
        if failure is None and tally.out_of_order:
            # The parser only drops a bar when the file changed between its two passes.
            failure = f"{tally.out_of_order} row(s) dropped: the source changed during the import"
        if failure is not None:
            logger.warning("series_verification_failed", ticker=ticker, error=failure)
            return self._result(
                ticker,
                start,
                status="failed",
                row_count=tally.count,
                error=failure,
                warnings=ohlc_warnings,
            )

        # 7. Upsert metadata (gatekeeper — only after verification)
        if not self._upsert_metadata(ticker, catalog_name, tally, timeframe):
            return self._result(
                ticker,
                start,
                status="failed",
                row_count=tally.count,
                error="Metadata upsert failed — no instrument record found",
                warnings=ohlc_warnings,
            )
        (bar_directory(catalog, bar_type) / INCOMPLETE_MARKER).unlink(missing_ok=True)
        logger.info("ticker_import_success", ticker=ticker, row_count=tally.count, outcome=decision)
        return self._result(
            ticker,
            start,
            status="success",
            row_count=tally.count,
            outcome=decision,
            warnings=ohlc_warnings,
        )

    @staticmethod
    def _log_ohlc_flags(
        ticker: str, bar_type: BarType, validation: "ValidationResult | None"
    ) -> list[str]:
        """The OHLC/integrity warnings of a parsed file, logged with their true row count."""
        warnings = collect_ohlc_warnings(validation)
        if warnings:
            # Log the true count of flagged source rows (invalid_rows), not len(warnings):
            # validate_bars can emit several error strings per row, and the list is capped
            # + carries a truncation note, so its length over-counts.
            logger.warning(
                "ohlc_sanity_flagged",
                ticker=ticker,
                timeframe=str(bar_type.spec),
                invalid_rows=validation.invalid_rows if validation is not None else len(warnings),
                sample=warnings[:3],
            )
        return warnings

    # ------------------------------------------------------------------
    # Idempotent re-run classifier (story 1-7)
    # ------------------------------------------------------------------
    #
    # ADR-5 in _bmad-output/planning-artifacts/architecture.md:212-216 declares
    # that the ``catalog_instruments`` row (not the Parquet file on disk) is
    # the gatekeeper for "what was successfully imported". The classifier
    # must decide skip / reimport / new *solely* from metadata plus a cheap
    # source-CSV last-date probe — never by scanning the filesystem for
    # orphan Parquet files. See that ADR before touching this method.

    def _resolved_venue_for(self, ticker: str) -> Optional[str]:
        """The venue this run resolved for a ticker, or ``None`` if it did not resolve one.

        Reads the per-run resolution cache rather than the DB: by the time a ticker is
        classified, ``_resolve_metadata`` has already populated it, so this costs
        nothing. ``None`` covers both "no resolver configured" and "venue unresolved",
        and in both cases there is no corrected venue to drift away from.
        """
        metadata = self._resolved_metadata.get(ticker)
        return metadata.venue if metadata is not None else None

    def _classify_ticker(
        self,
        ticker: str,
        file_path: Path,
        catalog_name: str,
        timeframe: str,
    ) -> ClassifierDecision:
        """Classify a ticker as ``"skipped"``, ``"reimported"``, or ``"new"``.

        Looks up the existing :class:`CatalogInstrument` row and compares its
        ``date_range_end`` / ``bar_count_<timeframe>`` fields against the
        close of the source CSV's latest row (its label, via
        :func:`compute_source_last_date`, is the bar open; the parser stores the bar at
        its close, :mod:`src.services.bar_timestamps`).

        Decisions:

        - Metadata row missing (should not happen post-``load_company_profiles``
          but safe default): ``"new"``.
        - Metadata row present but ``date_range_end`` is ``None`` OR the
          ``bar_count_<tf>`` field is 0: ``"new"`` (orphan or never imported
          *this* timeframe).
        - Source probe returns ``None`` (empty / malformed source): ``"new"``
          so the real import path fails loudly with "No bars parsed from file"
          instead of silently skipping.
        - The comparison is at full datetime precision for every timeframe,
          so an afternoon re-run of a morning import does not silently skip
          the new bars, and a series imported before bars were close-stamped
          (its stored end is the last bar's open) never matches and is
          re-imported at its close.
        - Source < metadata: ``"reimported"`` with a structured warning —
          stale metadata should never mask a source regression.
        - Source == metadata: ``"skipped"``.
        - Source > metadata: ``"reimported"``.

        The source probe is only called when the metadata row is present
        AND the bar_count for this timeframe is > 0 — first-time imports
        and orphan heals skip the full-file scan entirely.

        Args:
            ticker: Trading symbol.
            file_path: Source CSV path.
            catalog_name: Catalog name to scope the metadata lookup.
            timeframe: Bar timeframe spec (e.g., ``"1-DAY-LAST"``). Used to
                pick the right ``bar_count_*`` field and the comparison
                granularity.

        Returns:
            One of ``"skipped"``, ``"reimported"``, or ``"new"``.
        """
        existing = self._metadata_service.get_instrument_sync(catalog_name, ticker)

        if existing is None:
            self._log_classification(ticker, "new", None, None, timeframe)
            return "new"

        # Venue drift forces a re-import regardless of dates. Bars are written under
        # {TICKER}.{VENUE}-..., but every column this classifier compares
        # (date_range_end_*, bar_count_*) is venue-independent — so a ticker whose
        # venue was corrected since its last import looks "already complete" and gets
        # skipped, leaving its bars stranded at the old path with nothing at the new
        # one. This is how the ETF catalog ended up with 17,255 orphaned partitions.
        resolved_venue = self._resolved_venue_for(ticker)
        if resolved_venue is not None and existing.exchange != resolved_venue:
            logger.warning(
                "ticker_venue_drift_forces_reimport",
                ticker=ticker,
                timeframe=timeframe,
                stored_venue=existing.exchange,
                resolved_venue=resolved_venue,
            )
            return "reimported"

        # Compare against THIS timeframe's own stored end, not the shared
        # date_range_end (which after a full import holds the finest timeframe's
        # last bar and made every coarser timeframe re-import on each run).
        end_field = _date_range_end_field_for_timeframe(timeframe)
        metadata_end = getattr(existing, end_field, None)
        bar_count_field = _bar_count_field_for_timeframe(timeframe)
        bar_count = getattr(existing, bar_count_field, 0) or 0

        # Orphan state or never-imported-this-timeframe. Skip the probe —
        # the result would be discarded and multi-hundred-MB minute CSVs
        # would cause wasted I/O on every first-time bulk import.
        if metadata_end is None or bar_count <= 0:
            self._log_classification(ticker, "new", metadata_end, None, timeframe)
            return "new"

        source_open = compute_source_last_date(file_path)

        # Empty / malformed source — let the real import path fail loudly.
        if source_open is None:
            self._log_classification(ticker, "new", metadata_end, None, timeframe)
            return "new"

        # The stored end is the last bar's close; so is this.
        source_last = close_stamp(source_open, timeframe, self.daily_close)
        source_ref = source_last
        metadata_ref = metadata_end

        if source_ref == metadata_ref:
            # The marker is the one thing besides metadata a skip trusts: a streamed rewrite
            # that died after deleting the old parts leaves it (and the old metadata row,
            # which still says "complete") behind, and only the next import can heal that.
            if self._rewrite_pending(existing, catalog_name, timeframe):
                logger.warning("series_rewrite_incomplete", ticker=ticker, timeframe=timeframe)
                self._log_classification(ticker, "reimported", metadata_end, source_last, timeframe)
                return "reimported"
            self._log_classification(ticker, "skipped", metadata_end, source_last, timeframe)
            return "skipped"

        if source_ref < metadata_ref:
            logger.warning(
                "source_date_behind_metadata",
                ticker=ticker,
                metadata_date_end=metadata_end.isoformat(),
                source_last_date=source_last.isoformat(),
                timeframe=timeframe,
            )
            self._log_classification(ticker, "reimported", metadata_end, source_last, timeframe)
            return "reimported"

        self._log_classification(ticker, "reimported", metadata_end, source_last, timeframe)
        return "reimported"

    def _rewrite_pending(self, row, catalog_name: str, timeframe: str) -> bool:
        """True when this series' last streamed rewrite never finished (its marker is on disk)."""
        if not row.nautilus_id:
            return False
        catalog = self._catalog_manager.resolve_catalog(catalog_name)
        return rewrite_pending(bar_directory(catalog, f"{row.nautilus_id}-{timeframe}-EXTERNAL"))

    @staticmethod
    def _log_classification(
        ticker: str,
        decision: ClassifierDecision,
        metadata_end: datetime | None,
        source_last: datetime | None,
        timeframe: str,
    ) -> None:
        """Emit one structured line per classification decision."""
        logger.debug(
            "ticker_classification",
            ticker=ticker,
            decision=decision,
            metadata_date_end=metadata_end.isoformat() if metadata_end is not None else None,
            source_last_date=source_last.isoformat() if source_last is not None else None,
            timeframe=timeframe,
        )

    def _discover_tickers(
        self, source_dir: Path, timeframe: str | None = None
    ) -> list[tuple[str, Path]]:
        """Traverse alphabetical subdirectories and discover ticker files.

        FirstRate ETF deliveries mix timeframes in one source tree, with each
        file's timeframe encoded in its name (``{TICKER}_full_{tf}_…``). When a
        ``timeframe`` spec is given, only files whose inferred timeframe matches
        it are returned, so a per-timeframe import pass never re-parses another
        timeframe's bars under the wrong ``BarType``. Files with no recognizable
        timeframe token in their name (e.g. plain ``SPY.txt``, or a Phase-1
        per-timeframe-directory layout) are always included for backward
        compatibility. ``timeframe=None`` disables filtering entirely.

        Args:
            source_dir: Root directory with single-letter subdirectories.
            timeframe: Nautilus timeframe spec to filter by, or ``None`` for no
                filtering.

        Returns:
            Sorted list of (ticker, file_path) tuples from matching .txt files.
        """
        tickers: list[tuple[str, Path]] = []
        for subdir in sorted(source_dir.iterdir()):
            if not subdir.is_dir():
                continue
            for file in sorted(subdir.iterdir()):
                if (
                    file.suffix == ".txt"
                    and file.is_file()
                    and self._matches_timeframe(file.name, timeframe)
                ):
                    tickers.append((self._extract_ticker(file), file))
        return tickers

    @staticmethod
    def _matches_timeframe(filename: str, timeframe: str | None) -> bool:
        """True if ``filename`` belongs to the requested ``timeframe``.

        A file matches when no timeframe filter is requested, when its name
        carries no recognizable timeframe token (treated as timeframe-agnostic),
        or when its inferred timeframe equals ``timeframe``.
        """
        if timeframe is None:
            return True
        inferred = _infer_timeframe(filename)
        return inferred == _UNKNOWN_TIMEFRAME or inferred == timeframe

    @staticmethod
    def _extract_ticker(file: Path) -> str:
        """Extract the ticker symbol from a FirstRate filename.

        FirstRate filenames follow ``{TICKER}_full_{timeframe}_adjsplitdiv.txt``.
        For other filename patterns, fall back to the stem.

        Args:
            file: Path to the ticker data file.

        Returns:
            The ticker symbol (e.g., "SPY" from "SPY_full_1day_adjsplitdiv.txt").
        """
        stem = file.stem
        if "_full_" in stem:
            return stem.split("_full_", 1)[0]
        return stem

    def _qualify_ticker(self, ticker: str, catalog_name: str) -> "InstrumentId | None":
        """Resolve a ticker's Nautilus identity, venue-qualified from metadata (Story 3.1).

        When the Epic-1 resolver ran and captured domain metadata for this ticker, the
        authoritative resolved ``venue`` drives the qualification: :meth:`InstrumentMapper.
        sync_qualification` writes ``catalog_instruments.nautilus_id``/``exchange`` (ADR-3)
        and returns the qualified ``InstrumentId`` — or ``None`` when the venue is
        ``VENUE_UNRESOLVED`` (``venue is None``), leaving the ticker unqualified (AC3).

        When no resolver is injected (the Phase-1 stocks path / FMP unconfigured) or a
        provider fault left nothing captured, this falls back to the existing DB identity
        lookup (:meth:`InstrumentMapper.resolve_instrument_id`) — unchanged behavior (AC4).

        Args:
            ticker: Trading symbol.
            catalog_name: Catalog scoping the identity row.

        Returns:
            The (venue-qualified) ``InstrumentId``, or ``None`` when the venue is unresolved.
        """
        metadata = self._resolved_metadata.get(ticker)
        if self._metadata_resolver is None or metadata is None:
            return self._instrument_mapper.resolve_instrument_id(ticker, catalog_name)
        # Qualify at most once per ticker per run (see _qualified_ids).
        if ticker in self._qualified_ids:
            return self._qualified_ids[ticker]
        qualified = self._instrument_mapper.sync_qualification(ticker, catalog_name, metadata.venue)
        if qualified is None and metadata.venue:
            # The venue WAS resolved, yet the sync found no catalog_instruments
            # row — the ticker is absent from company_profiles, not venue-
            # unresolved. Do not mislabel it as unqualified/deferred: fall back
            # to resolve_instrument_id so the missing profile fails loudly
            # (InstrumentMappingError), exactly as on the no-resolver path.
            return self._instrument_mapper.resolve_instrument_id(ticker, catalog_name)
        self._qualified_ids[ticker] = qualified
        return qualified

    def _resolve_metadata(self, ticker: str) -> None:
        """Resolve a parsed ticker's instrument metadata cache-first (Story 2.4).

        Delegates to the injected Epic-1 :class:`InstrumentMetadataService`,
        which is cache-first (only a ``RESOLVED`` row short-circuits the
        provider) and self-upserts into ``instrument_metadata``. A no-op when no
        resolver is injected (the Phase-1 stocks path).

        The single ``resolve()`` does not isolate provider faults the way
        ``resolve_batch`` does, so the call is wrapped here: a metadata-
        resolution failure is logged and swallowed and must never flip a
        verified bar import to ``failed``.

        Args:
            ticker: Trading symbol whose metadata should be resolved.
        """
        if self._metadata_resolver is None:
            return
        if ticker in self._resolved_tickers:
            return
        # Mark attempted before the call so a transient fault is not retried on
        # every subsequent timeframe pass within the same run.
        self._resolved_tickers.add(ticker)
        try:
            # Capture the domain result (Story 2.7 AC2) so the end-of-run summary
            # can aggregate it into a ResolutionSummary. Only successful
            # resolutions are recorded; a fault records nothing.
            self._resolved_metadata[ticker] = self._metadata_resolver.resolve(ticker)
        except Exception as e:  # noqa: BLE001 — isolate metadata faults from bars
            logger.warning("metadata_resolution_failed", ticker=ticker, error=str(e))

    def _upsert_metadata(
        self,
        ticker: str,
        catalog_name: str,
        tally: SeriesTally,
        timeframe: str = "1-DAY-LAST",
    ) -> bool:
        """Upsert catalog instrument metadata after verified import.

        Args:
            ticker: Trading symbol.
            catalog_name: Catalog name.
            tally: What the verified streamed write produced (count, first and last bar).
            timeframe: Timeframe spec to determine which bar_count field.

        Returns:
            True if metadata was upserted, False if no instrument record found.
        """
        existing = self._metadata_service.get_instrument_sync(catalog_name, ticker)
        if existing is None:
            logger.error(
                "metadata_upsert_skipped",
                ticker=ticker,
                reason="No instrument record found — company profiles not loaded?",
            )
            return False

        # This timeframe's own first bar, last bar and count. The shared start is the
        # earliest first bar, not the first bar of whichever timeframe happened to import
        # last; the per-timeframe end (not the shared one) drives the skip decision (see
        # _classify_ticker), and the shared end stays this timeframe's end for display.
        record_timeframe(existing, timeframe, tally)
        assert tally.last_ns is not None
        existing.date_range_end = from_ns(tally.last_ns)

        self._metadata_service.upsert_instrument_sync(existing)
        logger.debug(
            "metadata_upserted",
            ticker=ticker,
            bar_count=tally.count,
            field=_bar_count_field_for_timeframe(timeframe),
        )
        return True
