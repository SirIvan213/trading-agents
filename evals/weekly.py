"""The weekly report (#334 section 4 and Ivan's decisions 1-4, Phase 6 PR 5).

    python -m evals.weekly --journal <copy of decisions.jsonl> [--records <copy>]
        [--week-ending YYYY-MM-DD] [--live-max-loss 25.00] [--cache evals/cache]
        [--out evals/out/weekly/<date>]

Run by Ivan on the laptop over a copy of the server's journal. It reads the copy, its
records, the bar cache (no request: python -m evals.bars --baseline fetches) and the evals
config, and writes report.md and report.json from a fixed template to a git-ignored folder.
No model call: the "In short" line is a fixed sentence over recorded numbers.

Sections: 1 activity; 2 the week's closed trades; 3 since the start; 4 the agent vs B0, H1
and H2; 5 the open questions (#314, #315, #269, #297); 6 blocks; 7 the go-live checklist
(decision 4, each test met or not with its number, never met while n < 100); 8 cost coverage
at live size. Section 4 also shows B0, SPY intraday and H2 with their flat-by exits at the
flat-by bar's open, a sensitivity line (#363): every test uses the pre-registered close.
Every measure is shown for all trades and for the ivan-approved ones
(decision 1). The $500 drawdown (decision 3) is flagged here; the pause is manual until
#356.
"""
from __future__ import annotations

import argparse
import dataclasses
import statistics
import sys
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

from evals import benchmarks
from evals.barcache import DEFAULT_CACHE, NY, BarCache
from evals.baseline import MAX_DECISIONS, PER_CYCLE, cycle_scans
from evals.baseline import report as b0_report
from evals.classify import is_pre_ai, technical_ok
from evals.costs import Costs, FeeSchedule, load_costs, load_fees
from evals.source import REPO, EvalsError, Source, aware, dec, load, to_json, write_text
from evals.stats import ledger_stats
from evals.trades import APPROVERS, TOKEN_KINDS, Ledger, _count, build, record_tokens
from tools.config import Limits, load_limits

MIN_TRADES = 100  # decision 4 / #255: at least 100 closed trades
B0_MARGIN = Decimal("0.1")  # decision 4: mean R at least +0.1R above B0
DRAWDOWN_LIMIT = Decimal("500")  # decision 3
TOKEN_CAP = 600_000  # rule 6: tokens per New York day
BLOCK_DAYS = 20  # #255: zero unexplained blocks in the last 20 trading days
RULE_SAMPLES = 40  # #334 section 5: at least 40 B0 samples before a rule applies
RELVOL_SHARE = Decimal("0.10")  # #334 section 5, #269
DEFAULT_OUT = REPO / "evals" / "out" / "weekly"
DECISIONS = frozenset({"pass", "no_order", "approved_not_sent", "declined",
                       "refused_after_approval", "changed_after_approval"})
RECONCILE_BLOCK, RECONCILE_BLOCK_RESOLVED = "reconcile_block", "reconcile_block_resolved"
PLACES = Decimal("0.0001")
CENT = Decimal("0.01")
SUBSETS = ("all", "ivan")
# a cap that bound (pipeline.budget), not a budget-file or lock failure
CAP_REASONS = ("decision cap reached", "token cap reached")


def q(value: Decimal | None, places: Decimal = PLACES) -> Decimal | None:
    return None if value is None else value.quantize(places, ROUND_HALF_EVEN)


def mean(values: Sequence[Decimal]) -> Decimal | None:
    return q(sum(values, Decimal(0)) / len(values)) if values else None


def ny_day(value: object) -> date | None:
    when = aware(value)
    return when.astimezone(NY).date() if when else None


def subset(rows: Iterable[Mapping], who: str) -> list:
    return [r for r in rows if who == "all" or r.get("approved_by") == who]


# ---- tokens and Claude cost ----------------------------------------------------------

def call_usage(call: Mapping[str, Any]) -> dict[str, dict[str, int]]:
    """One model call's tokens by model and kind, by evals.trades.call_tokens's rule (the
    daily cap's): with iterations, each kind is the larger of the iterations' sum (each on
    its own model) and the top-level usage (the excess on the serving model)."""
    model = str(call.get("serving_model") or call.get("requested_model") or "unknown")
    top = call.get("usage")
    its = [i for i in call.get("iterations") or [] if isinstance(i, Mapping)]
    out: dict[str, dict[str, int]] = {}

    def add(m: str, kind: str, n: int) -> None:
        if n > 0:
            out.setdefault(m, {}).setdefault(kind, 0)
            out[m][kind] += n
    for kind in TOKEN_KINDS:
        seen = 0
        for i in its:
            n = _count(i.get("usage"), kind)
            seen += n
            add(str(i.get("model") or model), kind, n)
        add(model, kind, _count(top, kind) - seen)
    return out


