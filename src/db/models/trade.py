"""
SQLAlchemy ORM model for individual trade tracking.

This module defines the database schema for persisting individual trade
executions from Nautilus Trader backtests.
"""

from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from src.db.models.backtest import BacktestRun

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.db.base import Base


class Trade(Base):
    """
    Individual trade execution record.

    Represents a single completed trade execution with entry/exit details,
    costs, and realized profit/loss. Sourced from Nautilus Trader FillReport
    objects after backtest completion.

    Attributes:
        id: Internal database primary key
        backtest_run_id: Foreign key to backtest_runs table (nullable — a
            session-owned trade has none until the session is sealed)
        session_id: Foreign key to trading_sessions.id (nullable — a
            backtest-owned trade has none)
        instrument_id: Trading symbol (e.g., "AAPL", "EURUSD")
        trade_id: Nautilus Trader trade ID
        venue_order_id: Exchange-assigned order ID
        client_order_id: Client-side order ID (optional)
        strategy_id: Nautilus strategy ID that owned the position (nullable —
            rows written before MCP phase 5b have none)
        order_side: Order direction ('BUY' or 'SELL')
        quantity: Number of units traded
        entry_price: Price at which position was opened
        exit_price: Price at which position was closed
        commission_amount: Commission paid for the trade
        commission_currency: Currency of commission
        fees_amount: Additional fees (exchange, regulatory)
        profit_loss: Realized P&L in base currency (calculated)
        profit_pct: P&L as percentage of entry value (calculated)
        trade_metadata: Per-trade strategy metadata (JSON object), SQL NULL when absent
        holding_period_seconds: Time between entry and exit (calculated)
        entry_timestamp: When trade was entered (UTC)
        exit_timestamp: When trade was exited (UTC)
        created_at: Record creation time (UTC)
        backtest_run: Associated backtest run relationship

    Example:
        >>> trade = Trade(
        ...     backtest_run_id=1,
        ...     instrument_id="AAPL",
        ...     trade_id="trade-123",
        ...     venue_order_id="order-456",
        ...     order_side="BUY",
        ...     quantity=Decimal("100"),
        ...     entry_price=Decimal("150.00"),
        ...     exit_price=Decimal("160.00"),
        ...     entry_timestamp=datetime(2025, 1, 1, 10, 0, 0, tzinfo=timezone.utc),
        ...     exit_timestamp=datetime(2025, 1, 1, 11, 0, 0, tzinfo=timezone.utc)
        ... )
    """

    __tablename__ = "trades"

    # Primary key
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    # Foreign key to backtest_runs — nullable since Story 2.2: a session-owned
    # trade has no backtest run until the session is sealed (Epic 5).
    backtest_run_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("backtest_runs.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    # Foreign key to trading_sessions.id (BigInteger), NOT trading_sessions.session_id
    # (UUID) — mirrors backtest_run_id -> backtest_runs.id and is half the width on
    # this table's largest column. No ondelete: nothing deletes a session this phase,
    # and a cascade would let a session delete destroy trade history that is the
    # system of record; Postgres' default NO ACTION refuses the delete instead.
    session_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("trading_sessions.id"),
        nullable=True,
        index=True,
    )

    # Nautilus Trader identifiers
    instrument_id: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    trade_id: Mapped[str] = mapped_column(String(100), nullable=False)
    venue_order_id: Mapped[str] = mapped_column(String(100), nullable=False)
    client_order_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # MCP phase 5b: the Nautilus StrategyId that owned the position, so a run
    # holding more than one strategy can be attributed per sleeve. Nullable:
    # rows written before it have no recorded owner, and none is invented.
    strategy_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    # Trade details
    order_side: Mapped[str] = mapped_column(String(10), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(20, 8), nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(Numeric(20, 8), nullable=False)
    exit_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 8), nullable=True)

    # Costs
    commission_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 8), nullable=True)
    commission_currency: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    fees_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 8), nullable=True)

    # Calculated fields
    profit_loss: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 8), nullable=True)
    profit_pct: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 4), nullable=True)
    holding_period_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Per-trade strategy metadata (openspec change ``add-trade-metadata``). SQL NULL when a
    # strategy gave none (``none_as_null``: a Python None is NULL, not JSON ``null``); ``{}``
    # is a stored empty object. Backtest saves only; the live recorder never sets it. Not on
    # ``TradeBase``/``TradeCreate``, so the REST trade models keep their shape.
    # ``deferred``: a run's trades are eager-loaded by many reads (``BacktestRun.trades`` is
    # ``selectin``) that never use the field, and an annotation can be 16 KiB. The reads that
    # want it (``get_trades``, the run export) ask with ``undefer`` or select the column.
    trade_metadata: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSONB(none_as_null=True), nullable=True, deferred=True
    )

    # Timestamps (UTC with timezone)
    entry_timestamp: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, index=True
    )
    exit_timestamp: Mapped[Optional[datetime]] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
        default=lambda: datetime.now(timezone.utc),
    )

    # Relationships
    backtest_run: Mapped[Optional["BacktestRun"]] = relationship(
        "BacktestRun", back_populates="trades"
    )

    # Table constraints
    __table_args__ = (
        CheckConstraint("quantity > 0", name="positive_quantity"),
        CheckConstraint("entry_price > 0", name="positive_entry_price"),
        CheckConstraint("exit_price IS NULL OR exit_price > 0", name="positive_exit_price"),
        CheckConstraint(
            "backtest_run_id IS NOT NULL OR session_id IS NOT NULL", name="chk_trades_owner"
        ),
        Index("idx_trades_backtest_time", "backtest_run_id", "entry_timestamp"),
        # Story 3.6: idempotent trade writes need no new column.
        # `RecordedTrade.trade_key` (`live_trade_recorder.py`) is already this
        # row's `(trade_id, client_order_id)` pair. Postgres treats NULL as
        # distinct in a unique index, so backtest-owned rows (`session_id`
        # NULL) never collide with each other or with a session's rows
        # (measured, Task 1.2).
        Index(
            "uq_trades_session_trade_key",
            "session_id",
            "trade_id",
            "client_order_id",
            unique=True,
        ),
    )

    def __repr__(self) -> str:
        """Return string representation of Trade."""
        return (
            f"<Trade(id={self.id}, instrument={self.instrument_id}, "
            f"side={self.order_side}, pnl={self.profit_loss})>"
        )
