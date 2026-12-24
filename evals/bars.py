"""Fetch the bars evals needs into the local cache (#334, Phase 6 PR 3). The ONLY module in
evals/ that reaches the network (tests/test_evals_boundary.py allows it here alone).

    python -m evals.bars --journal <copy of decisions.jsonl>            # list what is missing
    python -m evals.bars --journal <copy of decisions.jsonl> --fetch    # fetch it (Alpaca)

Requests: Alpaca market data only, the flat-fee Algo Trader Plus plan (CLAUDE.md rule 6),
1-minute and daily bars on the `sip` feed (or `iex`). **It runs on real data only after Ivan
adds this tool to rule 6's list of approved market-data tools** (#334 decision 5). Until then
use it without --fetch, which makes no request. It never calls Claude or a paid per-call
source, and nothing on the trading path uses it.

What it fetches, for the journal copy's:
  - closed, open and not-taken trades: the 1-minute bars of their symbol on their day;
  - trading days (run_day_start): SPY's 1-minute bars, and SPY's daily bars for the day and
    the session before it (the buy-and-hold benchmark).
Only what the cache lacks is fetched, at most one request every MIN_INTERVAL_S seconds, with
one retry after an HTTP 429. Keys come from ALPACA_API_KEY / ALPACA_SECRET_KEY (.env), never
printed. Replies go to the git-ignored cache only.
"""
from __future__ import annotations

import argparse
import sys
import time as _time
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from evals.barcache import (
    DAILY,
    DEFAULT_CACHE,
    MINUTE,
    NY,
    BarCache,
    aware,
    check_symbol,
    previous_session,
    session,
)
from evals.baseline import MAX_DECISIONS, PER_CYCLE, agent_candidates, picks
from evals.benchmarks import BENCHMARK, active_days
from evals.costs import load_fees
from evals.source import REPO, EvalsError, load
from evals.trades import build
from pipeline.smoke_common import load_dotenv
from tools.bars import fetch_bars
from tools.config import Limits, load_limits

MIN_INTERVAL_S = 0.35
RETRY_WAIT_S = 10.0
Need = tuple[str, str, date]  # (timeframe, symbol, day)


def needs(entries: list[dict], rows: Iterable[dict], limits: Limits) -> list[Need]:
    """Every cache file the scoring needs: each row's minute bars on its day and on its fill's
    day (they differ for a position held overnight), and SPY's
    minute bars and daily bars (each counted day, evals.benchmarks.active_days, and the
    session before it)."""
    out: set[Need] = set()
    for r in rows:
        if isinstance(r.get("symbol"), str) and isinstance(r.get("day"), date):
            out.add((MINUTE, check_symbol(r["symbol"]), r["day"]))
            filled = r.get("filled_at")
            if isinstance(filled, datetime):
                out.add((MINUTE, check_symbol(r["symbol"]), filled.astimezone(NY).date()))
    for d in active_days(entries, limits):
        out |= {(MINUTE, BENCHMARK, d), (DAILY, BENCHMARK, d),
                (DAILY, BENCHMARK, previous_session(d))}
    return sorted(out, key=lambda n: (n[0], n[1], n[2]))


def baseline_needs(entries: list[dict], limits: Limits, *, per_cycle: int = PER_CYCLE,
                   max_decisions: int = MAX_DECISIONS) -> list[Need]:
    """The minute bars B0 needs (evals.baseline.picks): each candidate it evaluates, on its
    day. Decided from the journal alone, before any bar is read."""
    chosen = picks(entries, limits, per_cycle=per_cycle, max_decisions=max_decisions)
    return sorted({(MINUTE, check_symbol(s), d) for d, _at, s in chosen.evaluations},
                  key=lambda n: (n[0], n[1], n[2]))


def decision_needs(entries: list[dict]) -> list[Need]:
    """The minute bars evals.passes needs: each decision the agents journaled, on its day."""
    return sorted({(MINUTE, check_symbol(s), d) for d, s in agent_candidates(entries)},
                  key=lambda n: (n[0], n[1], n[2]))