def record_usage(record: Mapping[str, Any] | None) -> dict[str, dict[str, int]]:
    """Every model call in a record (`calls` lists anywhere), by model and kind."""
    out: dict[str, dict[str, int]] = {}

    def merge(part: Mapping[str, Mapping[str, int]]) -> None:
        for m, kinds in part.items():
            for k, n in kinds.items():
                out.setdefault(m, {}).setdefault(k, 0)
                out[m][k] += n

    def walk(x: object) -> None:
        if isinstance(x, Mapping):
            for k, v in x.items():
                if k == "calls" and isinstance(v, list):
                    for c in v:
                        if isinstance(c, Mapping):
                            merge(call_usage(c))
                else:
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(record)
    return out


# ---- 1. activity ---------------------------------------------------------------------

def decisions(entries: Iterable[dict], records: Mapping[str, dict]) -> list[dict]:
    """One row per decision the agents journaled (by run_id), by its first entry's time. A
    PASS the plan gate decided before the AI (#297, `pre_ai: true`) is not a decision (rule
    6): see pre_ai_passes."""
    rows: dict[str, dict] = {}
    entries = list(entries)
    pre = pre_ai_runs(entries, records)
    for e in entries:
        rid, when = e.get("run_id"), aware(e.get("checked_at"))
        day = when.astimezone(NY).date() if when else None
        if e.get("status") not in DECISIONS or not isinstance(rid, str) or day is None \
                or rid in pre:
            continue
        row = rows.setdefault(rid, {"run_id": rid, "day": day, "at": when,
                                    "symbol": e.get("symbol"),
                                    "action": "BUY", "forced_pass": False})
        if e.get("status") == "pass":
            row["action"] = "PASS"
            # a reason code ("fatal_bear", "analyst_failed", ...), or null
            row["forced_pass"] = e.get("forced_pass") not in (None, "", False)
    for rid, row in rows.items():
        rec = records.get(rid)
        row["tokens"] = record_tokens(rec)
        row["tool_settled"] = tool_settled(rec)
    return sorted(rows.values(), key=lambda r: (r["at"], r["run_id"]))


def pre_ai_runs(entries: Iterable[dict], records: Mapping[str, dict]) -> dict[str, date]:
    """run_id -> New York day of each PASS the plan gate decided before the AI (#297)."""
    by_run: dict[str, list[dict]] = {}
    for e in entries:
        if e.get("status") == "pass" and isinstance(e.get("run_id"), str):
            by_run.setdefault(e["run_id"], []).append(e)
    out = {}
    for rid, es in by_run.items():
        day = next((d for d in (ny_day(e.get("checked_at")) for e in es) if d), None)
        if day is not None and is_pre_ai(es, records.get(rid)):
            out[rid] = day
    return out


def tool_settled(record: Mapping[str, Any] | None) -> bool | None:
    """Whether the tools alone settled the decision (#297): no valid plan, or every plan
    extended or unknown (trader.md's mandatory PASS). None without a record."""
    if not isinstance(record, Mapping):
        return None
    if technical_ok(record) is False:
        return False  # an empty ledger from a technical run that did not finish
    plans = record.get("exit_plans")
    if not isinstance(plans, list) or not plans:
        return True
    return all(not isinstance(p, Mapping) or not isinstance(p.get("labels"), Mapping)
               or p["labels"].get("extended") is not False for p in plans)


def day_kinds(entries: Iterable[dict]) -> dict[str, set[date]]:
    """Trading days (a run_day_start), held days, and days the decision or token cap
    bound (not a budget-file or lock failure, which also stops decisions)."""
    out: dict[str, set[date]] = {"trading": set(), "held": set(), "capped": set()}
    for e in entries:
        status, reason = e.get("status"), str(e.get("reason") or "")
        day = None
        if isinstance(e.get("day"), str):
            try:
                day = date.fromisoformat(e["day"])
            except ValueError:
                day = None
        day = day or ny_day(e.get("at"))
        if day is None:
            continue
        if status == "run_day_start":
            out["trading"].add(day)
        elif status == "run_day_end" and reason.startswith("held"):
            out["held"].add(day)
        if status in ("run_day_cap", "run_day_end") and any(c in reason for c in CAP_REASONS):
            out["capped"].add(day)
    return out


