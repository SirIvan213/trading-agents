"""B0, the rules-only baseline (#334 section 2, Phase 6 PR 4): what the tools alone would have
traded on the same scan candidates at the same cycle times, with the same limits and caps.

    python -m evals.baseline --journal <copy of decisions.jsonl> [--cache evals/cache]

Reads bars from the local cache only (python -m evals.bars --baseline fetches them); no
request here. Pre-registered (fixed before any data, #334 section 3):
  - cycles: each recorded run_day_scan cycle (ok, at or after the day's entry-window start
    and before its end), at the cycle's time. A pre-scan is not a cycle: the 09:40 one falls
    before the window, and a run_day (re)started inside the window pre-scans and then
    cycle-scans within seconds, so a scan followed by another within PRE_SCAN_GAP is left
    out. A held day or a STOP day records no cycle scan, so B0 does not trade it either;
  - candidates: per cycle, the first --per-cycle (2, as candidates_per_cycle in
    run_day.example.json) scan candidates B0 has not already evaluated that day, as run_day
    skips decided symbols, and never a symbol the day skipped (a `skipped` entry, #170); at
    most --max-decisions (10, rule 6's daily decision cap) evaluations a day;
  - the plan menu, as the Technical analyst's plan_exit builds it (agents.tool_registry): the
    session's 1-minute bars COMPLETED by the cycle time, summarized by tools.bars.summarize;
    entry = last_close; the orb plan, and a level plan for each other distinct price level
    (named as plan_exit names it: the first level with that price); each planned by
    tools.exit_plan.exit_plan, labelled by tools.plan_labels, and re-planned at its
    suggested_multiple. A gappy opening range's prices are refused as levels (#14);
  - the choice: trader.md's mandatory PASS when every plan's labels say extended true or null;
    otherwise the plan with extended False and the highest suggested_multiple, at that
    multiple. Ties: stop_within_max_width true first (trader.md's preference), then the
    smaller risk per share, then orb before level, then the level's name. The other
    mandatory PASS rules (a fatal debate, a red flag, a failed analyst) need the models, so
    B0 cannot apply them;
  - size and check: tools.size.size_position and tools.risk_check.check_order with the real
    limits, the slippage allowance from tools.slippage.minimum_allowance (no quote is
    recorded for a candidate), and the day's simulated state as journal.log builds it: sent
    orders, each losing closed trade's gross loss, the open position's max_loss, symbols
    stopped out. The event gate: no full gate result is recorded for a candidate, so B0
    assumes CLEAR (counted and reported) unless a decision recorded a non-CLEAR gate for
    that symbol that day, which B0 then respects;
  - fills on 1-minute bars: the entry fills at the limit (entry + allowance) if the next bar
    (the first starting at or after the cycle time, and within the 60 s after which the
    reconciler cancels an unfilled entry, pipeline/reconcile.py UNFILLED_CANCEL_S) trades at
    or below it, otherwise no fill (the trade slot is used, as a sent order's is, and the
    order is gone). The fill bar can
    stop the trade but not reach the target (its order within the bar is unknown). Stop: at
    the stop price, or the bar's open when a later bar opens below it. Target: only when a
    bar trades above it. Stop and target in the same bar: the stop. Otherwise out at the
    flat-by exit (barcache.flat_by_exit: the flat-by bar's close, 12:55 on an early close).
    The close is kept as pre-registered (#363); the report adds B0 with the flat-by exits
    priced at the flat-by bar's open as a sensitivity line, which no decision uses.
    Gross P&L rounded down to the cent, as tools.realized does; sell fees as in the ledger
    (evals.costs). The stop fills exactly at the stop price (or the gap's open), with no stop
    slippage, which favours B0 over the agent's real stop fills;
  - two fill prices are reported: the allowance (worst case) and the agent's median measured
    entry slippage (from the ledger), capped to [0, allowance]. The agent vs B0 comparison
    (decision 4) is shown at both; the median one compares like with like (the agent's R
    comes from its real fills), and is the one evals.weekly tests. Candidates whose bars are
    missing are left out of it.
R is the ledger's: net P&L / (shares x (entry - stop)). Model output never enters B0.
evals imports these tools to CALL them; it never changes them, and none of them can place an
order (tests/test_evals_boundary.py).
"""
from __future__ import annotations

