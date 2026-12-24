"""Buy-and-hold benchmarks and MAE / MFE (#334 section 2 and decision 2, Phase 6 PR 3).

    python -m evals.benchmarks --journal <copy of decisions.jsonl> [--cache evals/cache]

Reads bars from the local cache only (python -m evals.bars fetches them); no request here.

The days (pre-registered): a day counts for every benchmark only when run_day ran at least one
scan cycle in the entry window that day (a run_day_scan entry at or after that day's
entry-window start). A held day stops before any scan, and a day with new entries stopped
(config/STOP or trading_enabled false) runs no cycle scan, so both are no-trade days for every
benchmark too (#334 section 2). Agent trades on a day that does not count are reported apart.

  - H1, SPY close-to-close (decision 2: the benchmark that binds): on each counted day, the
    account capital in SPY from the previous session's close to the day's close: capital x
    (close / previous close - 1). The same capital each day, like the account the agent
    trades; the total is the sum over the days. PRICE return only: the bars are unadjusted
    (adjustment=raw), so dividends are not included (about 1.2% a year for SPY, in the
    agent's favour);
  - H1 intraday (a diagnostic only): the same capital in SPY from the first price at the
    day's entry-window start to its flat-by exit;
  - H2, same-symbol hold: each closed trade's filled shares bought at the actual fill and
    held to the flat-by exit, no stop, no target, minus the same sell fees;
  - MAE and MFE (evals.excursion) for each closed trade.
The flat-by exit (barcache.flat_by_exit): the close of the bar starting at the day's flat-by
(12:55 on an early close), else of the last bar before it. Capital and the entry window come
from the limits (config/limits.json; --capital overrides the capital): TODAY's limits, for
every day in the copy, so if the entry window or the flat-by changed, earlier days are
counted and exited by the current times. The close is kept as pre-registered (#363); H1
intraday and H2 are also shown with the flat-by exit at the flat-by bar's OPEN, a sensitivity
line that no decision uses. A trade held overnight (filled on one day, closed on
a later one) gets no H2 and no MAE / MFE (counted in held_overnight). Money in Decimal, P&L
rounded to the cent.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

from evals.barcache import (
    CLOSE,
    DEFAULT_CACHE,
    NY,
    OPEN,
    BarCache,
    MissingBars,
    bar_at,
    flat_by_exit,
    flat_by_price,
    previous_session,
    session,
)
from evals.costs import FeeSchedule, load_fees
from evals.excursion import excursion
from evals.source import EvalsError, aware, dec, load, to_json, write_text
from evals.stats import daily_differences, summarize
from evals.trades import build
from tools.config import Limits, load_limits
from tools.market_calendar import CalendarError, day_times

BENCHMARK = "SPY"
CENTS = Decimal("0.01")


def cents(value: Decimal) -> Decimal:
    return value.quantize(CENTS, rounding=ROUND_HALF_EVEN)


def active_days(entries: Iterable[dict], limits: Limits) -> list[date]:
    """The days that count (module docstring): a run_day_scan at or after the day's
    entry-window start. Oldest first."""
    days = set()
    for e in entries:
        at = aware(e.get("at")) if e.get("status") == "run_day_scan" else None
        if at is None:
            continue
        local = at.astimezone(NY)
        try:
            start = day_times(local.date(), limits)[0]
        except CalendarError:
            continue
        if session(local.date()) is not None and local.time() >= start:
            days.add(local.date())
    return sorted(days)


class Missing:
    """The bar files a report needed and the cache did not hold."""

    def __init__(self) -> None:
        self.items: set[tuple[str, str, date]] = set()

    def add(self, exc: MissingBars) -> None:
        self.items.add((exc.timeframe, exc.symbol, exc.day))


def h1_close_to_close(cache: BarCache, days: Sequence[date], capital: Decimal,
                      missing: Missing) -> dict[date, Decimal]:
    """SPY close-to-close P&L on `capital`, by counted day."""
    out = {}
    for d in days:
        try:
            prev, close = cache.close(BENCHMARK, previous_session(d)), cache.close(BENCHMARK, d)
        except MissingBars as exc:
            missing.add(exc)
            continue
        out[d] = cents(capital * (close / prev - 1))
    return out


def h1_intraday(cache: BarCache, days: Sequence[date], capital: Decimal, limits: Limits,
                missing: Missing, basis: str = CLOSE) -> dict[date, Decimal]:
    """SPY from the first price at the entry-window start to the flat-by exit, on
    `capital`, by counted day (a diagnostic). `basis` prices the flat-by exit
    (barcache.flat_by_price)."""
    out = {}
    for d in days:
        try:
            bars = cache.minute(BENCHMARK, d)
        except MissingBars as exc:
            missing.add(exc)
            continue
        first = bar_at(bars, datetime.combine(d, day_times(d, limits)[0], tzinfo=NY))
        last = flat_by_exit(bars, d, limits, after=first.ts if first else None)
        if first is not None and last is not None:
            out[d] = cents(capital * (flat_by_price(last, d, limits, basis) / first.open - 1))
    return out


def overnight(row: Mapping[str, Any]) -> bool:
    """Filled on one New York day and closed on a later one."""
    filled, day = row.get("filled_at"), row.get("day")
    return isinstance(filled, datetime) and isinstance(day, date) and \
        filled.astimezone(NY).date() != day


def h2_same_symbol(row: Mapping[str, Any], cache: BarCache, limits: Limits,
                   fees: FeeSchedule, missing: Missing,
                   basis: str = CLOSE) -> Decimal | None:
    """The trade's filled shares, bought at its fill, held to the flat-by exit, minus the
    sell fees there. None without the bars, or without an exit bar after the fill. `basis`
    prices the flat-by exit (barcache.flat_by_price)."""
    day, fill, qty = row.get("day"), row.get("fill_avg"), row.get("filled_qty")
    if not isinstance(day, date) or fill is None or not qty or overnight(row):
        return None
    try:
        bars = cache.minute(row["symbol"], day)
    except MissingBars as exc:
        missing.add(exc)
        return None
    last = flat_by_exit(bars, day, limits, after=row.get("filled_at"))
    if last is None:
        return None
    shares, price = Decimal(qty), flat_by_price(last, day, limits, basis)
    return cents(shares * (price - fill)) - fees.sell_fees(day, shares, price)


def trade_excursion(row: Mapping[str, Any], cache: BarCache,
                    missing: Missing) -> dict | None:
    start, end = row.get("filled_at"), row.get("exited_at")
    if start is None or end is None or row.get("fill_avg") is None or overnight(row):
        return None
    try:
        bars = cache.minute(row["symbol"], start.astimezone(NY).date())
    except MissingBars as exc:
        missing.add(exc)
        return None
    return excursion(bars, row["fill_avg"], row.get("risk_per_share"), start, end)


def report(source_entries: list[dict], closed: list[dict], cache: BarCache,
           fees: FeeSchedule, capital: Decimal, limits: Limits,
           *, seed: int | None = None, resamples: int | None = None) -> dict:
    """Everything the command prints, as data."""
    missing = Missing()
    days = active_days(source_entries, limits)
    trades = []
    for r in closed:
        x = trade_excursion(r, cache, missing) or {}
        h2 = h2_same_symbol(r, cache, limits, fees, missing)
        h2_open = h2_same_symbol(r, cache, limits, fees, missing, OPEN)
        trades.append({"day": r.get("day"), "symbol": r.get("symbol"),
                       "approved_by": r.get("approved_by"), "net_pnl": r.get("net_pnl"),
                       "mae_r": x.get("mae_r"), "mfe_r": x.get("mfe_r"), "h2_pnl": h2,
                       "h2_pnl_at_open": h2_open,
                       "vs_h2": (r["net_pnl"] - h2 if h2 is not None
                                 and r.get("net_pnl") is not None else None),
                       "filled_at_from": r.get("filled_at_from")})
    h1 = h1_close_to_close(cache, days, capital, missing)
    intraday = h1_intraday(cache, days, capital, limits, missing)
    intraday_open = h1_intraday(cache, days, capital, limits, missing, OPEN)
    agent_by_day: dict[date, Decimal] = {}
    outside = []
    for r in closed:
        if not isinstance(r.get("day"), date) or r.get("net_pnl") is None:
            continue
        if r["day"] not in days:
            outside.append(r)
            continue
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
        # the sensitivity line (#363): the flat-by exit at the flat-by bar's open
        "flat_by_open": {
            "h1_intraday_total": sum(intraday_open.values(), Decimal("0.00")),
            "h2_total": sum((t["h2_pnl_at_open"] for t in trades
                             if t["h2_pnl_at_open"] is not None), Decimal("0.00"))},
        "held_overnight": sum(1 for r in closed if overnight(r)),
        "outside_days": {"trades": len(outside),
                         "net_pnl": sum((r["net_pnl"] for r in outside), Decimal("0.00"))},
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
        f"Counted days {len(rep['days'])} (SPY scored on {rep['h1_days']}), capital "
        f"{rep['capital']}:",
        f"  agent net P&L {rep['agent_total']} vs H1 SPY close-to-close {rep['h1_total']} "
        "(decision 2: the benchmark that binds; price return, no dividends)",
        f"  mean daily difference (agent - H1) {c(dv['mean'])} over {dv['n']} days"
        + (f", {ci}" if ci else ""),
        f"  H1 intraday, entry-window start to the flat-by (diagnostic): "
        f"{rep['h1_intraday_total']}",
        f"  H2 total over all closed trades (counted days or not): {rep['h2_total']}",
        f"  sensitivity (#363, not used by any decision), the flat-by exit at the flat-by "
        f"bar's open: H1 intraday {rep['flat_by_open']['h1_intraday_total']}, H2 total "
        f"{rep['flat_by_open']['h2_total']}",
    ]
    if rep["held_overnight"]:
        lines.append(f"  {rep['held_overnight']} trades held overnight: no H2, no MAE / MFE")
    if rep["outside_days"]["trades"]:
        lines.append(f"  left out: {rep['outside_days']['trades']} agent trades (net "
                     f"{rep['outside_days']['net_pnl']}) on days that do not count")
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
                     capital, limits)
        if args.json:
            write_text(args.json, to_json(rep))
    except EvalsError as exc:
        print(f"evals.benchmarks: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(render(rep))
    return 3 if rep["missing"] else 0


if __name__ == "__main__":
    sys.exit(main())