def activity(entries: list[dict], decided: list[dict], ledger: Ledger, days: dict,
             start: date, end: date) -> dict:
    def inweek(d: object) -> bool:
        return isinstance(d, date) and start <= d <= end
    week = [r for r in decided if inweek(r["day"])]
    by_day: dict[date, int] = {}
    unknown_tokens = 0
    for r in week:
        if r["tokens"] is None:
            unknown_tokens += 1
        else:
            by_day[r["day"]] = by_day.get(r["day"], 0) + r["tokens"]
    settled = [r for r in week if r["tool_settled"] is True]
    approvals = [r for r in ledger.closed + ledger.open + ledger.unfilled if inweek(r.get("day"))]
    not_taken = [r for r in ledger.not_taken if inweek(r.get("day"))]
    return {
        "trading_days": len([d for d in days["trading"] if inweek(d)]),
        "held_days": len([d for d in days["held"] if inweek(d)]),
        "cap_days": sorted(d for d in days["capped"] if inweek(d)),
        "decisions": len(week), "buy": sum(1 for r in week if r["action"] == "BUY"),
        "pass": sum(1 for r in week if r["action"] == "PASS"),
        "forced_pass": sum(1 for r in week if r["forced_pass"]),
        "tool_settled": len(settled),
        "tool_settled_tokens": sum(r["tokens"] or 0 for r in settled),
        "tokens": sum(by_day.values()), "tokens_max_day": max(by_day.values(), default=0),
        "token_cap": TOKEN_CAP, "decisions_without_record": unknown_tokens,
        "tickets": {who: sum(1 for r in approvals if r.get("approved_by") == who)
                    for who in APPROVERS}
        | {kind: sum(1 for r in not_taken if r.get("kind") == kind)
           for kind in ("declined", "timed_out", "auto_refused")},
        "orders": {"closed": sum(1 for r in ledger.closed if inweek(r.get("day"))),
                   "open": sum(1 for r in ledger.open if inweek(r.get("day"))),
                   "unfilled": sum(1 for r in ledger.unfilled if inweek(r.get("day")))},
    }


# ---- 3. since the start --------------------------------------------------------------

def since_start(rows: list[dict], **kw) -> dict:
    s = ledger_stats(rows, **kw)
    allow = [r["entry_slippage_vs_allowance"] for r in rows
             if r.get("entry_slippage_vs_allowance") is not None]
    stops = [r for r in rows if r.get("closed_by") == "stop"]
    return {**s, "max_drawdown": q(s["max_drawdown"], CENT),
            "current_drawdown": q(s["current_drawdown"], CENT),
            "slippage_vs_allowance_median": (q(Decimal(str(statistics.median(allow))))
                                             if allow else None),
            "stops": len(stops),
            "stops_net_vs_max_loss_mean": mean([r["net_vs_max_loss"] for r in stops
                                                if r.get("net_vs_max_loss") is not None]),
            "beyond_max_loss": sum(1 for r in rows if r.get("beyond_max_loss"))}


# ---- 5. the open questions -----------------------------------------------------------

def bucket(minute_of_day: int) -> str:
    """09:45-10:00, 10:00-10:15, later (#315), by minutes after midnight New York."""
    if minute_of_day < 10 * 60:
        return "09:45-10:00"
    return "10:00-10:15" if minute_of_day < 10 * 60 + 15 else "later"


def _group(rows: Iterable[tuple[str, Decimal]]) -> dict[str, dict]:
    groups: dict[str, list[Decimal]] = {}
    for key, r in rows:
        groups.setdefault(key, []).append(r)
    return {k: {"n": len(v), "mean_r": mean(v)} for k, v in sorted(groups.items())}


def open_questions(b0_trades: list[dict], closed: list[dict], entries: list[dict],
                   trading_days: Sequence[date], decided: list[dict], limits: Limits,
                   per_cycle: int) -> dict:
    b0_one = [t["r_net"] for t in b0_trades if t["multiple"] == 1]
    agent_r = [r for r in closed if r.get("r_net") is not None]
    q314 = {"b0": _group(("1R" if t["multiple"] == 1 else "1.5R and up", t["r_net"])
                         for t in b0_trades),
            "agent": _group(("1R" if r.get("chosen_multiple") == 1 else "1.5R and up",
                             r["r_net"]) for r in agent_r if r.get("chosen_multiple")),
            "rule_condition": (len(b0_one) >= RULE_SAMPLES
                               and (mean(b0_one) or Decimal(0)) <= 0)}

    def b0_minute(t: dict) -> int:
        local = t["cycle_at"].astimezone(NY)
        return local.hour * 60 + local.minute
    provisional = [t["r_net"] for t in b0_trades if t.get("atr_5m_provisional") is True]
    q315 = {"b0_by_time": _group((bucket(b0_minute(t)), t["r_net"]) for t in b0_trades),
            "agent_by_time": _group(
                (bucket(9 * 60 + 30 + r["minutes_after_open"]), r["r_net"])
                for r in agent_r if isinstance(r.get("minutes_after_open"), int)),
            "b0_by_label": _group(("provisional" if t.get("atr_5m_provisional") is True
                                   else "settled", t["r_net"]) for t in b0_trades),
            "agent_by_label": _group(("provisional" if r.get("atr_5m_provisional") is True
                                      else "settled", r["r_net"]) for r in agent_r),
            "rule_condition": (len(provisional) >= RULE_SAMPLES
                               and (mean(provisional) or Decimal(0)) <= 0)}
    window = set(sorted(trading_days)[-BLOCK_DAYS:])
    cycles = [c for c in cycle_scans(entries, limits)
              if c[0].astimezone(NY).date() in window]
    over = sum(1 for _, cands in cycles if len(cands) > per_cycle)
    share = q(Decimal(over) / len(cycles)) if cycles else None
    q269 = {"days": len(window), "cycles": len(cycles), "over_per_cycle": over,
            "share": share,
            "close_269": (len(window) >= BLOCK_DAYS and share is not None
                          and share < RELVOL_SHARE)}
    tokens = sum(r["tokens"] or 0 for r in decided)
    settled = [r for r in decided if r["tool_settled"] is True]
    q297 = {"decisions": len(decided), "tool_settled": len(settled),
            "token_share": (q(Decimal(sum(r["tokens"] or 0 for r in settled)) / tokens)
                            if tokens else None)}
    return {"314": q314, "315": q315, "269": q269, "297": q297}