import argparse
import statistics
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

from evals.barcache import (
    CLOSE,
    DEFAULT_CACHE,
    NY,
    ONE_MINUTE,
    OPEN,
    BarCache,
    MissingBars,
    flat_by_exit,
    flat_by_price,
    flat_by_time,
    session,
)
from evals.barcache import Bar as CachedBar
from evals.costs import FeeSchedule, load_fees
from evals.source import EvalsError, aware, load, to_json, write_text
from evals.stats import difference
from evals.trades import build
from tools.bars import Bar as ToolBar
from tools.bars import summarize
from tools.config import Limits, load_limits
from tools.exit_plan import exit_plan, opening_range_gap_error
from tools.market_calendar import CalendarError, day_times
from tools.plan_labels import plan_labels
from tools.risk_check import DayState, check_order
from tools.size import Plan, size_position
from tools.slippage import minimum_allowance

PER_CYCLE = 2  # config/run_day.example.json candidates_per_cycle
MAX_DECISIONS = 10  # rule 6: at most 10 decisions per New York day
CENT = Decimal("0.01")
PLACES = Decimal("0.0001")
ALLOWANCE, MEDIAN = "allowance", "median"
CAPPED = "not evaluated: the daily decision cap was reached"
PRE_SCAN_GAP = timedelta(seconds=60)  # cycles are 5 minutes apart (cycle_minutes)
ENTRY_TTL = timedelta(seconds=60)  # pipeline/reconcile.py UNFILLED_CANCEL_S


# ---- the plan menu -------------------------------------------------------------------

def price_levels(summary: Mapping[str, Any]) -> dict[str, str]:
    """The prices plan_exit accepts, 2 decimals rounded down: a copy of
    agents.tool_registry.price_levels (evals never imports agents). Test-pinned to it."""
    opening = summary.get("opening_range")
    raw = {"session_low": summary.get("session_low"),
           "session_high": summary.get("session_high"),
           "last_close": summary.get("last_close"),
           "or_low": opening.get("low") if isinstance(opening, dict) else None,
           "or_high": opening.get("high") if isinstance(opening, dict) else None,
           "vwap": summary.get("vwap")}
    return {k: str(Decimal(str(v)).quantize(CENT, ROUND_FLOOR))
            for k, v in raw.items() if v is not None}


def _tool_bars(bars: Iterable[CachedBar]) -> list[ToolBar]:
    return [ToolBar(b.ts, b.open, b.high, b.low, b.close, b.volume) for b in bars]


def level_tries(levels: Mapping[str, str]) -> list[tuple[str, Decimal]]:
    """(name, price) for each distinct price other than the entry (last_close), named as
    plan_exit names a level: the first name with that price."""
    entry = Decimal(levels["last_close"])
    out, seen = [], {entry}
    for name, text in levels.items():
        price = Decimal(text)
        if price not in seen:
            seen.add(price)
            out.append((name, price))
    return out


