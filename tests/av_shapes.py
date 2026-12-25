"""Synthetic Alpha Vantage replies shaped like the 9 saved ones (#385).

tests/fixtures/av_shapes.json holds only SHAPES (counts per date for each reply's first days,
the total, how far the last row reaches, the carry-over from the previous reply). This module
builds CSVs with those shapes and made-up symbols (S00001, ...), so no real Alpha Vantage data
is ever committed (CLAUDE.md: licensed data). Deterministic: the same CSVs on every run.

Each reply is built from the previous one, as Alpha Vantage's rolling 3-month window behaves:
  1. the previous reply's companies listed from this day on, less the share that the real
     carry-over dropped (taken from the far end), keep their dates;
  2. every date through `pinned_through` gets exactly its pinned count (extra companies move
     to a later date, missing ones are new symbols), so no date before the first pinned one
     holds a row;
  3. later dates are filled with new symbols, evenly over the weekdays, up to the total, with
     at least one row on the last day (`last_offset` days after the fetch day).
"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from tools.earnings_calendar import parse_av_calendar
from tools.event_gate import CALENDAR_HORIZON_DAYS

NY = ZoneInfo("America/New_York")
SPEC = Path(__file__).parent / "fixtures" / "av_shapes.json"
HEADER = "symbol,name,reportDate,fiscalDateEnding,estimate,currency,timeOfTheDay"

Rows = tuple[tuple[str, str], ...]  # (symbol, ISO date), sorted by date then symbol


class _Names:
    def __init__(self) -> None:
        self.n = 0

    def next(self) -> str:
        self.n += 1
        return f"S{self.n:05d}"


def _weekdays(after: date, through: date) -> list[date]:
    out, d = [], after + timedelta(days=1)
    while d <= through:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


@lru_cache(maxsize=1)
def spec() -> list[dict]:
    return json.loads(SPEC.read_text(encoding="utf-8"))["replies"]


@lru_cache(maxsize=1)
def replies() -> tuple[dict, ...]:
    """The 9 shaped replies, oldest first: {"day", "fetched_at", "rows", "spec"}."""
    names = _Names()
    out: list[dict] = []
    prev: dict[str, str] | None = None  # symbol -> date
    for s in spec():
        day = date.fromisoformat(s["day"])
        pinned_through = date.fromisoformat(s["pinned_through"])
        last = day + timedelta(days=s["last_offset"])
        pinned = {date.fromisoformat(k): v for k, v in s["pinned"].items()}
        rows: dict[str, str] = {}
        if prev is not None:
            ahead = sorted(((d, sym) for sym, d in prev.items() if d >= day.isoformat()),
                           reverse=True)
            kept_real, ref_real = s["carry"]
            drop = len(ahead) - round(len(ahead) * kept_real / ref_real)
            rows = {sym: d for d, sym in ahead[drop:]}
        fill_days = _weekdays(pinned_through, last)
        if last not in fill_days:
            fill_days.append(last)
        moved: list[str] = []
        by_day: dict[str, list[str]] = {}
        for sym, d in sorted(rows.items()):
            by_day.setdefault(d, []).append(sym)
        d = day
        while d <= pinned_through:
            have = by_day.get(d.isoformat(), [])
            need = pinned.get(d, 0)
            for sym in have[need:]:
                moved.append(sym)
            for _ in range(need - len(have)):
                rows[names.next()] = d.isoformat()
            d += timedelta(days=1)
        for i, sym in enumerate(moved):
            rows[sym] = fill_days[i % len(fill_days)].isoformat()
        for sym, d_ in list(rows.items()):
            if d_ > last.isoformat():
                rows[sym] = last.isoformat()
        need_fill = s["total"] - len(rows)
        if need_fill > 0:
            rows[names.next()] = last.isoformat()
            for i in range(need_fill - 1):
                rows[names.next()] = fill_days[i % len(fill_days)].isoformat()
        elif last.isoformat() not in rows.values():
            rows[names.next()] = last.isoformat()
        fetched = datetime.combine(day, time.fromisoformat(s["fetched"]), tzinfo=NY)
        out.append({"day": day, "fetched_at": fetched, "spec": s,
                    "rows": tuple(sorted(((sym, d_) for sym, d_ in rows.items()),
                                         key=lambda r: (r[1], r[0])))})
        prev = rows
    return tuple(out)


def by_day(day: str) -> dict:
    return next(r for r in replies() if r["day"].isoformat() == day)


def to_csv(rows: Rows) -> str:
    """The rows as an Alpha Vantage-style CSV (CRLF line ends, as the real replies)."""
    lines = [HEADER] + [f"{sym},Synthetic {sym} Corp,{d},2026-09-30,0.5,USD,post-market"
                        for sym, d in rows]
    return "\r\n".join(lines) + "\r\n"


def parsed(rows: Rows, fetched_at: datetime) -> dict:
    """parse_av_calendar of the rows for the fetch day's range, as the pipeline parses it."""
    day = fetched_at.astimezone(NY).date()
    return parse_av_calendar(to_csv(rows), fetched_at, day,
                             day + timedelta(days=CALENDAR_HORIZON_DAYS))


def parsed_reply(day: str) -> dict:
    r = by_day(day)
    return parsed(r["rows"], r["fetched_at"])


def roll(rows: Rows, day: date, *, last_offset: int = 90, per_day: int = 12,
         start: int = 90000) -> Rows:
    """What `day`'s fetch serves if nothing changed (#385's simulation): `rows` less those
    dated before `day`, plus new companies on each weekday after the old last row through
    `day` + last_offset (the window rolls forward). Symbols S{start}+."""
    kept = [r for r in rows if r[1] >= day.isoformat()]
    old_last = date.fromisoformat(max(d for _, d in rows))
    last = day + timedelta(days=last_offset)
    n = start
    new = []
    for d in _weekdays(old_last, last) or [last]:
        for _ in range(per_day):
            n += 1
            new.append((f"S{n:05d}", d.isoformat()))
    return tuple(sorted(kept + new, key=lambda r: (r[1], r[0])))