# ---- 6. blocks -----------------------------------------------------------------------

def blocks(entries: Iterable[dict], trading_days: Sequence[date]) -> dict:
    """Reconcile blocks opened in the last BLOCK_DAYS trading days. Explained: resolved with
    a cause (journal.resolve --cause, after Jan 5); until then every one is listed for Ivan
    to mark, and counts as unexplained. A block opened earlier and still unresolved is a
    present problem, so it counts as unexplained too."""
    window = sorted(trading_days)[-BLOCK_DAYS:]
    first = window[0] if window else None
    entries = list(entries)
    resolved = {e.get("block_id"): e for e in entries
                if e.get("status") == RECONCILE_BLOCK_RESOLVED}
    opened = [e for e in entries if e.get("status") == RECONCILE_BLOCK and first is not None
              and (ny_day(e.get("at")) or date.min) >= first]
    rows = [{"block_id": e.get("block_id"), "day": ny_day(e.get("at")), "kind": e.get("kind"),
             "reason": str(e.get("reason") or "")[:160],
             "resolved": e.get("block_id") in resolved,
             "cause": (resolved.get(e.get("block_id")) or {}).get("cause"),
             "note": str((resolved.get(e.get("block_id")) or {}).get("note") or "")[:160]
             or None} for e in opened]
    older = [e for e in entries if e.get("status") == RECONCILE_BLOCK
             and e not in opened and e.get("block_id") not in resolved]
    return {"days": len(window), "opened": len(rows),
            "older_unresolved": len(older),
            "resolved": sum(1 for r in rows if r["resolved"]),
            "unexplained": (sum(1 for r in rows if not (r["resolved"] and r["cause"]))
                            + len(older)),
            "rows": rows}


# ---- 7. the go-live checklist --------------------------------------------------------

def check(name: str, value: object, ok: bool | None, n: int, *, need: int = MIN_TRADES,
          what: str = "n") -> dict:
    """One decision-4 test. Never "met" while the count its number is computed over (`n`
    trades, or `days`) is under `need`."""
    if ok is None:
        status = "unknown"
    elif not ok:
        status = "not met"
    elif n < need:
        status = f"not met ({what} {n} < {need})"
    else:
        status = "met"
    return {"test": name, "value": value, "status": status}


def checklist(stats: Mapping, vs_b0: Mapping | None, b0_missing: bool, bench: Mapping,
              blk: Mapping) -> list:
    """Each test counts the trades its number uses: the scored ones for mean R, the agent's
    on the shared candidates for B0. A partial number (unknown P&L, trades outside the
    counted days, missing bars) is "unknown", never met."""
    n, scored = stats["trades"], stats["n"]
    i95 = next((i for i in stats["intervals"] if Decimal(str(i["level"])) == Decimal("0.95")),
               None)
    mean_r = stats["mean_r"]
    low = Decimal(str(i95["low"])) if i95 else None
    diff = vs_b0.get("mean_r_difference") if vs_b0 else None
    agent_n = vs_b0["agent_n"] if vs_b0 else 0
    agent, spy = bench.get("agent_total"), bench.get("h1_total")
    partial = bool(stats.get("unknown_pnl") or bench.get("missing")
                   or (bench.get("outside_days") or {}).get("trades"))
    dd = stats.get("max_drawdown")
    return [
        check(f"at least {MIN_TRADES} closed trades", n, n >= MIN_TRADES, n),
        check("mean R > 0 after costs, 95% lower bound > 0",
              f"mean R {_c(mean_r)}, 95% low {_c(low)} (n {scored})",
              None if mean_r is None or low is None else (mean_r > 0 and low > 0), scored),
        check(f"mean R at least +{B0_MARGIN}R above B0 on the same candidates",
              f"difference {_c(diff)} (agent n {agent_n})",
              None if diff is None or b0_missing else diff >= B0_MARGIN, agent_n),
        check("dollar P&L above SPY close-to-close, same capital and days",
              f"agent {_c(agent)} vs SPY {_c(spy)}",
              None if agent is None or spy is None or partial else agent > spy, n),
        check(f"max drawdown below ${DRAWDOWN_LIMIT}", f"max {_c(dd)}",
              None if dd is None else dd < DRAWDOWN_LIMIT, n),
        check(f"zero unexplained blocks in the last {BLOCK_DAYS} trading days",
              blk["unexplained"], blk["unexplained"] == 0, blk["days"], need=BLOCK_DAYS,
              what="trading days"),
    ]


# ---- 8. cost coverage ----------------------------------------------------------------