def menu(symbol: str, bars: Sequence[CachedBar], now: datetime,
         limits: Limits) -> tuple[list[dict], str | None]:
    """Every valid plan the tools offer at `now` from the session's bars completed by then,
    each at its suggested multiple, with its labels; or ([], why none)."""
    done = [b for b in bars if b.ts + ONE_MINUTE <= now]
    if not done:
        return [], "no completed bar yet"
    summary = summarize(_tool_bars(done))
    levels = price_levels(summary)
    if "last_close" not in levels:
        return [], "no last close"
    entry = Decimal(levels["last_close"])
    atr = Decimal(summary["atr"]) if summary.get("atr") is not None else None
    atr5 = Decimal(summary["atr_5m"]) if summary.get("atr_5m") is not None else None
    provisional = summary.get("atr_5m_provisional") is True
    kw = {"atr": atr, "atr_5m": atr5, "atr_5m_provisional": provisional,
          "session_day": now.astimezone(NY).date()}
    vwap = Decimal(levels["vwap"]) if "vwap" in levels else None
    opening = summary.get("opening_range")
    or_prices = {Decimal(levels[n]) for n in ("or_low", "or_high") if n in levels}
    tries: list[tuple[str, str, Decimal | None]] = [("orb", "or_low", None)]
    tries += [("level", name, price) for name, price in level_tries(levels)]
    plans = []
    for setup, structure, level in tries:
        if setup == "level" and level in or_prices and opening_range_gap_error(opening,
                                                                               limits):
            continue  # #14: a gappy opening range's prices are refused as levels too

        def plan_at(multiple: Decimal | None, setup=setup, level=level) -> dict:
            if setup == "orb":
                return exit_plan("orb", entry, limits, opening_range=opening,
                                 reward_multiple=multiple, **kw)
            return exit_plan("level", entry, limits, level=level, reward_multiple=multiple,
                             **kw)
        first = plan_at(None)
        if first.get("ok") is not True:
            continue
        labels = plan_labels(entry=Decimal(first["entry"]),
                             risk_per_share=Decimal(first["risk_per_share"]), vwap=vwap,
                             atr_5m=atr5, atr_5m_provisional=provisional,
                             structure_level=structure, limits=limits)
        final = plan_at(Decimal(labels["suggested_multiple"]))
        if final.get("ok") is True:
            plans.append({**final, "setup": setup, "structure": structure, "labels": labels,
                          "symbol": symbol})
    return plans, (None if plans else "no valid plan")


def choose(plans: Sequence[dict]) -> tuple[dict | None, str | None]:
    """B0's pick (module docstring), or (None, why)."""
    if not plans:
        return None, "no valid plan"
    fresh = [p for p in plans if p["labels"].get("extended") is False]
    if not fresh:
        return None, "PASS: every plan extended or its extension unknown"
    order = {"orb": 0, "level": 1}
    return min(fresh, key=lambda p: (-Decimal(p["labels"]["suggested_multiple"]),
                                     p["labels"].get("stop_within_max_width") is not True,
                                     Decimal(p["risk_per_share"]), order[p["setup"]],
                                     str(p["structure"]))), None


# ---- the fill simulation -------------------------------------------------------------

@dataclass(frozen=True)
class Exit:
    at: datetime  # the exit bar's start
    price: Decimal
    reason: str  # stop, target, flatten


def simulate(bars: Sequence[CachedBar], sent_at: datetime, limit: Decimal, stop: Decimal,
             target: Decimal, day: date, limits: Limits,
             basis: str = CLOSE) -> tuple[CachedBar | None, Exit | None]:
    """(the fill bar, the exit) of a long bracket sent at `sent_at` (module docstring).
    `basis` prices a flat-by exit (barcache.flat_by_price): CLOSE, or OPEN for the
    sensitivity line.
    (None, None) when no bar starts within ENTRY_TTL of `sent_at` (and before the flat-by),
    or that bar does not trade at or below the limit;
    (fill bar, None) when the bars hold no flat-by exit."""
    flat_at = flat_by_time(day, limits)
    nxt = next((b for b in bars if b.ts >= sent_at), None)
    if nxt is None or nxt.ts >= flat_at or nxt.ts >= sent_at + ENTRY_TTL or nxt.low > limit:
        return None, None
    for b in bars:
        if b.ts < nxt.ts:
            continue
        if b.ts >= flat_at:
            break
        if b.low <= stop:  # the fill bar's open came before the fill: the stop price
            return nxt, Exit(b.ts, stop if b is nxt else min(stop, b.open), "stop")
        if b is not nxt and b.high > target:
            return nxt, Exit(b.ts, target, "target")
    last = flat_by_exit(bars, day, limits, after=nxt.ts)
    return nxt, (Exit(last.ts, flat_by_price(last, day, limits, basis), "flatten")
                 if last is not None else None)


def money(shares: int, entry: Decimal, stop: Decimal, fill: Decimal, exit_price: Decimal,
          day: date, fees: FeeSchedule) -> tuple[Decimal, Decimal, Decimal]:
    """(gross, net, R net) of a long trade: gross rounded down to the cent, as tools.realized
    does; sell fees as in the ledger (evals.costs); R = net / (shares x (entry - stop))."""
    qty = Decimal(shares)
    gross = (qty * (exit_price - fill)).quantize(CENT, ROUND_FLOOR)
    net = gross - fees.sell_fees(day, qty, exit_price)
    return gross, net, (net / (qty * (entry - stop))).quantize(PLACES, ROUND_HALF_EVEN)


