"""File a stored regime report in the vault: ``<slug>.regime.json`` and ``<slug>.regime.md``.

The files are written from the stored ``regime_reports`` row, never recomputed, so they
carry the versions, builds and ``labels_hash`` the reading used. A ground-truth report's
files carry ``hindsight: true`` and the stamp ``"hindsight, not tradeable"`` at the top.
Writes go only to the folders in ``NTRADER_MCP_EXPORT_FOLDERS`` (``vault_directory``).
A filter test (``kind = filter_test``, phase 6) is filed the same way with its own note.
"""

import json
import os
from pathlib import Path
from typing import Any
from uuid import UUID

from src.core.regimes.verdicts import MODES, verdict_key
from src.db.repositories.regime_repository_sync import SyncRegimeReportRepository
from src.db.session_sync import get_sync_session
from src.mcp_server.analysis.regime_filter import render_filter_markdown
from src.mcp_server.errors import ToolFailure
from src.mcp_server.export import refuse_existing, vault_directory
from src.mcp_server.settings import McpSettings

_DAILY = (
    ("bucket", "Bucket"), ("days", "Days"), ("time_share", "Time"), ("pnl", "P&L"),
    ("pnl_share", "P&L share"), ("ann_return", "Ann. ret"), ("ann_volatility", "Ann. vol"),
    ("sharpe", "Sharpe"), ("worst_day", "Worst day"), ("ci_low", "90% CI low"),
    ("ci_high", "90% CI high"), ("exposure", "Exposure"), ("benchmark_ann_return", "Bench"),
    ("drift_return", "Drift"), ("trades_entered", "Trades in"), ("insufficient", "Insufficient"),
)  # fmt: skip
#: Only a position-scaled report (``drift_scaling: "position"``) shows the weight column.
_SCALED = tuple(
    column
    for key, title in _DAILY
    for column in (
        [("mean_position_weight", "Pos. weight"), (key, title)]
        if key == "trades_entered"
        else [(key, title)]
    )
)
_DIFFERENCES = (
    ("pair", "Difference"), ("point", "Mean daily"), ("low", "90% CI low"),
    ("high", "90% CI high"), ("excludes_zero", "Excludes 0"),
)  # fmt: skip
_TRADES = (
    ("bucket", "Bucket"), ("trades", "Trades"), ("win_rate", "Win rate"),
    ("avg_win", "Avg win"), ("avg_loss", "Avg loss"), ("expectancy", "Expectancy"),
    ("profit_factor", "PF"),
)  # fmt: skip
#: Version 3 (phase 4) trade rows also carry the expectancy interval.
_TRADES_V3 = (
    *_TRADES, ("expectancy_ci_low", "Exp. 90% low"), ("expectancy_ci_high", "Exp. 90% high"),
    ("insufficient", "Insufficient"),
)  # fmt: skip


def _cell(value: Any) -> str:
    if value is None:
        return "–"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:,.6g}" if abs(value) < 1000 else f"{value:,.2f}"
    return str(value)


def _table(rows: list[dict[str, Any]], columns: tuple[tuple[str, str], ...]) -> list[str]:
    lines = ["| " + " | ".join(title for _, title in columns) + " |"]
    lines.append("|" + "---|" * len(columns))
    lines += ["| " + " | ".join(_cell(r.get(k)) for k, _ in columns) + " |" for r in rows]
    return lines


def _family_lines(name: str, family: dict[str, Any], scaled: bool = False) -> list[str]:
    outcome = family["outcome"]
    title = f"#### {name}" + (f" (scale: {family['scale']})" if "scale" in family else "")
    if family.get("exploratory"):
        title += ", exploratory, not in the stop rule (design.md Q16)"
    lines = [title, "", f"Outcome: **{outcome['outcome']}** ({outcome['sufficient']} sufficient)"]
    columns = _SCALED if scaled else _DAILY
    lines += ["", *_table([*family["rows"], family["unlabelled"], family["total"]], columns), ""]
    differences = [{**d, "pair": f"{d['a']} − {d['b']}"} for d in family["differences"]]
    lines += ["Differences:", "", *_table(differences, _DIFFERENCES), ""]
    view = family["trades"]
    trades = _TRADES_V3 if "reconciliation" in view else _TRADES
    lines += [f"Trades (closed {view['closed_trades']}, open {view['open_trades']}):", ""]
    lines += [*_table([*view["rows"], view["unlabelled"]], trades), ""]
    if "reconciliation" in view:
        check = view["reconciliation"]
        lines += [
            f"Trades reconcile: **{_cell(check['reconciles'])}** (closed {check['closed_sum']}"
            f", total_trades {_cell(check['total_trades'])}, open {check['open_trades']}, "
            f"trade rows {check['trade_rows']})",
            "",
        ]
    if "alignment" in family:
        aligned = [{**r, "bucket": r["group"]} for r in family["alignment"]]
        lines += ["Alignment:", "", *_table(aligned, trades), ""]
    return lines