def cost_coverage(closed: list[dict], records: Mapping[str, dict], decided: list[dict],
                  costs: Costs, live_max_loss: Decimal | None) -> dict:
    """Per calendar month: P&L at live size (sum of R x the live max_loss_per_trade) against
    the data fee plus that month's Claude cost (tokens by kind x the price table). "covered"
    is unknown when either side is partial: a trade without R, a decision without its
    record, or a model the price table does not list."""
    months: dict[str, dict] = {}

    def month(d: date) -> dict:
        return months.setdefault(d.strftime("%Y-%m"), {"r": [], "claude": Decimal(0),
                                                        "unpriced": set(), "unscored": 0,
                                                        "no_record": 0})
    for r in closed:
        if not isinstance(r.get("day"), date):
            continue
        if r.get("r_net") is None:
            month(r["day"])["unscored"] += 1
        else:
            month(r["day"])["r"].append(r["r_net"])
    for r in decided:
        if r["tokens"] is None:
            month(r["day"])["no_record"] += 1
    for rec in records.values():
        d = ny_day(rec.get("checked_at")) if isinstance(rec, Mapping) else None
        if d is None:
            continue
        usd, unknown = costs.tokens_cost(record_usage(rec))
        m = month(d)
        m["claude"] += usd
        m["unpriced"].update(unknown)
    rows = []
    for key, m in sorted(months.items()):
        claude = q(m["claude"], CENT)
        need = costs.data_per_month + claude
        pnl = (q(sum(m["r"], Decimal(0)) * live_max_loss, CENT)
               if live_max_loss is not None else None)
        partial = [why for why, bad in (
            (f"{m['unscored']} trades without R", m["unscored"]),
            (f"{m['no_record']} decisions without a record", m["no_record"]),
            ("unpriced models: " + ", ".join(sorted(m["unpriced"])), m["unpriced"])) if bad]
        rows.append({"month": key, "trades": len(m["r"]), "live_pnl": pnl,
                     "data": costs.data_per_month, "claude": claude,
                     "claude_unpriced_models": sorted(m["unpriced"]), "partial": partial,
                     "covered": None if pnl is None or partial else pnl >= need})
    return {"live_max_loss": live_max_loss, "prices_as_of": costs.prices_as_of,
            "months": rows}


# ---- the report ----------------------------------------------------------------------

def report(entries: list[dict], records: Mapping[str, dict], ledger: Ledger,
           cache: BarCache, limits: Limits, fees: FeeSchedule, costs: Costs, *,
           week_ending: date, live_max_loss: Decimal | None, capital: Decimal,
           per_cycle: int = PER_CYCLE, max_decisions: int = MAX_DECISIONS,
           notes: Sequence[str] = (), **kw) -> dict:
    start = week_ending - timedelta(days=6)
    days = day_kinds(entries)
    trading = sorted(days["trading"])
    decided = decisions(entries, records)
    blk = blocks(entries, trading)
    out: dict[str, Any] = {
        "week": {"start": start, "end": week_ending},
        "activity": {**activity(entries, decided, ledger, days, start, week_ending),
                     "pre_ai": sum(1 for d in pre_ai_runs(entries, records).values()
                                   if start <= d <= week_ending)},
        "week_trades": [r for r in ledger.closed
                        if isinstance(r.get("day"), date) and start <= r["day"] <= week_ending],
        "blocks": blk, "subsets": {}, "missing": set()}
    for who in SUBSETS:
        rows = subset(ledger.closed, who)
        stats = since_start(rows, **kw)
        b0 = b0_report(entries, rows, cache, limits, fees, per_cycle=per_cycle,
                       max_decisions=max_decisions, **kw)
        bench = benchmarks.report(entries, rows, cache, fees, capital, limits, **kw)
        vs_b0 = b0["vs_agent_at_median"] or b0["vs_agent_at_allowance"]
        out["subsets"][who] = {
            "since_start": stats,
            "b0": {k: b0[k] for k in ("allowance", "median_fill", "median_slippage",
                                      "vs_agent_at_median", "vs_agent_at_allowance",
                                      "assumed_gates", "evaluated", "flat_by_open")},
            "b0_fill_tested": "median" if b0["vs_agent_at_median"] else "allowance",
            "benchmarks": {k: bench[k] for k in ("agent_total", "h1_total", "h1_days",
                                                 "daily_vs_h1", "h1_intraday_total",
                                                 "h2_total", "outside_days",
                                                 "held_overnight", "flat_by_open")},
            "checklist": checklist(stats, vs_b0, bool(b0["missing"]), bench, blk)}
        out["missing"] |= set(b0["missing"]) | set(bench["missing"])
        if who == "all":
            out["open_questions"] = open_questions(b0["trades"], rows, entries, trading,
                                                   decided, limits, per_cycle)
    all_stats = out["subsets"]["all"]["since_start"]
    out["drawdown"] = {"limit": DRAWDOWN_LIMIT, "max": all_stats["max_drawdown"],
                       "current": all_stats["current_drawdown"],
                       "reached": (None if all_stats["max_drawdown"] is None
                                   else all_stats["max_drawdown"] >= DRAWDOWN_LIMIT)}
    out["costs"] = cost_coverage(ledger.closed, records, decided, costs, live_max_loss)
    out["notes"] = [*notes, *ledger.notes]
    out["missing"] = sorted(out["missing"])
    out["in_short"] = in_short(out)
    return out