# ---- the cycles ----------------------------------------------------------------------

def cycle_scans(entries: Iterable[dict], limits: Limits) -> list[tuple[datetime, list[str]]]:
    """(time, candidates) of every recorded cycle scan (module docstring), oldest first."""
    out = []
    for e in entries:
        if e.get("status") != "run_day_scan" or e.get("ok") is False:
            continue
        at, cands = aware(e.get("at")), e.get("candidates")
        if at is None or not isinstance(cands, list):
            continue
        local = at.astimezone(NY)
        try:
            start, end, _flat = day_times(local.date(), limits)
        except CalendarError:
            continue
        if session(local.date()) is None or not start <= local.time() < end:
            continue
        syms = [c.strip().upper() for c in cands if isinstance(c, str) and c.strip()]
        out.append((at, syms))
    out.sort(key=lambda c: c[0])
    return [c for i, c in enumerate(out)
            if i + 1 == len(out) or out[i + 1][0] - c[0] >= PRE_SCAN_GAP]


@dataclass(frozen=True)
class Picks:
    evaluations: list[tuple[date, datetime, str]]  # (day, cycle time, symbol), in order
    days: int
    cycles: int
    capped: int  # candidates left out by the daily decision cap


def skipped(entries: Iterable[dict]) -> dict[tuple[date, str], datetime]:
    """When the day first skipped each symbol (a `skipped` entry, #170), by (New York day,
    symbol): run_day picks it in that cycle, but it is no decision, and it is not picked
    again that day."""
    out: dict[tuple[date, str], datetime] = {}
    for e in entries:
        when = aware(e.get("checked_at")) or aware(e.get("at"))
        if e.get("status") == "skipped" and isinstance(e.get("symbol"), str) and when:
            key = (when.astimezone(NY).date(), e["symbol"].strip().upper())
            out[key] = min(out.get(key, when), when)
    return out


def picks(entries: Iterable[dict], limits: Limits, *, per_cycle: int = PER_CYCLE,
          max_decisions: int = MAX_DECISIONS) -> Picks:
    """The candidates B0 evaluates, from the journal alone (module docstring): per cycle the
    first `per_cycle` not yet evaluated that day, at most `max_decisions` a day. evals.bars
    --baseline fetches exactly these symbols' minute bars."""
    entries = list(entries)
    skip = skipped(entries)
    by_day: dict[date, list[tuple[datetime, list[str]]]] = {}
    for at, syms in cycle_scans(entries, limits):
        by_day.setdefault(at.astimezone(NY).date(), []).append((at, syms))
    out: list[tuple[date, datetime, str]] = []
    cycles = capped = 0
    for day, day_cycles in sorted(by_day.items()):
        decided: set[str] = set()
        for at, cands in day_cycles:
            cycles += 1
            fresh = [s for s in cands if s not in decided
                     and not ((day, s) in skip and skip[(day, s)] <= at)]
            for symbol in fresh[:per_cycle]:
                if (day, symbol) in skip:  # skipped in this cycle: its slot, no decision
                    decided.add(symbol)
                    continue
                if len(decided) >= max_decisions:
                    capped += 1
                    continue
                decided.add(symbol)
                out.append((day, at, symbol))
    return Picks(out, len(by_day), cycles, capped)


def recorded_gates(entries: Iterable[dict]) -> dict[tuple[date, str], str]:
    """The non-CLEAR event-gate statuses decisions recorded, by (New York day, symbol)."""
    out = {}
    for e in entries:
        gate, when = e.get("gate"), aware(e.get("checked_at"))
        if isinstance(gate, dict) and when is not None and isinstance(e.get("symbol"), str) \
                and gate.get("status") not in (None, "CLEAR"):
            out[(when.astimezone(NY).date(), e["symbol"].strip().upper())] = \
                str(gate["status"])
    return out