def _codes(reading: dict[str, Any]) -> str:
    return ", ".join(verdict_key(c) for c in reading["codes"]) or "none"


def _verdict_lines(run: dict[str, Any]) -> list[str]:
    """Version 3: the fixed verdicts, raw and Holm, the leads, the panel, the comparison."""
    verdicts = run["verdicts"]
    lines = [f"### Verdicts (raw / Holm, family-wise alpha {verdicts['alpha']:g})", ""]
    rows = [
        {"family": name, "raw_outcome": r["raw"]["outcome"], "holm_outcome": r["holm"]["outcome"],
         "raw": _codes(r["raw"]), "holm": _codes(r["holm"])}
        for name, r in verdicts["families"].items()
    ]  # fmt: skip
    columns = (("family", "Family"), ("raw_outcome", "Outcome raw"),
               ("holm_outcome", "Outcome Holm"), ("raw", "Verdicts raw"),
               ("holm", "Verdicts Holm"))  # fmt: skip
    lines += [*_table(rows, columns), ""]
    if "stop_rule" in verdicts:
        lines += [f"Stop rule, Holm: **{verdicts['stop_rule']['holm']['verdict']}** (raw "
                  f"{verdicts['stop_rule']['raw']['verdict']})", ""]  # fmt: skip
    comparator = verdicts["drift_comparator"]
    weight = comparator["mean_position_weight"]
    lines += [
        f"Drift comparator (Q15): mean position weight {_cell(weight)}"
        + (f" (unavailable: {comparator['unavailable']})" if weight is None else ""),
        "",
    ]
    leads = [f"- {lead['family']}: {_lead(lead)}" for lead in verdicts["leads"]]
    lines += ["Leads (exploratory, never counted):", "", *(leads or ["- none"]), ""]
    if "panel" in run:
        lines += _panel_lines(run["panel"])
    if "comparison" in run:
        found = run["comparison"]
        lines += [f"Ground truth vs detectors: raw **{found['raw']['conclusion']}**, Holm "
                  f"**{found['holm']['conclusion']}** (strongest scale "
                  f"{found['raw']['strongest_scale']})", ""]  # fmt: skip
    return lines


def _lead(lead: dict[str, Any]) -> str:
    if "pair" in lead:
        bounds = f"[{_cell(lead['low'])}, {_cell(lead['high'])}]"
        return f"{lead['pair']} mean daily {_cell(lead['point'])} {bounds}"
    return f"{lead['outcome']} (scale {lead.get('scale')})"


def _panel_lines(panel: dict[str, Any]) -> list[str]:
    rows = [
        {"definition": r["definition"], "raw": ", ".join(r["raw"]["verdicts"]) if r["raw"] else "–",
         "holm": ", ".join(r["holm"]["verdicts"]) if r["holm"] else "–"}
        for r in panel["rows"]
    ]  # fmt: skip
    lines = ["### Panel (one row per trend definition)", ""]
    lines += [*_table(rows, (("definition", "Definition"), ("raw", "Raw"), ("holm", "Holm"))), ""]
    for mode in ("raw", "holm"):
        held = [a for a in panel["across"][mode] if a["code"] == "holds_across_definitions"]
        of = panel["definitions"]
        named = ", ".join(f"{a['verdict']} ({a['count']}/{of})" for a in held) or "none"
        lines += [f"- {mode}: holds_across_definitions: {named}; every other verdict is "
                  "definition_dependent"]  # fmt: skip
    return lines + [""]