class Fetcher(Protocol):
    def bars(self, symbol: str, start: datetime, end: datetime, timeframe: str) -> list: ...


class AlpacaFetcher:
    """tools.bars.fetch_bars, paced, with one retry after an HTTP 429."""

    def __init__(self, feed: str, *, opener: Callable | None = None,
                 sleep: Callable[[float], None] = _time.sleep,
                 clock: Callable[[], float] = _time.monotonic,
                 min_interval_s: float = MIN_INTERVAL_S) -> None:
        self.feed, self._opener = feed, opener
        self._sleep, self._clock, self._min = sleep, clock, min_interval_s
        self._last: float | None = None
        self.requests = 0

    def bars(self, symbol: str, start: datetime, end: datetime, timeframe: str) -> list:
        for attempt in (1, 2):
            if self._last is not None:
                wait = self._min - (self._clock() - self._last)
                if wait > 0:
                    self._sleep(wait)
            self._last = self._clock()
            self.requests += 1
            try:
                reply = fetch_bars(symbol, start, end, timeframe=timeframe, feed=self.feed,
                                   opener=self._opener)
            except RuntimeError as exc:
                if attempt == 1 and str(exc).startswith("HTTP 429"):
                    self._sleep(RETRY_WAIT_S)
                    continue
                raise
            return list(reply.get("bars") or [])
        raise AssertionError("unreachable")  # pragma: no cover


def ny_today(now: datetime | None = None) -> date:
    return (now or datetime.now(NY)).astimezone(NY).date()


def fetch_missing(cache: BarCache, wanted: list[Need], fetcher: Fetcher,
                  today: date) -> int:
    """Fetch what the cache lacks, for days BEFORE `today` (New York) only: a day still in
    progress, or whose daily bar may not be final, is never fetched, so the cache never
    keeps a partial day. Minute bars: one request per (symbol, day); an empty reply for a
    session day (a renamed or delisted symbol, a thin one on iex) is not cached, so the file
    stays missing and the reports say so. A day with no session is cached empty. Daily bars:
    one request per symbol over its days, one file per day that has a bar (a day without one
    stays missing and is asked for again next time). Returns the number of files written."""
    wanted = [n for n in wanted if n[2] < today]
    written = 0
    for tf, symbol, day in wanted:
        if tf != MINUTE or cache.has(tf, symbol, day):
            continue
        hours = session(day)
        raw = [] if hours is None else fetcher.bars(symbol, hours[0], hours[1], MINUTE)
        if hours is not None and not raw:
            continue
        cache.save(MINUTE, symbol, day, raw)
        written += 1
    daily: dict[str, list[date]] = {}
    for tf, symbol, day in wanted:
        if tf == DAILY and not cache.has(tf, symbol, day):
            daily.setdefault(symbol, []).append(day)
    for symbol, days in daily.items():
        start = datetime.combine(min(days), datetime.min.time(), tzinfo=NY)
        end = datetime.combine(max(days) + timedelta(days=1), datetime.min.time(), tzinfo=NY)
        by_day: dict[date, list] = {}
        for item in fetcher.bars(symbol, start, end, DAILY):
            when = aware(item.get("t")) if isinstance(item, dict) else None
            if when is not None:
                by_day.setdefault(when.astimezone(NY).date(), []).append(item)
        for d in days:
            if by_day.get(d):
                cache.save(DAILY, symbol, d, by_day[d])
                written += 1
    return written


