"""Check that the Alpaca keys get REAL-TIME SIP market data (#271). Read-only and free.

    python -m pipeline.check_sip               # one snapshot of SPY on the SIP feed
    python -m pipeline.check_sip --symbol QQQ

Only Ivan runs it, during market hours (09:30-16:00 ET): outside the session the latest quote
is old on every feed, so the check cannot tell real time from delayed data.

It makes ONE market-data request: an Alpaca snapshot of one symbol with feed=sip (covered by
the flat-fee Algo Trader Plus plan; no per-call charge, no broker, no order, no Claude, FMP or
Alpha Vantage call). It writes nothing. It prints only:
  - whether Alpaca allowed SIP (or refused it, with the HTTP status);
  - how old the latest SIP quote and trade are, in seconds;
  - whether that is real time: the quote no older than limits.max_order_quote_age_s, the age
    the order path accepts.
Never the keys, the account, or any price.

Keys come from ALPACA_API_KEY / ALPACA_SECRET_KEY (the environment, or .env at the repo root;
--env-file PATH or --no-dotenv choose otherwise).

Exit codes: 0 SIP allowed and real time; 5 SIP refused (HTTP 401 or 403: the subscription may
have lapsed, or the keys are not entitled to it); 2 refused before any request (bad option,
symbol, .env or limits config, or no keys); 3 the request failed otherwise (network, HTTP 5xx,
an unreadable reply); 4 SIP allowed but real time not confirmed (outside the session, no
quote, or a quote older than the limit).
"""
from __future__ import annotations

import argparse
import math
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pipeline.smoke_common import load_env
from tools.config import load_limits
from tools.feed import SIP, sip_refusal
from tools.market_calendar import CalendarError, session_hours
from tools.scan import _ts, fetch_snapshots, validate_symbols

NY = ZoneInfo("America/New_York")
# 1 is left out: Python exits 1 on a crash, which must never read as "SIP refused".
OK, REFUSED, FAILED, NOT_CONFIRMED, REFUSED_SIP = 0, 2, 3, 4, 5
# A quote this old in the session is what the free plan's 15-minute delayed SIP looks like.
DELAYED_S = 14 * 60


def _age_s(t: object, now: datetime) -> int | None:
    """Whole seconds since an RFC3339 timestamp (0 for one slightly in the future), or None."""
    dt = _ts(t)
    if dt is None:
        return None
    return max(0, math.ceil((now - dt).total_seconds()))


def _in_session(now: datetime) -> tuple[bool, str]:
    """(True, "") inside today's NYSE session; (False, why) otherwise."""
    local = now.astimezone(NY)
    try:
        hours = session_hours(local.date())
    except CalendarError as exc:
        return False, f"the market calendar does not cover {local.date()} ({exc})"
    if hours is None:
        return False, f"no NYSE session on {local.date()}"
    opens, closes = hours
    if not opens <= local.time() < closes:
        return False, (f"outside the session ({opens:%H:%M}-{closes:%H:%M} ET; now "
                       f"{local:%H:%M} ET)")
    return True, ""


def check(symbol: str, *, max_age_s: int, fetch: Callable[..., Any] = fetch_snapshots,
          clock: Callable[[], datetime] = lambda: datetime.now(UTC),
          write: Callable[[str], None] = print) -> int:
    """One snapshot of `symbol` on SIP; prints the verdict and returns the exit code."""
    try:
        snaps = fetch([symbol], feed=SIP)
    except RuntimeError as exc:
        lapse = sip_refusal(exc, SIP)
        if lapse:
            write(f"SIP: REFUSED. {lapse}")
            return REFUSED_SIP
        write(f"SIP: the request failed ({exc}); nothing is known about the subscription")
        return FAILED
    now = clock()
    write("SIP: allowed (Alpaca answered a feed=sip snapshot request)")
    snap = snaps.get(symbol) if isinstance(snaps, dict) else None
    snap = snap if isinstance(snap, dict) else {}
    quote_age = _age_s((snap.get("latestQuote") or {}).get("t"), now)
    trade_age = _age_s((snap.get("latestTrade") or {}).get("t"), now)
    write(f"{symbol}: latest SIP quote "
          + ("missing" if quote_age is None else f"{quote_age} s old")
          + "; latest SIP trade "
          + ("missing" if trade_age is None else f"{trade_age} s old"))
    open_now, why = _in_session(now)
    if not open_now:
        write(f"real time: NOT CONFIRMED: {why}. Run it again during market hours.")
        return NOT_CONFIRMED
    if quote_age is None:
        write("real time: NOT CONFIRMED: the snapshot has no quote")
        return NOT_CONFIRMED
    if quote_age > max_age_s:
        delayed = (" It looks like DELAYED SIP (about 15 minutes), not real time."
                   if quote_age >= DELAYED_S else "")
        write(f"real time: NOT CONFIRMED: the quote is older than {max_age_s} s, the age the "
              f"order path accepts (limits.max_order_quote_age_s).{delayed}")
        return NOT_CONFIRMED
    write(f"real time: yes (the quote is at most {max_age_s} s old, the age the order path "
          "accepts)")
    return OK


def main(argv: list[str] | None = None, *, fetch: Callable[..., Any] = fetch_snapshots,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:
    p = argparse.ArgumentParser(prog="python -m pipeline.check_sip", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--symbol", default="SPY", help="one liquid symbol (default SPY)")
    env = p.add_mutually_exclusive_group()
    env.add_argument("--env-file", type=Path, default=None, metavar="PATH")
    env.add_argument("--no-dotenv", action="store_true")
    args = p.parse_args(argv)
    try:
        (symbol,) = validate_symbols([args.symbol])
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return REFUSED
    try:
        limits = load_limits()
    except Exception as exc:  # noqa: BLE001 - any unreadable limits config is a refusal
        print(f"refused: the limits config cannot be read ({type(exc).__name__}: {exc})",
              file=sys.stderr)
        return REFUSED
    code = load_env(args)
    if code is not None:
        return REFUSED
    if not os.environ.get("ALPACA_API_KEY") or not os.environ.get("ALPACA_SECRET_KEY"):
        print("refused: ALPACA_API_KEY and ALPACA_SECRET_KEY must be set (the environment or "
              ".env)", file=sys.stderr)
        return REFUSED
    print(f"config: market_data_feed is {limits.market_data_feed!r}; this check asks SIP")
    return check(symbol, max_age_s=limits.max_order_quote_age_s, fetch=fetch, clock=clock)


if __name__ == "__main__":
    sys.exit(main())