def _stop_rule_line(rule: dict[str, Any]) -> str:
    def named(key: str) -> str:
        return ", ".join(rule.get(key, [])) or "none"

    leads = ", ".join(f"{n} {r['outcome']}" for n, r in rule["exploratory"].items()) or "none"
    return (
        f"Stop rule (Q16): **{rule['verdict']}** (strong_dependence in: "
        f"{named('dependent_families')}; insufficient_evidence in: "
        f"{named('insufficient_families')}; missing: {named('missing_families')}; "
        f"exploratory, not counted: {leads})"
    )


def render_markdown(report: dict[str, Any]) -> str:
    """The stored report as a vault note."""
    lines = []
    if report.get("hindsight"):
        lines += [f"> **{report['stamp']}** (hindsight: true)", ""]
    lines += [
        f"# Regime profile {report['report_id']}",
        "",
        f"- label set: `{report['label_set']}`, lag_days {report['lag_days']}",
        f"- reference: {report['reference']} ({report['catalog']})",
        *[
            f"- calendar version {c['version']} (id {c['version_id']}), build {c['build_no']}, "
            f"data_end {c['data_end']}, definition `{c['definition_hash'][:12]}`"
            for c in report["calendar"]
        ],
        f"- labels_hash `{report['labels_hash']}`",
        f"- overrides: {json.dumps(report['overrides']) if report['overrides'] else 'none'}",
    ]
    scaled = report.get("drift_scaling") == "position"
    if scaled:
        lines.append("- drift: position-scaled (benchmark return x the weight carried in)")
    lines.append("")
    for run in report["runs"]:
        lines += [f"## {run['strategy']} {run['symbol']} `{run['run_id']}`", ""]
        lines += [f"- {note}" for note in run["notes"]] + [""]
        if "stop_rule" in run:
            lines += [_stop_rule_line(run["stop_rule"]), ""]
        if "verdicts" in run:
            lines += _verdict_lines(run)
        for name, family in run["families"].items():
            lines += _family_lines(name, family, scaled)
    if "multi_run" in report:
        lines += _multi_run_lines(report)
    return "\n".join(lines) + "\n"


#: Version 4 combination rows: a run's columns without dollar P&L, exposure or drift.
_MIX = (
    ("bucket", "Bucket"), ("days", "Days"), ("time_share", "Time"), ("ann_return", "Ann. ret"),
    ("ann_volatility", "Ann. vol"), ("sharpe", "Sharpe"), ("ci_low", "90% CI low"),
    ("ci_high", "90% CI high"), ("p_value", "p"), ("trades_entered", "Trades in"),
    ("insufficient", "Insufficient"),
)  # fmt: skip


def _correlation_lines(correlation: dict[str, Any]) -> list[str]:
    """Each family's pairwise correlation, overall and per bucket (shared days)."""
    lines = []
    for name, found in correlation.items():
        runs = list(found["overall"])
        pairs = [(a, b) for i, a in enumerate(runs) for b in runs[i + 1 :]]
        columns = (("bucket", "Bucket"), ("days", "Days"),
                   *((f"{a}|{b}", f"{a[:8]} × {b[:8]}") for a, b in pairs))  # fmt: skip
        rows = [{"bucket": "overall", "days": found["shared_days"],
                 **{f"{a}|{b}": found["overall"][a][b] for a, b in pairs}}]  # fmt: skip
        rows += [
            {"bucket": r["bucket"], "days": r["days"],
             **{f"{a}|{b}": (r["matrix"] or {}).get(a, {}).get(b) for a, b in pairs}}
            for r in found["buckets"]
        ]  # fmt: skip
        lines += [f"#### Correlation: {name}", "", *_table(rows, columns), ""]
    return lines


def _combination_lines(block: dict[str, Any]) -> list[str]:
    mix = block["combination"]
    if mix is None:
        blamed = block.get("zero_volatility_runs") or block.get("undefined_return_runs") or []
        named = ", ".join(blamed) or "–"
        return [f"Combination: **null** ({block['reason']}; runs: {named})", ""]
    weights = ", ".join(f"{k[:8]} {_cell(v)}" for k, v in mix["weights"].items())
    metrics = mix["metrics"]
    lines = [
        f"Combination weights: {weights}. Sharpe {_cell(metrics['sharpe_ratio'])}, CAGR "
        f"{_cell(metrics['cagr'])}, max drawdown {_cell(metrics['max_drawdown'])}",
        "",
    ]
    if block.get("quiet_runs"):
        lines += [f"Quiet runs: {', '.join(block['quiet_runs'])}. {block['quiet_note']}", ""]
    for name, family in mix["families"].items():
        outcome = family["outcome"]
        rows = [*family["rows"], family["unlabelled"], family["total"]]
        lines += [f"#### Combination: {name}", ""]
        lines += [f"Outcome: **{outcome['outcome']}** ({outcome['sufficient']} sufficient)", ""]
        lines += [*_table(rows, _MIX), ""]
    return lines


