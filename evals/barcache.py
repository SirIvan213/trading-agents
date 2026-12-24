"""The local bar cache for evals (#334 section 7, Phase 6 PR 3). No network here.

Bars are fetched once by `python -m evals.bars --fetch` (Alpaca, flat fee, Ivan-run) and kept
in a git-ignored folder (evals/cache/ by default): real SIP replies are never committed. Every
scoring module reads bars only through this cache, so scoring never makes a request.

Layout: <cache>/<feed>/<timeframe>/<SYMBOL>/<YYYY-MM-DD>.json, one New York session day per
file, holding Alpaca's raw bar objects ({"t", "o", "h", "l", "c", "v"}). A day the cache
fetched and found empty is stored as an empty list, so it is not fetched again.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from evals.source import REPO, EvalsError, aware, dec, write_text
from tools.market_calendar import CalendarError, session_hours

NY = ZoneInfo("America/New_York")
DEFAULT_CACHE = REPO / "evals" / "cache"
MINUTE, DAILY = "1Min", "1Day"
TIMEFRAMES = (MINUTE, DAILY)
FEEDS = ("sip", "iex")
SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
ONE_MINUTE = timedelta(minutes=1)


class MissingBars(EvalsError):
    """The cache does not hold these bars yet: fetch them with python -m evals.bars."""

    def __init__(self, symbol: str, day: date, timeframe: str) -> None:
        super().__init__(f"no cached {timeframe} bars for {symbol} on {day.isoformat()}")
        self.symbol, self.day, self.timeframe = symbol, day, timeframe


@dataclass(frozen=True)
class Bar:
    ts: datetime  # the bar's start, America/New_York; a 1Min bar covers [ts, ts + 1 min)
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int


def parse(raw: object) -> list[Bar]:
    """Alpaca's bar objects as Bars, oldest first. EvalsError for a malformed bar."""
    if not isinstance(raw, list):
        raise EvalsError("cached bars are not a list")
    out = []
    for item in raw:
        if not isinstance(item, dict):
            raise EvalsError("a cached bar is not an object")
        ts = aware(item.get("t"))
        o, h, low, c = (dec(item.get(k)) for k in ("o", "h", "l", "c"))
        v = item.get("v", 0)
        if ts is None or None in (o, h, low, c) or not isinstance(v, int) \
                or isinstance(v, bool):
            raise EvalsError("a cached bar has a missing or bad field")
        if not (low <= min(o, c) and max(o, c) <= h and low > 0):  # type: ignore[operator]
            raise EvalsError(f"a cached bar at {item.get('t')} is not a valid range")
        out.append(Bar(ts.astimezone(NY), o, h, low, c, v))  # type: ignore[arg-type]
    return sorted(out, key=lambda b: b.ts)


def check_symbol(symbol: object) -> str:
    if not isinstance(symbol, str) or not SYMBOL.match(symbol.strip().upper()):
        raise EvalsError(f"not a symbol the cache can hold: {str(symbol)[:16]!r}")
    return symbol.strip().upper()


def session(day: date) -> tuple[datetime, datetime] | None:
    """The regular session's (open, close) as aware New York times, None for no session."""
    try:
        hours = session_hours(day)
    except CalendarError:
        raise EvalsError(f"the market calendar does not cover {day.isoformat()}") from None
    if hours is None:
        return None
    return (datetime.combine(day, hours[0], tzinfo=NY), datetime.combine(day, hours[1],
                                                                          tzinfo=NY))


def previous_session(day: date) -> date:
    """The last session day before `day`."""
    d = day - timedelta(days=1)
    for _ in range(15):
        if session(d) is not None:
            return d
        d -= timedelta(days=1)
    raise EvalsError(f"no session in the 15 days before {day.isoformat()}")


class BarCache:
    """Reads (and, for evals.bars, writes) the cache. Never fetches."""

    def __init__(self, root: Path = DEFAULT_CACHE, feed: str = "sip") -> None:
        if feed not in FEEDS:
            raise EvalsError(f"feed must be one of {', '.join(FEEDS)}")
        self.root, self.feed = Path(root), feed

    def path(self, timeframe: str, symbol: str, day: date) -> Path:
        if timeframe not in TIMEFRAMES:
            raise EvalsError(f"timeframe must be one of {', '.join(TIMEFRAMES)}")
        return (self.root / self.feed / timeframe / check_symbol(symbol)
                / f"{day.isoformat()}.json")

    def has(self, timeframe: str, symbol: str, day: date) -> bool:
        return self.path(timeframe, symbol, day).is_file()

    def save(self, timeframe: str, symbol: str, day: date, raw: list) -> None:
        parse(raw)  # never cache what cannot be read back
        write_text(self.path(timeframe, symbol, day), json.dumps(raw) + "\n")

    def _load(self, timeframe: str, symbol: str, day: date) -> list[Bar]:
        path = self.path(timeframe, symbol, day)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise MissingBars(check_symbol(symbol), day, timeframe) from None
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EvalsError(f"cached bars {path.name} for {symbol} cannot be read "
                             f"({type(exc).__name__})") from None
        return parse(raw)

    def minute(self, symbol: str, day: date) -> list[Bar]:
        """The day's regular-session 1-minute bars (none outside the session)."""
        hours = session(day)
        if hours is None:
            return []
        return [b for b in self._load(MINUTE, symbol, day) if hours[0] <= b.ts < hours[1]]

    def close(self, symbol: str, day: date) -> Decimal:
        """The day's daily close. EvalsError when the cached day has no bar."""
        bars = self._load(DAILY, symbol, day)
        if not bars:
            raise EvalsError(f"no daily bar for {symbol} on {day.isoformat()}")
        return bars[-1].close


def bars_between(bars: list[Bar], start: datetime, end: datetime) -> list[Bar]:
    """The 1-minute bars that overlap [start, end]: a bar covers [ts, ts + 1 min)."""
    return [b for b in bars if b.ts + ONE_MINUTE > start and b.ts <= end]


def last_close_before(bars: list[Bar], when: datetime) -> Bar | None:
    """The last bar that ENDS at or before `when` (its close is the price at `when`)."""
    done = [b for b in bars if b.ts + ONE_MINUTE <= when]
    return done[-1] if done else None


def bar_at(bars: list[Bar], when: datetime) -> Bar | None:
    """The first bar starting at or after `when` (its open is the first price from then)."""
    return next((b for b in bars if b.ts >= when), None)