def in_short(rep: Mapping[str, Any]) -> str:
    """The fixed "In short" sentence over recorded numbers (no model text)."""
    s = rep["subsets"]["all"]
    st, checks = s["since_start"], s["checklist"]
    met = sum(1 for c in checks if c["status"] == "met")
    week = rep["week_trades"]
    net = ("unknown" if any(r.get("net_pnl") is None for r in week)
           else sum((r["net_pnl"] for r in week), Decimal("0.00")))
    dd = rep["drawdown"]
    return (f"Week ending {rep['week']['end']}: closed trades {len(week)}, net {net}. Since "
            f"the start: {st['trades']} of {MIN_TRADES} trades, mean R "
            f"{st['mean_r'] if st['mean_r'] is not None else '-'}, drawdown "
            f"{dd['current'] if dd['current'] is not None else 'unknown'} now (max "
            f"{dd['max'] if dd['max'] is not None else 'unknown'}) of ${dd['limit']}. "
            f"Go-live: {met} of {len(checks)} tests met.")


def _c(v: object) -> str:
    if v is None:
        return "-"
    if isinstance(v, bool):
        return "yes" if v else "no"
    return " ".join(str(v).split())


def _table(head: list[str], rows: Iterable[list[object]]) -> list[str]:
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(_c(c).replace("|", "/") for c in r) + " |" for r in rows]
    return out


