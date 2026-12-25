"""
Unified backtest request model.

This module provides a single model representing all inputs needed to execute
a backtest, regardless of whether parameters come from CLI arguments or YAML config.
"""

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, get_args

import structlog
from pydantic import BaseModel, Field, field_validator, model_validator

logger = structlog.get_logger(__name__)

#: Seed of the fill model's random draws when a request names none.
DEFAULT_FILL_SEED = 42

#: How the venue fills a run's orders (``src/core/fill_model.py`` builds each one). A research
#: study stores its own, so a new value also needs a migration widening that table's check.
FillModelKind = Literal["default", "gap_aware"]
FILL_MODELS: tuple[str, ...] = get_args(FillModelKind)
#: What a request, stored spec or run snapshot that names none means.
DEFAULT_FILL_MODEL: FillModelKind = "default"


def _resolve_instrument_id(symbol: str) -> str:
    """Resolve a bare symbol to a full instrument ID using the catalog.

    Checks the catalog availability cache for an existing entry matching
    the symbol (e.g., finds "GDX.ARCA" when given "GDX"). Falls back to
    "{symbol}.NASDAQ" if no match is found.

    Args:
        symbol: Uppercase trading symbol (e.g., "GDX", "AAPL")

    Returns:
        Full instrument ID (e.g., "GDX.ARCA" or "AAPL.NASDAQ")
    """
    try:
        from src.services.data_catalog import DataCatalogService

        catalog = DataCatalogService()
        prefix = f"{symbol}."
        for key in catalog.availability_cache:
            # Cache keys are "{instrument_id}_{bar_type_spec}"
            instrument_part = key.rsplit("_", 1)[0]
            if instrument_part.startswith(prefix):
                resolved = instrument_part
                logger.info(
                    "instrument_id_resolved_from_catalog",
                    symbol=symbol,
                    resolved=resolved,
                )
                return resolved
    except Exception:
        logger.debug("catalog_lookup_skipped", symbol=symbol, reason="catalog unavailable")

    # Default: assume NASDAQ (IBKR will resolve to the correct exchange)
    return f"{symbol}.NASDAQ"