def assumed_clear(symbol: str, now: datetime) -> dict:
    """The event gate B0 assumes for a candidate (no full result is recorded for it)."""
    return {"status": "CLEAR", "symbol": symbol, "checked_at": now.isoformat(),
            "reason": "assumed by the evals baseline (B0)", "findings": [],
            "earnings": {"status": "CLEAR"}, "halt": {"status": "CLEAR"}}


@dataclass
class Result:
    trades: list[dict] = field(default_factory=list)
    refused: dict[str, int] = field(default_factory=dict)
    evaluated: set[tuple[date, str]] = field(default_factory=set)
    assumed_gates: int = 0
    cycles: int = 0
    days: int = 0
    missing: set = field(default_factory=set)

    def refuse(self, why: str) -> None:
        self.refused[why] = self.refused.get(why, 0) + 1


def day_state(trades: Sequence[dict], sent: int, at: datetime) -> DayState:
    """The day state risk_check sees at `at`, as journal.log builds it from the order
    lifecycle: sent orders; each closed losing trade's gross loss; the open position's
    max_loss; the symbols stopped out."""
    open_ = [t for t in trades if t["exited_at"] + ONE_MINUTE > at]
    closed = [t for t in trades if t not in open_]
    lost = sum((-t["gross_pnl"] for t in closed if t["gross_pnl"] < 0), Decimal(0))
    risk = lost + sum((t["max_loss"] for t in open_), Decimal(0))
    return DayState(trades_today=sent, risk_used_today=risk, open_positions=len(open_),
                    realized_loss_today=lost,
                    stopped_out_symbols=frozenset(t["symbol"] for t in closed
                                                  if t["exit_reason"] == "stop"))


def run(entries: list[dict], cache: BarCache, limits: Limits, fees: FeeSchedule, *,
        per_cycle: int = PER_CYCLE, max_decisions: int = MAX_DECISIONS,
        fill: str = ALLOWANCE, median_slippage: Decimal | None = None,
        basis: str = CLOSE) -> Result:
    """B0 over every recorded cycle scan (module docstring); `basis` prices the flat-by
    exits (CLOSE, or OPEN for the sensitivity line). The basis changes no trade, only the
    flat-by exits' prices: nothing enters after the flat-by."""
    chosen = picks(entries, limits, per_cycle=per_cycle, max_decisions=max_decisions)
    res = Result(days=chosen.days, cycles=chosen.cycles)
    if chosen.capped:
        res.refused[CAPPED] = chosen.capped
    gates = recorded_gates(entries)
    day_trades: list[dict] = []
    sent, current = 0, None
    for day, at, symbol in chosen.evaluations:
        if day != current:
            day_trades, sent, current = [], 0, day
        res.evaluated.add((day, symbol))
        trade, why = _evaluate(symbol, day, at, cache, limits, fees, gates, day_trades,
                               sent, res, fill, median_slippage, basis)
        if why == "sent":
            sent += 1
        elif why is not None:
            res.refuse(why)
        if trade is not None:
            day_trades.append(trade)
            res.trades.append(trade)
    return res