def main(argv: list[str] | None = None, *, fetcher: Fetcher | None = None,
         now: datetime | None = None) -> int:
    """Exit codes: 0 nothing missing (or all fetched), 1 a fetch failed, 2 bad input, 3 bars
    are still missing (no --fetch, or a day not over yet, or a reply without that day)."""
    p = argparse.ArgumentParser(prog="python -m evals.bars",
                                description="List, or fetch (--fetch), the bars evals needs.")
    p.add_argument("--journal", type=Path, required=True,
                   help="a COPY of decisions.jsonl (never the live journal/)")
    p.add_argument("--records", type=Path, default=None)
    p.add_argument("--config", type=Path, default=None, help="evals config (fee rates)")
    p.add_argument("--cache", type=Path, default=DEFAULT_CACHE,
                   help="the bar cache folder (default: evals/cache, git-ignored)")
    p.add_argument("--feed", choices=("sip", "iex"), default="sip")
    p.add_argument("--baseline", action="store_true",
                   help="also the minute bars of the candidates B0 evaluates (evals.baseline)")
    p.add_argument("--decisions", action="store_true",
                   help="also every agent decision's day (evals.passes)")
    p.add_argument("--per-cycle", type=int, default=PER_CYCLE,
                   help="with --baseline: as evals.baseline --per-cycle")
    p.add_argument("--max-decisions", type=int, default=MAX_DECISIONS,
                   help="with --baseline: as evals.baseline --max-decisions")
    p.add_argument("--fetch", action="store_true",
                   help="fetch what is missing from Alpaca (flat fee; only after Ivan's "
                        "rule 6 approval of this tool)")
    p.add_argument("--env-file", type=Path, default=None,
                   help="the .env with the Alpaca keys (default: .env at the repo root)")
    args = p.parse_args(argv)
    if args.per_cycle < 1 or args.max_decisions < 1:
        p.error("--per-cycle and --max-decisions must be at least 1")
    try:
        limits = load_limits()
        fees, _ = load_fees(args.config)
        source = load(args.journal, args.records)
        ledger = build(source, fees)
        cache = BarCache(args.cache, args.feed)
        wanted = needs(source.entries, ledger.closed + ledger.open + ledger.not_taken,
                       limits)
        if args.baseline:
            wanted = sorted(set(wanted) | set(baseline_needs(
                source.entries, limits, per_cycle=args.per_cycle,
                max_decisions=args.max_decisions)), key=lambda n: (n[0], n[1], n[2]))
        if args.decisions:
            wanted = sorted(set(wanted) | set(decision_needs(source.entries)),
                            key=lambda n: (n[0], n[1], n[2]))
        missing = [n for n in wanted if not cache.has(*n)]
    except (EvalsError, OSError, ValueError) as exc:
        print(f"evals.bars: {exc}", file=sys.stderr)
        return 2
    today = ny_today(now)
    later = [n for n in missing if n[2] >= today]
    print(f"{len(wanted)} bar files needed, {len(missing)} missing from the cache "
          f"({args.feed}).")
    if later:
        print(f"{len(later)} of them are for today or later: never fetched before the day "
              "is over.")
    for tf, symbol, day in missing[:50]:
        print(f"  missing: {tf} {symbol} {day.isoformat()}")
    if len(missing) > 50:
        print(f"  ... and {len(missing) - 50} more")
    if not missing:
        return 0
    if not args.fetch:
        print("Nothing fetched (no --fetch).")
        return 3
    if fetcher is None:
        try:
            load_dotenv(args.env_file or REPO / ".env")  # values never printed
        except ValueError as exc:
            print(f"evals.bars: {exc}", file=sys.stderr)
            return 2
        fetcher = AlpacaFetcher(args.feed)
    try:
        written = fetch_missing(cache, missing, fetcher, today)
    except (RuntimeError, ValueError, EvalsError, OSError) as exc:
        print(f"evals.bars: a fetch failed ({type(exc).__name__}: {str(exc)[:200]})",
              file=sys.stderr)
        return 1
    requests: Any = getattr(fetcher, "requests", "n/a")
    print(f"Fetched: {written} cache files written, {requests} requests.")
    still = [n for n in wanted if not cache.has(*n)]
    if still:
        print(f"Still missing: {len(still)} (today or later, or no bar in the reply: a "
              "renamed or delisted symbol, or a thin one on iex).")
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