def render(rep: Mapping[str, Any]) -> str:
    a, wk = rep["activity"], rep["week"]
    lines = [f"# Weekly report, {wk['start']} to {wk['end']}", "",
             f"**In short:** {rep['in_short']}", ""]
    if rep["missing"]:
        lines += [f"> {len(rep['missing'])} bar files are missing from the cache, so some "
                  "comparisons are incomplete. Fetch with `python -m evals.bars --journal <copy> "
                  "--baseline --fetch` (after Ivan's rule 6 approval, #362).", ""]
    lines += [f"Every section uses the copy up to {wk['end']}. Sections 3, 4 and 7 are shown "
              "for all trades and for the ivan-approved ones (decision 1); sections 1, 5, 6 "
              "and 8 cover all trades.", "", "## 1. Activity", ""]
    lines += _table(["measure", "value"], [
        ["trading days", a["trading_days"]], ["held days", a["held_days"]],
        ["days a cap bound", ", ".join(str(d) for d in a["cap_days"]) or "none"],
        ["decisions", a["decisions"]], ["BUY", a["buy"]], ["PASS", a["pass"]],
        ["forced PASS", a["forced_pass"]],
        ["no plan before the AI (#297, not decisions)", a.get("pre_ai", 0)],
        ["settled by the tools after the AI ran (#297)",
         f"{a['tool_settled']} ({a['tool_settled_tokens']} tokens)"],
        ["tokens (cap per day)", f"{a['tokens']} (max day {a['tokens_max_day']} of "
                                 f"{a['token_cap']})"],
        ["decisions without a record", a["decisions_without_record"]],
        ["tickets", ", ".join(f"{k} {v}" for k, v in a["tickets"].items())],
        ["orders", ", ".join(f"{k} {v}" for k, v in a["orders"].items())]])
    lines += ["", "## 2. The week's closed trades", ""]
    lines += _table(["day", "symbol", "by", "closed by", "qty", "fill", "net P&L", "R net",
                     "slip/allow", "setup", "mult", "notes"],
                    [[r.get("day"), r.get("symbol"), r.get("approved_by"), r.get("closed_by"),
                      r.get("filled_qty"), r.get("fill_avg"), r.get("net_pnl"), r.get("r_net"),
                      r.get("entry_slippage_vs_allowance"), r.get("setup"),
                      r.get("chosen_multiple"), r.get("notes") or None]
                     for r in rep["week_trades"]]) \
        if rep["week_trades"] else ["None."]
    lines += ["", "## 3. Since the start", ""]
    rows = []
    for who, s in rep["subsets"].items():
        st = s["since_start"]
        ci = "; ".join(f"{int(Decimal(str(i['level'])) * 100)}% [{i['low']}, {i['high']}]"
                       for i in st["intervals"]) or "-"
        rows.append([who, st["trades"], st["n"], st["win_rate"], st["mean_r"], ci,
                     st["net_pnl"] if not st["unknown_pnl"] else "unknown",
                     st["max_drawdown"], st["slippage_vs_allowance_median"],
                     f"{st['stops']} ({_c(st['stops_net_vs_max_loss_mean'])})",
                     st["beyond_max_loss"]])
    lines += _table(["subset", "closed", "with R", "win rate", "mean R", "intervals",
                     "net P&L", "max drawdown", "median slip/allow",
                     "stops (mean net/max_loss)", "beyond max_loss"], rows)
    dd = rep["drawdown"]
    lines += ["", f"Drawdown (all trades, decision 3): now {_c(dd['current'])}, max "
              f"{_c(dd['max'])}, against ${dd['limit']}."
              + (" **Reached: pause auto_paper (STOP file or approval_mode manual) until "
                 "the automatic pause (#356).**" if dd["reached"] else "")
              + " This drawdown runs from the copy's first closed trade on net P&L after "
              "estimated fees; the phone summary's (#334 PR 6) runs from the first auto_paper "
              "approval on the broker's realized P&L, so the two can differ."]
    lines += ["", "## 4. The agent vs B0, H1 and H2", ""]
    rows = []
    for who, s in rep["subsets"].items():
        b, bm = s["b0"], s["benchmarks"]
        v = b["vs_agent_at_median"] or b["vs_agent_at_allowance"]
        dv = bm["daily_vs_h1"]
        rows.append([who, f"{_c(v['mean_r_difference'])} (agent n {v['agent_n']}, B0 n "
                          f"{v['b0_n']}, B0 at the {s['b0_fill_tested']})",
                     f"{bm['agent_total']} vs {bm['h1_total']} ({bm['h1_days']} days)",
                     _c(dv["mean"]), bm["h1_intraday_total"], bm["h2_total"]])
    lines += _table(["subset", "mean R - B0", "agent vs SPY close-to-close",
                     "mean daily diff vs SPY", "SPY intraday (diagnostic)", "H2 total"], rows)
    rows = []
    for who, s in rep["subsets"].items():
        fo, bo = s["b0"]["flat_by_open"], s["benchmarks"]["flat_by_open"]
        v = fo["vs_agent_at_median"] or fo["vs_agent_at_allowance"]
        rows.append([who, f"{_c(v['mean_r_difference'])} (B0 at the {s['b0_fill_tested']})",
                     bo["h1_intraday_total"], bo["h2_total"]])
    lines += ["", "Sensitivity (#363): the same with every flat-by exit at the flat-by bar's "
              "open instead of its close. A diagnostic only: section 7 tests the close, as "
              "pre-registered.", ""]
    lines += _table(["subset", "mean R - B0", "SPY intraday", "H2 total"], rows)
    lines += ["", "For the ivan subset, B0 and SPY still run over every candidate and every "
              "counted day, including auto_paper's; only the agent's side is restricted."]
    oq = rep["open_questions"]
    lines += ["", "## 5. The open questions", "",
              "**#314, a minimum reward:risk** (rule: at least "
              f"{RULE_SAMPLES} B0 trades at 1R with mean R at or below 0): condition "
              f"{_c(oq['314']['rule_condition'])}.", ""]
    lines += _table(["who", "multiple", "n", "mean R"],
                    [[w, k, g["n"], g["mean_r"]] for w in ("b0", "agent")
                     for k, g in oq["314"][w].items()])
    lines += ["", "**#315, entries while atr_5m_provisional** (rule: at least "
              f"{RULE_SAMPLES} provisional B0 trades with mean R at or below 0): condition "
              f"{_c(oq['315']['rule_condition'])}.", ""]
    lines += _table(["who", "group", "n", "mean R"],
                    [[w, k, g["n"], g["mean_r"]]
                     for w in ("b0_by_time", "agent_by_time", "b0_by_label", "agent_by_label")
                     for k, g in oq["315"][w].items()])
    r269, r297 = oq["269"], oq["297"]
    lines += ["", f"**#269, relative-volume ranking:** {r269['over_per_cycle']} of "
              f"{r269['cycles']} cycles over {r269['days']} trading days had more candidates "
              f"than the per-cycle limit (share {_c(r269['share'])}). Close #269 under the "
              f"rule: {_c(r269['close_269'])}.",
              "", f"**#297, a pre-AI gate:** {r297['tool_settled']} of {r297['decisions']} "
              f"decisions were settled by the tools (share of tokens {_c(r297['token_share'])})."]
    blk = rep["blocks"]
    lines += ["", f"## 6. Blocks, last {blk['days']} trading days", "",
              f"Opened {blk['opened']}, resolved {blk['resolved']}, unexplained "
              f"{blk['unexplained']} (a resolution without a cause counts as unexplained "
              "until journal.resolve --cause exists; Ivan marks these). Opened earlier and "
              f"still unresolved (counted as unexplained): {blk['older_unresolved']}."]
    if blk["rows"]:
        lines += [""] + _table(["block", "day", "kind", "resolved", "cause", "note",
                                "reason"],
                               [[r["block_id"], r["day"], r["kind"], r["resolved"], r["cause"],
                                 r["note"], r["reason"]] for r in blk["rows"]])
    lines += ["", "## 7. Go-live checklist (decision 4)", ""]
    for who, s in rep["subsets"].items():
        lines += [f"**{who}:**", ""]
        lines += _table(["test", "value", "status"],
                        [[c["test"], c["value"], c["status"]] for c in s["checklist"]])
        lines.append("")
    cc = rep["costs"]
    lines += ["## 8. Cost coverage at live size", ""]
    if cc["live_max_loss"] is None:
        lines.append("Not computed: the live max_loss_per_trade is not set yet. Pass "
                     "--live-max-loss (a hypothetical value) to see it.")
    else:
        lines.append(f"Hypothetical live max_loss_per_trade {cc['live_max_loss']} (an input, "
                     f"not a limit); Claude prices as of {cc['prices_as_of']}.")
    lines += [""] + _table(["month", "trades", "P&L at live size", "data", "Claude",
                            "covered", "partial because"],
                           [[m["month"], m["trades"], m["live_pnl"], m["data"], m["claude"],
                             "unknown" if m["covered"] is None and m["live_pnl"] is not None
                             else m["covered"], "; ".join(m["partial"]) or "-"]
                            for m in cc["months"]])
    lines += ["", "## 9. Notes", ""]
    lines += [f"- {n}" for n in rep["notes"]] or ["None."]
    return "\n".join(lines) + "\n"