def _evaluate(symbol: str, day: date, at: datetime, cache: BarCache, limits: Limits,
              fees: FeeSchedule, gates: Mapping, day_trades: Sequence[dict], sent: int,
              res: Result, fill: str, median_slippage: Decimal | None,
              basis: str = CLOSE) -> tuple[dict | None, str | None]:
    """One B0 decision: (the trade or None, why no trade, or "sent" for a sent order)."""
    try:
        bars = cache.minute(symbol, day)
    except MissingBars as exc:
        res.missing.add((exc.timeframe, exc.symbol, exc.day))
        return None, "bars missing from the cache"
    plans, why = menu(symbol, bars, at, limits)
    plan, why = choose(plans) if plans else (None, why)
    if plan is None:
        return None, str(why)
    entry, stop, target = (Decimal(plan[k]) for k in ("entry", "stop", "target"))
    allowance = minimum_allowance(entry, limits)
    sized = size_position(Plan(symbol, entry, stop, target), limits, slippage=allowance)
    if sized.get("ok") is not True:
        return None, f"size: {sized.get('reason')}"
    if (day, symbol) in gates:
        return None, f"event gate {gates[(day, symbol)]} (recorded)"
    res.assumed_gates += 1
    verdict = check_order(sized["order"], limits, day_state(day_trades, sent, at), at,
                          assumed_clear(symbol, at))
    if verdict.get("verdict") != "PASS":
        reasons = verdict.get("reasons") or ["blocked"]
        return None, f"risk_check: {str(reasons[0])[:100]}"
    shares = int(sized["shares"])
    fill_bar, out = simulate(bars, at, entry + allowance, stop, target, day, limits, basis)
    if fill_bar is None:
        res.refuse("sent, no fill: the next bar did not trade at or below the limit")
        return None, "sent"
    if out is None:
        res.refuse("sent and filled, but no flat-by exit in the bars")
        return None, "sent"
    slip = allowance if fill == ALLOWANCE or median_slippage is None \
        else min(max(median_slippage, Decimal(0)), allowance)
    price = entry + slip
    gross, net, r_net = money(shares, entry, stop, price, out.price, day, fees)
    return {"day": day, "cycle_at": at, "symbol": symbol, "setup": plan["setup"],
            "structure": plan["structure"], "multiple": Decimal(plan["reward_to_risk"]),
            "entry": entry, "stop": stop, "target": target, "shares": shares,
            "max_loss": Decimal(str(sized["max_loss"])), "fill": price,
            "filled_at": fill_bar.ts, "exit": out.price, "exit_reason": out.reason,
            "exited_at": out.at, "gross_pnl": gross, "net_pnl": net, "r_net": r_net,
            "atr_5m_provisional": plan["labels"].get("atr_5m_provisional")}, "sent"


# ---- the report ----------------------------------------------------------------------

def agent_candidates(entries: Iterable[dict]) -> set[tuple[date, str]]:
    """(New York day, symbol) of every decision the agents journaled: a PASS, a no_order,
    an approval or a refusal (entries with a run_id, a symbol and a checked_at)."""
    out = set()
    for e in entries:
        when = aware(e.get("checked_at"))
        if e.get("run_id") and isinstance(e.get("symbol"), str) and when is not None \
                and e.get("status") != "skipped":
            out.add((when.astimezone(NY).date(), e["symbol"].strip().upper()))
    return out


def _mean_r(rows: Sequence[Mapping]) -> Decimal | None:
    return ((sum((r["r_net"] for r in rows), Decimal(0)) / len(rows)).quantize(
        PLACES, ROUND_HALF_EVEN) if rows else None)


def _totals(trades: Sequence[dict]) -> dict:
    return {"trades": len(trades),
            "net_pnl": sum((t["net_pnl"] for t in trades), Decimal("0.00")),
            "mean_r": _mean_r(trades)}


def compare(closed: Sequence[Mapping], b0: Result, agent: set[tuple[date, str]],
            **kw) -> dict:
    """The agent vs B0 on the candidates both evaluated (decision 4), leaving out the ones
    whose bars are missing (B0 could not decide them)."""
    missing = {(d, s) for _tf, s, d in b0.missing}
    both = (agent & b0.evaluated) - missing
    agent_same = [r for r in closed if r.get("r_net") is not None
                  and (r.get("day"), str(r.get("symbol")).upper()) in both]
    b0_same = [t for t in b0.trades if (t["day"], t["symbol"]) in both]
    diff = difference([r["r_net"] for r in agent_same], [t["r_net"] for t in b0_same], **kw)
    return {"candidates": len(both), "agent_n": diff.n, "b0_n": diff.benchmark_n,
            "agent_mean_r": _mean_r(agent_same), "b0_mean_r": _mean_r(b0_same),
            "mean_r_difference": diff.mean,
            "intervals": [asdict(i) for i in diff.intervals]}


