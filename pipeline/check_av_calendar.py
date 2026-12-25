"""Would today's saved Alpha Vantage calendar clear the event gate's calendar checks? (#385)

    python -m pipeline.check_av_calendar                      # today's saved reply, now
    python -m pipeline.check_av_calendar --date 2026-12-24    # that day's, as of its fetch
    python -m pipeline.check_av_calendar --cache-dir PATH     # default: journal/cache/

Ivan runs it, on the server or the laptop, for example after a deploy. It makes NO request
(no Alpha Vantage, FMP, Claude or Alpaca call), spends nothing from the daily budget, takes no
lock and writes nothing: it reads the replies run_day already saved (av-earnings-*.json) and
runs the gate's own code on them (tools.event_gate.reference_calendar, calendar_problems).

It prints how each saved reply of the last AV_REFERENCE_LOOKBACK_DAYS days was judged (PASS or
FAIL, its reference, why), then the verdict for the day's reply: whether it clears the
calendar-level checks, with the reference it was judged against, or each failed check and why.
These are the checks every ticket's gate runs before it looks at the symbol. Passing them is
not CLEAR for a symbol: its own earnings rows, its SEC coverage and the halt checks still run
per ticket. Without --date, "now" is this machine's clock, so a reply fetched more than 20 hours
ago, or on another day, reads as stale, as it would at the gate.

Meant for the server (Linux). On Windows, run it when run_day is not fetching the day's
reply: a plain read there can block run_day's atomic rename of that file (#213), and a failed
cache write costs another capped Alpha Vantage call.

The shape checks need an earlier saved reply from the last 7 days that passed, and the chain
of such replies must start, within the last 35 days, at one that passes the rules from before
#385. As the 35 days slide past that start, a long run of quiet days can lose its reference:
that fails closed (the old rules apply) and this check shows it.

Exit codes: 0 the reply clears the calendar checks; 4 it does not (or there is no saved reply
for the day); 2 a bad option. 1 is left out: Python exits 1 on a crash.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

from pipeline.events import (
    AV_REFERENCE_LOOKBACK_DAYS,
    CACHE_DIR,
    read_saved_av_calendar,
    saved_av_calendars,
    saved_av_path,
)
from pipeline.market import NY
from tools.event_gate import calendar_problems, reference_calendar

CLEARS, BLOCKS, REFUSED = 0, 4, 2


def check(cache_dir: Path, day: date | None, *, now: datetime | None = None,
          write: Callable[[str], None] = print) -> int:
    """Print the verdict for `day`'s saved reply (today when None) and return the exit code."""
    clock = now if now is not None else datetime.now(NY)
    target = day if day is not None else clock.astimezone(NY).date()
    path = saved_av_path(cache_dir, target)
    saved = saved_av_calendars(cache_dir, target)
    reference, verdicts = reference_calendar(target, saved)
    write(f"Saved Alpha Vantage replies in {cache_dir}, the {AV_REFERENCE_LOOKBACK_DAYS} days "
          f"before {target} (each judged on its own day):")
    if not verdicts:
        write("  none")
    for v in verdicts:
        against = f"reference {v['reference_day']}" if v["reference_day"] else "no reference"
        write(f"  {v['day']}  {'PASS' if v['passed'] else 'FAIL'}  ({against})")
        for reason in v["reasons"]:
            write(f"      {reason}")
    ref_day = (datetime.fromisoformat(reference["fetched_at"]).astimezone(NY).date()
               if reference else None)
    write(f"Reference for {target}: "
          + (f"the reply of {ref_day}" if ref_day else
             "none, so the rules from before #385 apply (rows must start by today, reach 3 "
             "trading days ahead, and list 50 reports on 3 trading days this week)"))
    calendar = read_saved_av_calendar(path)
    if calendar.get("ok") is not True:
        write(f"{target}: NO VERDICT: {calendar.get('reason')} ({path.name}). run_day saves the "
              "day's reply at its first gate check; until then there is nothing to judge.")
        return BLOCKS
    fetched = datetime.fromisoformat(calendar["fetched_at"]).astimezone(NY)
    at = now if now is not None else (fetched if day is not None else clock)
    problems = calendar_problems(at, at, calendar, reference)
    stamp = f"fetched {fetched:%Y-%m-%d %H:%M} ET, checked as of {at.astimezone(NY):%H:%M} ET"
    if not problems:
        write(f"{target}: CLEARS the calendar checks ({stamp}). Each ticket still checks the "
              "symbol's own earnings rows, its SEC coverage and halts.")
        return CLEARS
    write(f"{target}: DOES NOT CLEAR ({stamp}). Every entry would be blocked (UNKNOWN):")
    for reason in problems:
        write(f"  - {reason}")
    return BLOCKS


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m pipeline.check_av_calendar",
                                description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--date", default=None, metavar="YYYY-MM-DD",
                   help="judge that day's saved reply as of its fetch time (default: today, now)")
    p.add_argument("--cache-dir", type=Path, default=CACHE_DIR, metavar="PATH")
    try:
        args = p.parse_args(argv)
    except SystemExit as exc:
        return CLEARS if exc.code == 0 else REFUSED
    day = None
    if args.date is not None:
        try:
            day = date.fromisoformat(args.date)
        except ValueError:
            print(f"--date must be YYYY-MM-DD, got {args.date!r}", file=sys.stderr)
            return REFUSED
    if not args.cache_dir.is_dir():
        print(f"no such cache directory: {args.cache_dir}", file=sys.stderr)
        return REFUSED
    return check(args.cache_dir, day)


if __name__ == "__main__":
    sys.exit(main())