def entry_day(e: Mapping[str, Any]) -> date | None:
    """An entry's New York day: its `at`, `checked_at` or `approved_at`."""
    return ny_day(e.get("at")) or ny_day(e.get("checked_at")) or ny_day(e.get("approved_at"))


def up_to(source: Source, end: date) -> Source:
    """The copy as it stood at the end of `end` (New York): entries and records dated
    later are left out, so a past week's report reads as it would have then."""
    def keep(d: date | None) -> bool:
        return d is None or d <= end
    return dataclasses.replace(
        source, entries=[e for e in source.entries if keep(entry_day(e))],
        records={k: r for k, r in source.records.items()
                 if keep(ny_day(r.get("checked_at")) if isinstance(r, Mapping) else None)})


def main(argv: list[str] | None = None) -> int:
    """Exit codes: 0 written, 2 bad input, 3 written but bars were missing from the cache."""
    p = argparse.ArgumentParser(prog="python -m evals.weekly",
                                description="The weekly report from a journal copy.")
    p.add_argument("--journal", type=Path, required=True,
                   help="a COPY of decisions.jsonl (never the live journal/)")
    p.add_argument("--records", type=Path, default=None)
    p.add_argument("--config", type=Path, default=None, help="evals config (costs)")
    p.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    p.add_argument("--feed", choices=("sip", "iex"), default="sip")
    p.add_argument("--week-ending", type=date.fromisoformat, default=None,
                   help="the week's last New York day (default: the copy's last day)")
    p.add_argument("--live-max-loss", type=str, default=None,
                   help="a hypothetical live max_loss_per_trade for cost coverage")
    p.add_argument("--out", type=Path, default=None,
                   help="the output folder (default evals/out/weekly/<week-ending>)")
    p.add_argument("--per-cycle", type=int, default=PER_CYCLE,
                   help="B0's candidates per cycle (candidates_per_cycle in run_day.json)")
    p.add_argument("--max-decisions", type=int, default=MAX_DECISIONS,
                   help="B0's evaluations a day (rule 6's decision cap)")
    args = p.parse_args(argv)
    if args.per_cycle < 1 or args.max_decisions < 1:
        p.error("--per-cycle and --max-decisions must be at least 1")
    live = dec(args.live_max_loss) if args.live_max_loss is not None else None
    if args.live_max_loss is not None and (live is None or live <= 0):
        p.error("--live-max-loss must be a positive amount")
    try:
        limits = load_limits()
    except (OSError, ValueError) as exc:
        print(f"evals.weekly: the limits cannot be read ({type(exc).__name__})",
              file=sys.stderr)
        return 2
    if limits.trading_enabled is not True or limits.paper is not True:
        print("evals.weekly: the limits say trading_enabled is not true (or config/STOP is "
              "set) or paper is not true, so B0 would refuse every candidate. Run it where "
              "the limits allow paper trading.", file=sys.stderr)
        return 2
    try:
        fees, fee_note = load_fees(args.config)
        costs, _ = load_costs(args.config)
        source = load(args.journal, args.records)
        end = args.week_ending or max(
            (d for d in map(entry_day, source.entries) if d is not None), default=None)
        if end is None:
            raise EvalsError("the journal copy has no dated entry")
        source = up_to(source, end)
        ledger = build(source, fees)
        notes = [f"{fee_note}, Claude prices as of {costs.prices_as_of}"] if fee_note else []
        rep = report(source.entries, source.records, ledger, BarCache(args.cache, args.feed),
                     limits, fees, costs, week_ending=end, live_max_loss=live,
                     capital=limits.account_cash, per_cycle=args.per_cycle,
                     max_decisions=args.max_decisions, notes=notes)
        folder = args.out or DEFAULT_OUT / end.isoformat()
        write_text(folder / "report.md", render(rep))
        write_text(folder / "report.json", to_json(rep))
    except EvalsError as exc:
        print(f"evals.weekly: {exc}", file=sys.stderr)
        return 2
    print(rep["in_short"])
    print(f"Written: {folder / 'report.md'} and report.json")
    return 3 if rep["missing"] else 0


if __name__ == "__main__":
    sys.exit(main())