def report(entries: list[dict], closed: list[dict], cache: BarCache, limits: Limits,
           fees: FeeSchedule, *, per_cycle: int = PER_CYCLE,
           max_decisions: int = MAX_DECISIONS, **kw) -> dict:
    """B0 at both fill prices, and the agent vs B0 on the candidates both evaluated, at
    both."""
    slips = [r["entry_slippage"] for r in closed if r.get("entry_slippage") is not None]
    median = Decimal(str(statistics.median(slips))) if slips else None
    args = {"per_cycle": per_cycle, "max_decisions": max_decisions}
    worst = run(entries, cache, limits, fees, **args)
    typical = run(entries, cache, limits, fees, fill=MEDIAN, median_slippage=median, **args)
    agent = agent_candidates(entries)
    # the sensitivity line (#363): the same B0 with its flat-by exits at the bar's open
    worst_open = run(entries, cache, limits, fees, basis=OPEN, **args)
    typical_open = run(entries, cache, limits, fees, fill=MEDIAN, median_slippage=median,
                       basis=OPEN, **args)
    return {"days": worst.days, "cycles": worst.cycles, "per_cycle": per_cycle,
            "max_decisions": max_decisions, "evaluated": len(worst.evaluated),
            "limits": {"max_loss_per_trade": limits.max_loss_per_trade,
                       "max_position_value": limits.max_position_value,
                       "max_trades_per_day": limits.max_trades_per_day,
                       "entry_window": [limits.entry_start.strftime("%H:%M"),
                                        limits.entry_end.strftime("%H:%M")],
                       "flat_by": limits.flat_by.strftime("%H:%M")},
            "allowance": _totals(worst.trades), "median_fill": _totals(typical.trades),
            "median_slippage": median, "assumed_gates": worst.assumed_gates,
            "refused": dict(sorted(worst.refused.items(), key=lambda kv: (-kv[1], kv[0]))),
            "trades": worst.trades,
            "vs_agent_at_allowance": compare(closed, worst, agent, **kw),
            "vs_agent_at_median": (compare(closed, typical, agent, **kw)
                                   if median is not None else None),
            "flat_by_open": {
                "allowance": _totals(worst_open.trades),
                "median_fill": _totals(typical_open.trades),
                "flatten_exits": sum(1 for t in worst.trades
                                     if t["exited_at"] == flat_by_time(t["day"], limits)),
                "vs_agent_at_allowance": compare(closed, worst_open, agent, **kw),
                "vs_agent_at_median": (compare(closed, typical_open, agent, **kw)
                                       if median is not None else None)},
            "missing": sorted(worst.missing)}


def sensitivity(fo: Mapping[str, Any]) -> list[str]:
    """The sensitivity line (#363): B0 with its flat-by exits at the flat-by bar's open."""
    def c(v: object) -> str:
        return "-" if v is None else str(v)

    def gap(v: Mapping[str, Any] | None) -> str:
        return "-" if v is None else c(v["mean_r_difference"])

    a, m = fo["allowance"], fo["median_fill"]
    return [f"Sensitivity (#363, not used by any decision): B0's {fo['flatten_exits']} exits "
            "on the flat-by bar at its open instead of its close:",
            f"  at the allowance: net P&L {a['net_pnl']}, mean R {c(a['mean_r'])}; agent - B0 "
            f"{gap(fo['vs_agent_at_allowance'])}",
            f"  at the agent's median fill: net P&L {m['net_pnl']}, mean R "
            f"{c(m['mean_r'])}; agent - B0 {gap(fo['vs_agent_at_median'])}"]


