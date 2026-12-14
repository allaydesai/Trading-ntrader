"""``backtest run``'s random-entry baseline flags, folded into one ``baseline`` parameter.

``--baseline-iterations N`` (N >= 1, default 1000), ``--no-baseline``, ``--baseline-seed S``
and ``--holdout-start DATE``. They size the comparison, not the run: the config hash never
includes them. A separate decorator keeps ``run_backtest`` (over its size cap, recorded in
``test_size_caps.py``) from growing by four parameters.
"""

from __future__ import annotations

import functools
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable

import click

from src.core.baselines.random_entry import DEFAULT_ITERATIONS
from src.models.backtest_request import BacktestRequest


@dataclass(frozen=True)
class BaselineOptions:
    """The baseline settings a run asked for (``iterations`` 0 = off)."""

    iterations: int = DEFAULT_ITERATIONS
    seed: int = 0
    holdout_start: date | None = None


def _at_least_one(_ctx: click.Context, _param: click.Parameter, value: int | None) -> int | None:
    if value is not None and value < 1:
        raise click.BadParameter("must be at least 1; use --no-baseline to turn the baseline off")
    return value


_OPTIONS = (
    click.option(
        "--baseline-iterations",
        type=int,
        default=None,
        callback=_at_least_one,
        help=f"Random-entry baseline iterations per variant (default: {DEFAULT_ITERATIONS}).",
    ),
    click.option(
        "--no-baseline",
        is_flag=True,
        default=False,
        help="Skip the random-entry baseline (nothing computed, shown or stored).",
    ),
    click.option(
        "--baseline-seed",
        type=click.IntRange(min=0),
        default=0,
        help="Baseline seed, 0 or more (default: 0).",
    ),
    click.option(
        "--holdout-start",
        type=click.DateTime(formats=["%Y-%m-%d"]),
        default=None,
        help="Report the baseline separately before (in-sample) and from (out-of-sample) "
        "this date; it must fall inside the run's window.",
    ),
)


def baseline_options(command: Callable[..., Any]) -> Callable[..., Any]:
    """Add the four flags and pass them on as one ``baseline: BaselineOptions`` argument."""

    @functools.wraps(command)
    def wrapper(
        *args: Any,
        baseline_iterations: int | None,
        no_baseline: bool,
        baseline_seed: int,
        holdout_start: Any,
        **kwargs: Any,
    ) -> Any:
        iterations = 0 if no_baseline else (baseline_iterations or DEFAULT_ITERATIONS)
        holdout = holdout_start.date() if holdout_start is not None else None
        kwargs["baseline"] = BaselineOptions(iterations, baseline_seed, holdout)
        return command(*args, **kwargs)

    for option in reversed(_OPTIONS):
        wrapper = option(wrapper)
    return wrapper


def with_baseline(request: BacktestRequest, options: BaselineOptions) -> BacktestRequest:
    """``request``, now carrying the baseline settings.

    Raises:
        click.UsageError: The holdout start is not strictly inside the run's window (exit 2).
    """
    holdout = options.holdout_start
    if holdout is not None:
        start, end = request.start_date.date(), request.end_date.date()
        if not start < holdout < end:
            raise click.UsageError(
                f"--holdout-start {holdout} must fall strictly inside the run's window "
                f"({start} to {end})"
            )
    # Set on the request the resolver just built (nothing else holds it yet).
    request.baseline_iterations = options.iterations
    request.baseline_seed = options.seed
    request.holdout_start = holdout
    return request
