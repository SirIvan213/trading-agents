"""Two checks on the prices the evals reports assume (#363).

    python -m evals.exit_check --journal <copy of decisions.jsonl> [--records <copy>]
        [--cache evals/cache] [--symbol SPY] [--json <file>]

Reads a journal copy and the bar cache only (python -m evals.bars fetches); no request here.

1. The flat-by exit price. The reports price a position held to the flat-by at the flat-by
   bar's close (pre-registered, #334 section 2, kept by Ivan's decision on #363), with its
   open as a sensitivity line. For every closed trade the flatten job closed, the real exit
   (the closed entry's exits by "flatten", their average) against both, per share, on the
   shares the flatten job sold, and in R (per share / the plan's risk per share). Positive:
   the real fill was above the bar price, so that price understated the exit. A position
   held overnight, or a flatten fill more than LATE after the flat-by (a backstop or a
   recovery), is labelled: its bar is not the price it traded near.
2. Alpaca's daily close. H1 close-to-close (decision 2, the benchmark that binds) uses the
   1Day bar's close. On every counted day (evals.benchmarks.active_days), the daily close
   against the close of the last regular-session minute bar (15:59, 12:59 on an early
   close) and of the first bar after the session (16:00: evals.bars caches minute bars from
   the open through the close's minute, so later extended-hours bars are not held). The
   official close is the closing auction's print, so it can differ from the 15:59 bar's
   close by cents; a daily close nearer the after-the-session bar's close than the 15:59
   close is flagged. The flag means "look", not proof: the 16:00 bar often opens with the
   auction print itself, and a close set by a later after-hours trade (near 20:00) is not in
   the cache to compare. The largest |daily - 15:59 close| is the signal to read.
Money in Decimal; nothing here decides anything: it is printed for Ivan to read.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta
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
    flat_by_exit,
    flat_by_price,
    flat_by_time,
    session,
)
from evals.benchmarks import BENCHMARK, active_days, overnight
from evals.costs import load_fees
from evals.source import EvalsError, aware, load, to_json, write_text
from evals.trades import build, exit_fills
from tools.config import Limits, load_limits

PLACES = Decimal("0.0001")
CENTS = Decimal("0.01")
LATE = timedelta(minutes=2)  # a flatten fill later than this after the flat-by is labelled


def _q(value: Decimal, places: Decimal = PLACES) -> Decimal:
    return value.quantize(places, rounding=ROUND_HALF_EVEN)


def flatten_exits(entries: Iterable[dict]) -> dict[str, tuple[Decimal, Decimal, datetime | None]]:
    """(shares, average price, last fill time) of the exits by "flatten", by client order
    id, from the closed entries. A closed entry with a malformed exit is left out."""
    out = {}
    for e in entries:
        cid = e.get("client_order_id")
        if e.get("status") != "closed" or not isinstance(cid, str):
            continue
        fills = exit_fills(e.get("exits"))
        flat = [(q, a) for q, a, _, by in fills or [] if by == "flatten"]
        if not flat:
            continue
        shares = sum((q for q, _ in flat), Decimal(0))
        times = [t for x in e.get("exits") or [] if isinstance(x, Mapping)
                 and x.get("by") == "flatten" and (t := aware(x.get("at"))) is not None]
        out[cid] = (shares, sum((q * a for q, a in flat), Decimal(0)) / shares,
                    max(times) if times else None)
    return out


def _gap(real: Decimal, price: Decimal, shares: Decimal,
         risk: Decimal | None) -> dict[str, Decimal | None]:
    per_share = real - price
    return {"price": price, "per_share": _q(per_share),
            "on_trade": _q(per_share * shares, CENTS),
            "r": _q(per_share / risk) if risk else None}


def flat_by_fills(closed: Sequence[Mapping[str, Any]], entries: Iterable[dict],
                  cache: BarCache, limits: Limits, missing: set) -> list[dict]:
    """Check 1 (module docstring): one row per closed trade with exits by "flatten"."""
    exits = flatten_exits(entries)
    rows = []
    for r in closed:
        cid, day = r.get("client_order_id"), r.get("day")
        if cid not in exits or not isinstance(day, date):
            continue
        shares, real, at = exits[cid]
        late = at is not None and at - flat_by_time(day, limits) > LATE
        row: dict[str, Any] = {"day": day, "symbol": r.get("symbol"), "shares": shares,
                               "real": _q(real), "real_at": at,
                               "risk_per_share": r.get("risk_per_share"),
                               "label": ("held overnight" if overnight(r) else
                                         f"filled more than {LATE.seconds // 60} minutes "
                                         "after the flat-by" if late else None)}
        try:
            bars = cache.minute(str(r.get("symbol")), day)
        except MissingBars as exc:
            missing.add((exc.timeframe, exc.symbol, exc.day))
            rows.append({**row, "outcome": "bars missing"})
            continue
        bar = flat_by_exit(bars, day, limits, after=r.get("filled_at"))
        if bar is None:
            rows.append({**row, "outcome": "no flat-by exit in the bars"})
            continue
        risk = r.get("risk_per_share")
        rows.append({**row, "outcome": "checked", "bar_at": bar.ts,
                     "flat_by_bar": bar.ts == flat_by_time(day, limits),
                     CLOSE: _gap(real, flat_by_price(bar, day, limits, CLOSE), shares, risk),
                     OPEN: _gap(real, flat_by_price(bar, day, limits, OPEN), shares, risk)})
    return rows


def daily_closes(cache: BarCache, symbol: str, days: Sequence[date],
                 missing: set) -> list[dict]:
    """Check 2 (module docstring): one row per day with both the daily and minute bars."""
    rows = []
    for d in days:
        if session(d) is None:
            continue
        try:
            daily, regular, every = (cache.close(symbol, d), cache.minute(symbol, d),
                                     cache.minute_all(symbol, d))
        except MissingBars as exc:
            missing.add((exc.timeframe, exc.symbol, exc.day))
            continue
        if not regular:
            rows.append({"day": d, "daily": daily, "outcome": "no regular-session bars"})
            continue
        last = regular[-1]
        after = next((b for b in every if b.ts > last.ts), None)
        to_regular = daily - last.close
        to_after = daily - after.close if after is not None else None
        rows.append({"day": d, "daily": daily, "outcome": "checked",
                     "regular_at": last.ts, "regular_close": last.close,
                     "vs_regular": to_regular, "after_at": after.ts if after else None,
                     "after_close": after.close if after else None, "vs_after": to_after,
                     "nearer_after": to_after is not None and abs(to_after) < abs(to_regular)})
    return rows


def report(entries: list[dict], closed: list[dict], cache: BarCache, limits: Limits,
           symbol: str = BENCHMARK) -> dict:
    missing: set = set()
    fills = flat_by_fills(closed, entries, cache, limits, missing)
    closes = daily_closes(cache, symbol, active_days(entries, limits), missing)
    checked = [r for r in closes if r["outcome"] == "checked"]
    return {"flat_by_fills": fills, "symbol": symbol, "daily_closes": closes,
            "max_abs_vs_regular": (max(abs(r["vs_regular"]) for r in checked)
                                   if checked else None),
            "nearer_after": sum(1 for r in checked if r["nearer_after"]),
            "missing": sorted(missing)}


def render(rep: Mapping[str, Any]) -> str:
    def c(v: object) -> str:
        return "-" if v is None else str(v)

    def t(v: object) -> str:
        return v.astimezone(NY).strftime("%H:%M:%S") if isinstance(v, datetime) else "-"

    lines = ["1. Real flat-by fills vs the flat-by bar (real - bar price; positive: the bar "
             "price understated the exit):"]
    for r in rep["flat_by_fills"]:
        head = (f"  {r['day']} {r['symbol']} {r['shares']} shares, real {r['real']} at "
                f"{t(r['real_at'])}" + (f" ({r['label'].upper()})" if r["label"] else ""))
        if r["outcome"] != "checked":
            lines.append(f"{head}: {r['outcome']}")
            continue
        which = "the flat-by bar" if r["flat_by_bar"] else "the last bar before the flat-by"
        lines.append(f"{head}; {which} starts {t(r['bar_at'])}")
        for basis, name in ((CLOSE, "close (pre-registered)"), (OPEN, "open (sensitivity)")):
            g = r[basis]
            lines.append(f"    {name}: {g['price']}, {g['per_share']} a share, "
                         f"{g['on_trade']} on the trade, {c(g['r'])} R")
    if not rep["flat_by_fills"]:
        lines.append("  (no trade closed by the flatten job)")
    lines.append(f"2. {rep['symbol']} daily close vs the close of the last regular-session "
                 "minute bar and of the first bar after the session:")
    for r in rep["daily_closes"]:
        if r["outcome"] != "checked":
            lines.append(f"  {r['day']} daily {r['daily']}: {r['outcome']}")
            continue
        flag = "  NEARER THE BAR AFTER THE SESSION (look)" if r["nearer_after"] else ""
        after = (f"after the session {t(r['after_at'])[:5]} {r['after_close']} (diff "
                 f"{r['vs_after']})" if r["after_at"] is not None
                 else "no bar after the session in the cache")
        lines.append(f"  {r['day']} daily {r['daily']}: {t(r['regular_at'])[:5]} close "
                     f"{r['regular_close']} (diff {r['vs_regular']}), {after}{flag}")
    if not rep["daily_closes"]:
        lines.append("  (no counted day with both bar files)")
    lines.append(f"  largest |daily - regular-session close|: {c(rep['max_abs_vs_regular'])}; "
                 f"days nearer the bar after the session: {rep['nearer_after']}")
    if rep["missing"]:
        lines.append(f"Missing from the bar cache: {len(rep['missing'])} files. Fetch with "
                     "python -m evals.bars --fetch.")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Exit codes: 0 done, 2 bad input, 3 done but bars were missing from the cache."""
    p = argparse.ArgumentParser(prog="python -m evals.exit_check",
                                description="Real flat-by fills vs the flat-by bar, and the "
                                            "daily close vs the regular session's (#363).")
    p.add_argument("--journal", type=Path, required=True,
                   help="a COPY of decisions.jsonl (never the live journal/)")
    p.add_argument("--records", type=Path, default=None)
    p.add_argument("--config", type=Path, default=None, help="evals config (fee rates)")
    p.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    p.add_argument("--feed", choices=("sip", "iex"), default="sip")
    p.add_argument("--symbol", default=BENCHMARK, help="the daily-close check's symbol")
    p.add_argument("--json", type=Path, default=None)
    args = p.parse_args(argv)
    try:
        limits = load_limits()
    except (OSError, ValueError) as exc:
        print(f"evals.exit_check: the limits cannot be read ({type(exc).__name__})",
              file=sys.stderr)
        return 2
    try:
        fees, _ = load_fees(args.config)
        source = load(args.journal, args.records)
        ledger = build(source, fees)
        rep = report(source.entries, ledger.closed, BarCache(args.cache, args.feed), limits,
                     args.symbol.strip().upper())
        if args.json:
            write_text(args.json, to_json(rep))
    except EvalsError as exc:
        print(f"evals.exit_check: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(render(rep))
    return 3 if rep["missing"] else 0


if __name__ == "__main__":
    sys.exit(main())