def render(rep: Mapping[str, Any]) -> str:
    def c(v: object) -> str:
        return "-" if v is None else str(v)

    def vs(v: Mapping[str, Any] | None, label: str) -> str:
        if v is None:
            return f"  {label}: no agent fills yet (no median slippage)"
        return (f"  {label}: on the {v['candidates']} candidates both evaluated, agent mean R "
                f"{c(v['agent_mean_r'])} (n {v['agent_n']}), B0 mean R {c(v['b0_mean_r'])} "
                f"(n {v['b0_n']}), difference {c(v['mean_r_difference'])}"
                + "".join(f", {int(Decimal(i['level']) * 100)}% [{i['low']}, {i['high']}]"
                          for i in v["intervals"]))

    a, m, lim = rep["allowance"], rep["median_fill"], rep["limits"]
    median = rep["median_slippage"]
    lines = [f"B0 over {rep['days']} days, {rep['cycles']} cycle scans ({rep['per_cycle']} "
             f"candidates a cycle, at most {rep['max_decisions']} a day): "
             f"{rep['evaluated']} evaluated",
             f"  limits used (today's config, for every day): max loss "
             f"{lim['max_loss_per_trade']}, max position {lim['max_position_value']}, "
             f"{lim['max_trades_per_day']} trades a day, entry window "
             f"{'-'.join(lim['entry_window'])}, flat-by {lim['flat_by']}",
             f"  fills at the allowance (worst case): {a['trades']} trades, net P&L "
             f"{a['net_pnl']}, mean R {c(a['mean_r'])}",
             (f"  fills at the agent's median slippage ({median.quantize(PLACES)}, capped to "
              f"[0, allowance]): {m['trades']} trades, net P&L {m['net_pnl']}, mean R "
              f"{c(m['mean_r'])}") if median is not None
             else "  fills at the agent's median slippage: no agent fills yet",
             f"  event gate assumed CLEAR {rep['assumed_gates']} times (no full result is "
             "recorded for a candidate)",
             "  stops fill at the stop price, with no stop slippage (favours B0)",
             "Agent vs B0 (decision 4):",
             vs(rep["vs_agent_at_median"], "B0 at the agent's median fill (like for like)"),
             vs(rep["vs_agent_at_allowance"], "B0 at the allowance (worst case for B0)"),
             *sensitivity(rep["flat_by_open"]),
             "Why B0 did not trade:"]
    lines += [f"  {n}  {why}" for why, n in rep["refused"].items()] or ["  -"]
    lines.append("B0 trades (fills at the allowance):")
    lines += [f"  {t['day']} {t['cycle_at'].astimezone(NY):%H:%M} {t['symbol']} "
              f"{t['setup']}/{t['structure']} x{t['multiple']}: {t['shares']} at {t['fill']},"
              f" out {t['exit_reason']} {t['exit']}, net {t['net_pnl']}, R {t['r_net']}"
              for t in rep["trades"]] or ["  (none)"]
    if rep["missing"]:
        lines.append(f"Missing from the bar cache: {len(rep['missing'])} files (those "
                     "candidates are left out, also from the comparison). Fetch with "
                     "python -m evals.bars --baseline --fetch.")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Exit codes: 0 done, 2 bad input, 3 done but bars were missing from the cache."""
    p = argparse.ArgumentParser(prog="python -m evals.baseline",
                                description="B0, the rules-only baseline, from a journal "
                                            "copy and the bar cache.")
    p.add_argument("--journal", type=Path, required=True,
                   help="a COPY of decisions.jsonl (never the live journal/)")
    p.add_argument("--records", type=Path, default=None)
    p.add_argument("--config", type=Path, default=None, help="evals config (fee rates)")
    p.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    p.add_argument("--feed", choices=("sip", "iex"), default="sip")
    p.add_argument("--per-cycle", type=int, default=PER_CYCLE)
    p.add_argument("--max-decisions", type=int, default=MAX_DECISIONS)
    p.add_argument("--json", type=Path, default=None)
    args = p.parse_args(argv)
    if args.per_cycle < 1 or args.max_decisions < 1:
        p.error("--per-cycle and --max-decisions must be at least 1")
    try:
        limits = load_limits()
    except (OSError, ValueError) as exc:
        print(f"evals.baseline: the limits cannot be read ({type(exc).__name__})",
              file=sys.stderr)
        return 2
    if limits.trading_enabled is not True or limits.paper is not True:
        print("evals.baseline: the limits say trading_enabled is not true (or config/STOP is "
              "set) or paper is not true: risk_check would refuse every B0 candidate. Run it "
              "where the limits allow paper trading.", file=sys.stderr)
        return 2
    try:
        fees, _ = load_fees(args.config)
        source = load(args.journal, args.records)
        ledger = build(source, fees)
        rep = report(source.entries, ledger.closed, BarCache(args.cache, args.feed), limits,
                     fees, per_cycle=args.per_cycle, max_decisions=args.max_decisions)
        if args.json:
            write_text(args.json, to_json(rep))
    except EvalsError as exc:
        print(f"evals.baseline: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(render(rep))
    return 3 if rep["missing"] else 0


if __name__ == "__main__":
    sys.exit(main())