class BacktestRequest(BaseModel):
    """
    Unified request model for backtest execution.

    This model can be constructed from CLI arguments or YAML configuration files,
    providing a consistent interface for the BacktestOrchestrator.

    Attributes:
        strategy_type: Strategy identifier (e.g., "sma_crossover", "apolo_rsi")
        strategy_path: Module path for strategy class (e.g., "src.core.strategies:SMA")
        config_path: Module path for config class (e.g., "src.core.strategies:SMAConfig")
        strategy_config: Strategy-specific parameters as a dictionary
        symbol: Trading symbol (e.g., "AAPL")
        instrument_id: Full instrument identifier (e.g., "AAPL.NASDAQ")
        start_date: Backtest start date (UTC)
        end_date: Backtest end date (UTC)
        bar_type: Bar specification (e.g., "1-DAY-LAST")
        persist: Whether to persist results to database
        config_file_path: Source config file path (for tracking)
        starting_balance: Initial account balance
        fill_seed: Seed of the fill model's random draws; part of what defines the run
    """

    strategy_type: str = Field(..., min_length=1, description="Strategy identifier")
    strategy_path: str = Field(..., min_length=1, description="Module path to strategy class")
    config_path: str | None = Field(default=None, description="Module path to config class")
    strategy_config: dict[str, Any] = Field(
        default_factory=dict, description="Strategy-specific parameters"
    )
    symbol: str = Field(..., min_length=1, description="Trading symbol")
    instrument_id: str = Field(..., min_length=1, description="Full instrument identifier")
    start_date: datetime = Field(..., description="Backtest start date")
    end_date: datetime = Field(..., description="Backtest end date")
    bar_type: str = Field(..., min_length=1, description="Bar type specification")

    fill_seed: int = DEFAULT_FILL_SEED
    # Cost stress (research MCP phase 4): every commission term scaled by this. 1 is the
    # broker's schedule; 2 is "profitable at twice the costs". Part of the run's identity
    # only when it is not 1, so every earlier config hash still names the same run.
    cost_multiplier: float = Field(default=1.0, ge=0, description="Commission scale factor")
    # The venue's fill model (a config's ``backtest.fill_model``; gap_aware = next-bar exits).
    # Like cost_multiplier, part of the run's identity only when it is not the default.
    fill_model: FillModelKind = DEFAULT_FILL_MODEL
    # FX only (``backtest run --spread-pips``): replaces the pair's modelled spread (design D7).
    # Part of the run's identity only when set.
    fx_spread_pips: Decimal | None = Field(default=None, ge=0, description="FX spread override")
    # Crypto only (``backtest run --fee-tier``): the Kraken Pro spot tier every fill is charged
    # at (decision C21); None charges the spec's default tier. Part of the identity only when set.
    crypto_fee_tier: int | None = Field(default=None, ge=1, description="Crypto fee tier")
    # Crypto only (``--spread-bps``, M5): replaces the coin's modelled spread; identity if set.
    crypto_spread_bps: Decimal | None = Field(default=None, ge=0, description="Crypto spread")
    # Random-entry baseline (``src/core/baselines/``): iterations (0 = off), its seed and an
    # optional holdout split. They size the comparison, not the run: never in the config hash.
    baseline_iterations: int = Field(default=1000, ge=0, description="Baseline iterations")
    baseline_seed: int = Field(default=0, ge=0, description="Baseline seed (numpy SeedSequence)")
    holdout_start: date | None = None

    # Execution options
    persist: bool = Field(default=True, description="Persist results to database")
    config_file_path: str | None = Field(default=None, description="Source config file path")
    data_source: str = Field(
        default="catalog", description="Data source: catalog, ibkr, kraken, mock"
    )
    catalog_name: str | None = Field(
        default=None,
        max_length=64,
        description="Named FirstRate catalog to target (e.g., 'e2e-test'). "
        "When set, the loader resolves bars from the named catalog instead "
        "of the default NAUTILUS_PATH catalog.",
    )

    @field_validator("data_source")
    @classmethod
    def validate_data_source(cls, v: str) -> str:
        """Validate data_source against allowed values."""
        allowed = {"catalog", "ibkr", "kraken", "mock"}
        if v not in allowed:
            raise ValueError(f"Invalid data_source '{v}'. Allowed: {', '.join(sorted(allowed))}")
        return v

    @field_validator("catalog_name", mode="before")
    @classmethod
    def validate_catalog_name(cls, v: str | None) -> str | None:
        """Normalize and validate catalog_name.

        Rejects whitespace-only strings, path traversal sequences, and any
        character outside ``[A-Za-z0-9_-]``. Treats empty/whitespace as None
        so callers don't need to pre-normalize form input.
        """
        import re

        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError(f"catalog_name must be a string, got {type(v).__name__}")
        stripped = v.strip()
        if not stripped:
            return None
        if not re.fullmatch(r"[A-Za-z0-9_-]+", stripped):
            raise ValueError(
                f"Invalid catalog_name '{v}'. Allowed: letters, digits, underscore, hyphen."
            )
        return stripped

    # Account settings
    starting_balance: Decimal = Field(
        default=Decimal("1000000"), ge=0, description="Initial account balance"
    )

    model_config = {"arbitrary_types_allowed": True}

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def ensure_timezone_aware(cls, v: datetime) -> datetime:
        """Ensure dates are timezone-aware (UTC)."""
        if isinstance(v, datetime) and v.tzinfo is None:
            return v.replace(tzinfo=timezone.utc)
        return v

    @model_validator(mode="after")
    def validate_date_range(self) -> "BacktestRequest":
        """Validate that start_date is before end_date."""
        if self.start_date >= self.end_date:
            raise ValueError("start_date must be before end_date")
        return self

    @model_validator(mode="after")
    def validate_catalog_name_data_source(self) -> "BacktestRequest":
        """Reject `catalog_name` when `data_source` is not 'catalog'.

        Without this guard, a request with ``data_source='kraken'`` and
        ``catalog_name='e2e-test'`` silently bypasses Kraken and routes through
        the named-catalog loader (because `load_backtest_data` branches on
        `catalog_name` first).
        """
        if self.catalog_name and self.data_source != "catalog":
            raise ValueError(
                f"catalog_name='{self.catalog_name}' is only valid when "
                f"data_source='catalog' (got '{self.data_source}')."
            )
        return self

    @classmethod
    def from_yaml_config(
        cls,
        yaml_data: dict[str, Any],
        persist: bool = True,
        config_file_path: str | None = None,
        data_source: str = "catalog",
    ) -> "BacktestRequest":
        """
        Build BacktestRequest from loaded YAML configuration.

        Args:
            yaml_data: Parsed YAML configuration dictionary
            persist: Whether to persist results to database
            config_file_path: Path to the source config file
            data_source: Data source used (catalog, ibkr, kraken, mock)

        Returns:
            BacktestRequest instance

        Raises:
            ValueError: If required fields are missing or invalid
        """
        # Extract required fields
        strategy_path = yaml_data.get("strategy_path")
        config_path = yaml_data.get("config_path")
        config_section = yaml_data.get("config", {})

        if not strategy_path or not config_path:
            raise ValueError("YAML must contain 'strategy_path' and 'config_path'")

        # Extract strategy type from strategy_path (e.g., "src.core.strategies.apolo_rsi:ApoloRSI")
        strategy_type = strategy_path.split(":")[-1].lower() if ":" in strategy_path else "unknown"

        # Extract instrument_id from config
        instrument_id = config_section.get("instrument_id")
        if not instrument_id:
            raise ValueError("config section must contain 'instrument_id'")
        instrument_id_str = str(instrument_id)

        # Extract symbol from instrument_id (e.g., "AAPL.NASDAQ" -> "AAPL")
        symbol = instrument_id_str.split(".")[0]

        # Extract bar_type from config
        bar_type = config_section.get("bar_type")
        if not bar_type:
            raise ValueError("config section must contain 'bar_type'")
        bar_type_str = str(bar_type)

        # Parse bar_type to get spec (e.g., "AMD.NASDAQ-1-DAY-LAST-EXTERNAL" -> "1-DAY-LAST")
        parts = bar_type_str.split("-")
        if len(parts) >= 4:
            bar_type_spec = f"{parts[1]}-{parts[2]}-{parts[3]}"
        else:
            bar_type_spec = "1-DAY-LAST"

        # Extract dates from backtest section (optional)
        backtest_section = yaml_data.get("backtest", {})
        start_date_str = backtest_section.get("start_date")
        end_date_str = backtest_section.get("end_date")

        # Parse dates or use defaults
        if start_date_str:
            start_date = datetime.fromisoformat(start_date_str).replace(tzinfo=timezone.utc)
        else:
            raise ValueError("backtest section must contain 'start_date'")

        if end_date_str:
            end_date = datetime.fromisoformat(end_date_str).replace(tzinfo=timezone.utc)
        else:
            raise ValueError("backtest section must contain 'end_date'")

        # Extract starting balance
        initial_capital = backtest_section.get("initial_capital", 1000000)

        # Build strategy_config (excluding already extracted fields)
        excluded_keys = {"instrument_id", "bar_type"}
        strategy_config = {k: v for k, v in config_section.items() if k not in excluded_keys}

        return cls(
            strategy_type=strategy_type,
            strategy_path=strategy_path,
            config_path=config_path,
            strategy_config=strategy_config,
            symbol=symbol,
            instrument_id=instrument_id_str,
            start_date=start_date,
            end_date=end_date,
            bar_type=bar_type_spec,
            persist=persist,
            config_file_path=config_file_path,
            starting_balance=Decimal(str(initial_capital)),
            data_source=data_source,
            fill_model=backtest_section.get("fill_model", "default"),
        )

    @classmethod
    def from_yaml_file(
        cls,
        config_file: str | Path,
        persist: bool = True,
    ) -> "BacktestRequest":
        """
        Load BacktestRequest from a YAML configuration file.

        Args:
            config_file: Path to YAML configuration file
            persist: Whether to persist results to database

        Returns:
            BacktestRequest instance

        Raises:
            FileNotFoundError: If config file doesn't exist
            ValueError: If config is invalid
        """
        import yaml

        config_path = Path(config_file)
        if not config_path.exists():
            raise FileNotFoundError(f"Configuration file not found: {config_file}")

        with open(config_path, "r") as f:
            yaml_data = yaml.safe_load(f)

        return cls.from_yaml_config(
            yaml_data=yaml_data,
            persist=persist,
            config_file_path=str(config_path.absolute()),
        )

    @classmethod
    def from_cli_args(
        cls,
        strategy: str,
        symbol: str,
        start: datetime,
        end: datetime,
        bar_type_spec: str = "1-DAY-LAST",
        persist: bool = True,
        starting_balance: Decimal = Decimal("1000000"),
        data_source: str = "catalog",
        catalog_name: str | None = None,
        **strategy_params: Any,
    ) -> "BacktestRequest":
        """
        Build BacktestRequest from CLI arguments.

        Args:
            strategy: Strategy name/identifier (e.g., "sma_crossover", "apolo_rsi")
            symbol: Trading symbol (e.g., "AAPL")
            start: Backtest start date
            end: Backtest end date
            bar_type_spec: Bar type specification (e.g., "1-DAY-LAST")
            persist: Whether to persist results to database
            starting_balance: Initial account balance
            data_source: Data source (catalog, ibkr, kraken, mock)
            catalog_name: Named FirstRate catalog (overrides default catalog lookup)
            **strategy_params: Strategy-specific parameters

        Returns:
            BacktestRequest instance
        """
        from src.core.strategy_registry import StrategyRegistry

        # Normalize a date-only end (midnight UTC) to end-of-day so the final
        # trading day is inclusive. The web UI already passes an explicit
        # end-of-day datetime; the CLI parses `--end 2024-12-31` to midnight and
        # never bumps it, which silently excluded every bar on the last day.
        # Centralizing here keeps both callers' windows identical.
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if (end.hour, end.minute, end.second, end.microsecond) == (0, 0, 0, 0):
            end = end.replace(hour=23, minute=59, second=59, microsecond=999999)

        # Ensure strategies are discovered
        StrategyRegistry.discover()

        # Resolve strategy to get paths
        strategy_def = StrategyRegistry.get(strategy)
        if not strategy_def:
            raise ValueError(f"Unknown strategy: {strategy}")

        # Build instrument_id from symbol.
        # Named-catalog path wins over dotted-symbol detection: callers like
        # `--symbol BRK.B --catalog e2e-test` must route through the DB-backed
        # loader, not be interpreted as an already-venue-qualified id.
        if catalog_name:
            # DB-authoritative nautilus_id is resolved at load time via
            # MetadataService; the `.NAMED_CATALOG` suffix is a placeholder the
            # loader strips. Do NOT touch the default-catalog availability cache.
            instrument_id = f"{symbol.upper()}.NAMED_CATALOG"
        elif "." in symbol:
            instrument_id = symbol.upper()
        elif data_source == "kraken":
            instrument_id = f"{symbol.upper()}.KRAKEN"
        else:
            # Try to resolve the exchange from the catalog's availability
            # cache (e.g., GDX may be stored as GDX.ARCA, not GDX.NASDAQ)
            instrument_id = _resolve_instrument_id(symbol.upper())

        return cls(
            strategy_type=strategy,
            strategy_path=strategy_def.strategy_path,
            config_path=strategy_def.config_path,
            strategy_config=strategy_params,
            symbol=symbol.upper(),
            instrument_id=instrument_id,
            start_date=start,
            end_date=end,
            bar_type=bar_type_spec,
            persist=persist,
            config_file_path=None,
            starting_balance=starting_balance,
            data_source=data_source,
            catalog_name=catalog_name,
        )

    def to_config_snapshot(self) -> dict[str, Any]:
        """
        Convert request to a config snapshot for database storage.

        Returns:
            Dictionary suitable for JSONB storage in backtest_runs.config_snapshot
        """
        return {
            "strategy_type": self.strategy_type,
            "strategy_path": self.strategy_path,
            "config_path": self.config_path,
            "strategy_config": self.strategy_config,
            "symbol": self.symbol,
            "instrument_id": self.instrument_id,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "bar_type": self.bar_type,
            "config_file_path": self.config_file_path,
            "starting_balance": str(self.starting_balance),
            "data_source": self.data_source,
            "catalog_name": self.catalog_name,
        }

    def to_persistence_data_source(self) -> str:
        """Return the data_source string for persistence (`backtest_runs.data_source`).

        Named-catalog runs are persisted as ``"catalog:<name>"`` so the UI and
        downstream queries can distinguish them from the default NAUTILUS_PATH
        catalog and from IBKR / Kraken / mock sources.
        """
        if self.catalog_name:
            return f"catalog:{self.catalog_name}"
        return self.data_source
