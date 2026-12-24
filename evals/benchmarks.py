"""Buy-and-hold benchmarks and MAE / MFE (#334 section 2 and decision 2, Phase 6 PR 3).

    python -m evals.benchmarks --journal <copy of decisions.jsonl> [--cache evals/cache]

Reads bars from the local cache only (python -m evals.bars fetches them); no request here.

  - H1, SPY close-to-close (decision 2: the benchmark that binds): on each trading day the
    agent ran (run_day_start), the account capital in SPY from the previous session's close
    to the day's close: capital x (close / previous close - 1). The same capital each day,
    like the account the agent trades. Total = the sum over the days;
  - H1 intraday (a diagnostic only): the same capital in SPY from the first price at the
    entry window's start (09:45) to the last close before the flat-by;
  - H2, same-symbol hold: each closed trade's filled shares bought at the actual fill and
    held to the last close before the flat-by, no stop, no target, minus the same sell fees;
  - MAE and MFE (evals.excursion) for each closed trade.
Capital, entry window and flat-by come from the limits (config/limits.json, or --capital).
Money in Decimal, P&L rounded to the cent.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict
from datetime import date, datetime, time
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

from evals.barcache import (
    DEFAULT_CACHE,
    NY,
    BarCache,
    MissingBars,
    bar_at,
    last_close_before,
    previous_session,
    session,
)
from evals.costs import FeeSchedule, load_fees
from evals.excursion import excursion
from evals.source import EvalsError, dec, load, to_json, write_text
from evals.stats import daily_differences, summarize
from evals.trades import build
from tools.config import load_limits

BENCHMARK = "SPY"
CENTS = Decimal("0.01")


def cents(value: Decimal) -> Decimal:
    return value.quantize(CENTS, rounding=ROUND_HALF_EVEN)


def trading_days(entries: Iterable[dict]) -> list[date]:
    """The New York days run_day started on (run_day_start's "day"), oldest first."""
    days = set()
    for e in entries:
        if e.get("status") == "run_day_start" and isinstance(e.get("day"), str):
            try:
                days.add(date.fromisoformat(e["day"]))
            except ValueError:
                continue
    return sorted(days)


class Missing:
    """The bar files a report needed and the cache did not hold."""

    def __init__(self) -> None:
        self.items: set[tuple[str, str, date]] = set()

    def add(self, exc: MissingBars) -> None:
        self.items.add((exc.timeframe, exc.symbol, exc.day))


def h1_close_to_close(cache: BarCache, days: Sequence[date], capital: Decimal,
                      missing: Missing) -> dict[date, Decimal]:
    """SPY close-to-close P&L on `capital`, by trading day."""
    out = {}
    for d in days:
        if session(d) is None:
            continue
        try:
            prev, close = cache.close(BENCHMARK, previous_session(d)), cache.close(BENCHMARK, d)
        except MissingBars as exc:
            missing.add(exc)
            continue
        out[d] = cents(capital * (close / prev - 1))
    return out


def _at(day: date, when: time) -> datetime:
    return datetime.combine(day, when, tzinfo=NY)


def h1_intraday(cache: BarCache, days: Sequence[date], capital: Decimal, start: time,
                flat_by: time, missing: Missing) -> dict[date, Decimal]:
    """SPY from the first price at `start` to the last close before `flat_by`, on
    `capital`, by trading day (a diagnostic)."""
    out = {}
    for d in days:
        try:
            bars = cache.minute(BENCHMARK, d)
        except MissingBars as exc:
            missing.add(exc)
            continue
        first, last = bar_at(bars, _at(d, start)), last_close_before(bars, _at(d, flat_by))
        if first is not None and last is not None and last.ts >= first.ts:
            out[d] = cents(capital * (last.close / first.open - 1))
    return out


def h2_same_symbol(row: Mapping[str, Any], cache: BarCache, flat_by: time,
                   fees: FeeSchedule, missing: Missing) -> Decimal | None:
    """The trade's filled shares, bought at its fill, held to the last close before the
    flat-by, minus the sell fees there. None without the bars."""
    day, fill, qty = row.get("day"), row.get("fill_avg"), row.get("filled_qty")
    if not isinstance(day, date) or fill is None or not qty:
        return None
    try:
        bars = cache.minute(row["symbol"], day)
    except MissingBars as exc:
        missing.add(exc)
        return None
    last = last_close_before(bars, _at(day, flat_by))
    if last is None:
        return None
    shares = Decimal(qty)
    return cents(shares * (last.close - fill)) - fees.sell_fees(day, shares, last.close)


def trade_excursion(row: Mapping[str, Any], cache: BarCache,
                    missing: Missing) -> dict | None:
    day, start, end = row.get("day"), row.get("filled_at"), row.get("exited_at")
    if not isinstance(day, date) or start is None or end is None or row.get("fill_avg") is None:
        return None
    try:
        bars = cache.minute(row["symbol"], start.astimezone(NY).date())
    except MissingBars as exc:
        missing.add(exc)
        return None
    return excursion(bars, row["fill_avg"], row.get("risk_per_share"), start, end)


def report(source_entries: list[dict], closed: list[dict], cache: BarCache,
           fees: FeeSchedule, capital: Decimal, start: time, flat_by: time,
           *, seed: int | None = None, resamples: int | None = None) -> dict:
    """Everything the command prints, as data."""
    missing = Missing()
    days = trading_days(source_entries)
    trades = []
    for r in closed:
        x = trade_excursion(r, cache, missing) or {}
        h2 = h2_same_symbol(r, cache, flat_by, fees, missing)
        trades.append({"day": r.get("day"), "symbol": r.get("symbol"),
                       "approved_by": r.get("approved_by"), "net_pnl": r.get("net_pnl"),
                       "mae_r": x.get("mae_r"), "mfe_r": x.get("mfe_r"), "h2_pnl": h2,
                       "vs_h2": (r["net_pnl"] - h2 if h2 is not None
                                 and r.get("net_pnl") is not None else None)})
    h1 = h1_close_to_close(cache, days, capital, missing)
    intraday = h1_intraday(cache, days, capital, start, flat_by, missing)
    agent_by_day: dict[date, Decimal] = {}
    for r in closed:
        if isinstance(r.get("day"), date) and r.get("net_pnl") is not None:
            agent_by_day[r["day"]] = agent_by_day.get(r["day"], Decimal(0)) + r["net_pnl"]
    scored_days = [d for d in days if d in h1]
    kw = {k: v for k, v in (("seed", seed), ("resamples", resamples)) if v is not None}
    diff = summarize(daily_differences(agent_by_day, h1, scored_days), **kw)
    return {
        "capital": capital, "days": days, "trades": trades,
        "agent_total": sum((agent_by_day.get(d, Decimal(0)) for d in scored_days),
                           Decimal("0.00")),
        "h1_total": sum(h1.values(), Decimal("0.00")), "h1_by_day": h1,
        "h1_intraday_total": sum(intraday.values(), Decimal("0.00")),
        "h1_intraday_by_day": intraday,
        "h1_days": len(h1),
        "daily_vs_h1": {"n": diff.n, "mean": diff.mean,
                        "intervals": [asdict(i) for i in diff.intervals]},
        "h2_total": sum((t["h2_pnl"] for t in trades if t["h2_pnl"] is not None),
                        Decimal("0.00")),
        "missing": sorted(missing.items),
    }


def render(rep: Mapping[str, Any]) -> str:
    def c(v: object) -> str:
        return "-" if v is None else str(v)

    lines = ["Closed trades: net P&L, MAE / MFE (R), and H2 (the same shares held to the "
             "flat-by):"]
    for t in rep["trades"]:
        lines.append(f"  {c(t['day'])} {t['symbol']} ({t['approved_by']}): net {c(t['net_pnl'])}"
                     f", MAE {c(t['mae_r'])}, MFE {c(t['mfe_r'])}, H2 {c(t['h2_pnl'])}, "
                     f"vs H2 {c(t['vs_h2'])}")
    if not rep["trades"]:
        lines.append("  (none)")
    dv = rep["daily_vs_h1"]
    ci = "; ".join(f"{int(i['level'] * 100)}% [{i['low']}, {i['high']}]"
                   for i in dv["intervals"])
    lines += [
        f"Trading days {len(rep['days'])} (SPY scored on {rep['h1_days']}), capital "
        f"{rep['capital']}:",
        f"  agent net P&L {rep['agent_total']} vs H1 SPY close-to-close {rep['h1_total']} "
        "(decision 2: the benchmark that binds)",
        f"  mean daily difference (agent - H1) {c(dv['mean'])} over {dv['n']} days"
        + (f", {ci}" if ci else ""),
        f"  H1 intraday, 09:45 to the flat-by (diagnostic): {rep['h1_intraday_total']}",
        f"  H2 total over the closed trades: {rep['h2_total']}",
    ]
    if rep["missing"]:
        lines.append(f"Missing from the bar cache: {len(rep['missing'])} files (those trades "
                     "and days are left out). Fetch with python -m evals.bars --fetch.")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Exit codes: 0 done, 2 bad input, 3 done but bars were missing from the cache."""
    p = argparse.ArgumentParser(prog="python -m evals.benchmarks",
                                description="SPY and same-symbol buy-and-hold, MAE and MFE.")
    p.add_argument("--journal", type=Path, required=True,
                   help="a COPY of decisions.jsonl (never the live journal/)")
    p.add_argument("--records", type=Path, default=None)
    p.add_argument("--config", type=Path, default=None, help="evals config (fee rates)")
    p.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    p.add_argument("--feed", choices=("sip", "iex"), default="sip")
    p.add_argument("--capital", type=str, default=None,
                   help="the capital for H1 (default: the limits' account_cash)")
    p.add_argument("--json", type=Path, default=None)
    args = p.parse_args(argv)
    try:
        limits = load_limits()
    except (OSError, ValueError) as exc:
        print(f"evals.benchmarks: the limits cannot be read ({type(exc).__name__})",
              file=sys.stderr)
        return 2
    capital = dec(args.capital) if args.capital is not None else limits.account_cash
    if capital is None or capital <= 0:
        print("evals.benchmarks: --capital must be a positive amount", file=sys.stderr)
        return 2
    try:
        fees, _ = load_fees(args.config)
        source = load(args.journal, args.records)
        ledger = build(source, fees)
        rep = report(source.entries, ledger.closed, BarCache(args.cache, args.feed), fees,
                     capital, limits.entry_start, limits.flat_by)
        if args.json:
            write_text(args.json, to_json(rep))
    except EvalsError as exc:
        print(f"evals.benchmarks: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(render(rep))
    return 3 if rep["missing"] else 0


if __name__ == "__main__":
    sys.exit(main())