def _multi_run_lines(report: dict[str, Any]) -> list[str]:
    """Version 4, two or more runs: correlation, the equal-risk combination, uncovered."""
    block = report["multi_run"]
    lines = ["## Several runs (phase 5)", "",
             f"Shared days {block['shared_days']} ({block['start']} → {block['end']}). "
             f"{block['weights_note']}", ""]  # fmt: skip
    lines += _correlation_lines(report.get("correlation", {}))
    lines += _combination_lines(block)
    for mode in MODES:
        found = [f"{c['family']} {c['bucket']} ({', '.join(r[:8] for r in c['runs'])})"
                 for c in block["verdicts"][mode]]  # fmt: skip
        lines.append(f"- uncovered_regime, {mode}: {'; '.join(found) or 'none'}")
    lines += [
        "",
        "Loss buckets (a run's reliable_loss_bucket) and the combination there "
        "(its reliable_loss is raw, uncorrected: no Holm correction, design.md 6):",
        "",
    ]
    for loss in block["loss_buckets"]:
        runs = {m: ", ".join(r[:8] for r in loss["runs"][m]) or "–" for m in MODES}
        there = loss["combination"]
        covered = "–" if there is None else (
            f"mean {_cell(there['mean_daily_return'])} [{_cell(there['ci_low'])}, "
            f"{_cell(there['ci_high'])}], reliable loss (raw, uncorrected) "
            f"{_cell(there['reliable_loss'])}"
        )  # fmt: skip
        lines.append(f"- {loss['family']} {loss['bucket']}: raw {runs['raw']}, Holm "
                     f"{runs['holm']}; combination {covered}")  # fmt: skip
    return lines + (["- none"] if not block["loss_buckets"] else []) + [""]


#: The report kinds the vault files: profiles and filter tests (a scorecard is read with
#: get_regime_scorecard).
_EXPORTED = ("profile", "filter_test")


def _stored(report_id: str) -> dict[str, Any]:
    try:
        key = UUID(report_id)
    except ValueError:
        raise ToolFailure(
            "invalid_report", f"'{report_id}' is not a report id.", fix="Use run_regime_"
            "attribution's report_id."
        ) from None  # fmt: skip
    with get_sync_session() as session:
        row = SyncRegimeReportRepository(session).find_report(key)
        if row is None:
            raise ToolFailure(
                "unknown_report", f"No regime report {report_id}.", fix="Run "
                "run_regime_attribution first."
            )  # fmt: skip
        if row.kind not in _EXPORTED:
            raise ToolFailure(
                "not_a_profile",
                f"Regime report {report_id} is a {row.kind}, not a profile or filter test.",
                fix="Read a detector scorecard with get_regime_scorecard; export_results("
                "regime_report=...) files run_regime_attribution profiles and "
                "run_regime_filter_test results.",
            )
        return {
            "report_id": str(row.report_id),
            **row.result,
            "kind": row.kind,
            "calendar_version_ids": row.calendar_version_ids,
            "git_commit": row.git_commit,
            "created_at": row.created_at.isoformat(),
        }


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def export_regime_report(
    settings: McpSettings, report_id: str, *, slug: str, folder: str, overwrite: bool
) -> dict[str, Any]:
    """Write a stored report to ``<vault>/<folder>/<slug>.regime.{json,md}``."""
    directory = vault_directory(settings, folder, slug)
    paths = [directory / f"{slug}.regime.json", directory / f"{slug}.regime.md"]
    refuse_existing(paths, slug=slug, folder=folder, overwrite=overwrite)
    report = _stored(report_id)
    _write(paths[0], json.dumps(report, indent=2))
    render = render_filter_markdown if report["kind"] == "filter_test" else render_markdown
    _write(paths[1], render(report))
    return {
        "files": {"json": str(paths[0]), "markdown": str(paths[1])},
        "report_id": report["report_id"],
        "hindsight": report["hindsight"],
    }
