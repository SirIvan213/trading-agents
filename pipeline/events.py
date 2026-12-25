"""Event-gate inputs for the order path (issues #13, #112).

`events_from(data)` builds the EventSource that propose() and the approval re-check call:
(symbol, now, window_end) -> tools.event_gate.event_gate(...) result. It reads five sources
from `data` and turns every failure into a {"ok": False, "reason"} input, so the gate says
UNKNOWN (or, for a secondary source, adds nothing) instead of anything raising or reading as
empty:
  data.av_earnings_calendar(start, end) -> {"fetched_at", "from", "to", "reply": CSV text}
                                                      (Alpha Vantage, primary calendar, #167)
  data.earnings_calendar(start, end) -> {"fetched_at", "from", "to", "reply": FMP list}
                                                      (FMP, block-only secondary, #145)
  data.submissions(symbol)                                                    (SEC coverage)
  data.news([symbol], start, end)                                             (halts, signal)
  data.halt_feed() -> {"fetched_at", "body"}         (Nasdaq trade-halt feed, halts, #144)
  data.listing(symbol) -> Alpaca asset reply           (listing exchange, #168)

`AvCalendarCache` and `FmpCalendarCache` fetch their calendar once per New York day and keep
it on disk (journal/cache/, git-ignored). A failed fetch or a reply that does not validate is
not cached. FMP is tried again on the next use; Alpha Vantage (25 calls a day on a free key)
only after AV_RETRY_AFTER.

The Alpha Vantage reference (#385): `data.av_reference_calendar(today)` returns the gate's
`previous_calendar`, the latest earlier saved reply that passed the checks
(tools.event_gate.reference_calendar), read from the same cache files. It never fetches.

Before the analysts (#230): `calendar_verdict(data, now, window_end)` says whether today's
calendar can prove any symbol clear (run_day reads it at every scan, so a reply is saved on
every trading day and the reference never ages out), and `event_precheck(...)` runs the gate
for one candidate, through the same caches, without FMP. Neither replaces the gate at the
ticket or at the approval re-check.
"""
from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from pipeline.market import NY
from tools.atomic_write import atomic_write_text
from tools.earnings_calendar import (
    fetch_av_earnings_calendar_typed,
    fetch_fmp_earnings_calendar,
    parse_av_calendar,
    parse_fmp_calendar,
)
from tools.event_gate import (
    CALENDAR_HORIZON_DAYS,
    CLEAR,
    EVENT,
    NEWS_LOOKBACK_HOURS,
    UNKNOWN,
    calendar_problems,
    calendar_source,
    event_gate,
    previous_session_close,
    reference_calendar,
    reporting_coverage,
)
from tools.halt_feed import parse_halt_feed
from tools.listing import parse_asset

CACHE_DIR = Path(__file__).resolve().parent.parent / "journal" / "cache"
# After a failed Alpha Vantage fetch, wait this long before asking again: a free key allows
# 25 calls a day, and every proposal reads the gate. A reply that arrives but does not
# validate is likely the same all day, so it waits longer.
AV_RETRY_AFTER = timedelta(minutes=15)
AV_INVALID_RETRY_AFTER = timedelta(minutes=60)
SECRET_ENV = ("FMP_API_KEY", "ALPHA_VANTAGE_API_KEY")
# Saved Alpha Vantage replies read to choose the reference (#385): the reference itself is at
# most tools.event_gate.REFERENCE_MAX_AGE_DAYS old, and each saved reply is judged against its
# own reference, so the chain reads further back. The oldest reply read has no reference and
# is held to the #112 / #167 rules, as every reply was before #385.
AV_REFERENCE_LOOKBACK_DAYS = 35

EventSource = Callable[[str, datetime, datetime], dict]


def _failure(exc: BaseException) -> str:
    """A reason safe to journal: our own RuntimeError text (paths only, never URLs with
    queries), otherwise the exception type name. A server's error text echoed by
    tools.http ("error payload from <path>: <detail>") is cut to the path, and the FMP and
    Alpha Vantage keys are masked if they appear anywhere, so nothing a server sends back can
    put a secret in the journal or the ticket (CLAUDE.md rule 4)."""
    if not isinstance(exc, RuntimeError):
        return type(exc).__name__
    text = str(exc)
    if text.startswith("error payload from "):
        text = text.split(":", 1)[0]
    return _mask(text)[:200]


def _mask(text: str) -> str:
    """`text` with every data-source key (SECRET_ENV) replaced by ***."""
    for name in SECRET_ENV:
        key = (os.environ.get(name) or "").strip()
        if key:
            text = text.replace(key, "***")
    return text


class _DailyCalendarCache:
    """A whole-market earnings calendar, fetched at most once per New York day (on success)
    and kept on disk. Subclasses name the file, fetch, and validate. After a failure the same
    outcome is served from memory before the source is asked again: for `retry_after` after a
    fetch that raises, `invalid_retry_after` after a reply that does not validate (zero: ask
    on every use). With `remember`, a good record is also kept in memory for the day, so a
    cache file that cannot be written does not cost a fetch on every use."""

    prefix = ""
    retry_after = timedelta(0)
    invalid_retry_after = timedelta(0)
    remember = False

    def __init__(self, cache_dir: Path = CACHE_DIR, fetch: Callable | None = None,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.cache_dir = Path(cache_dir)
        self.fetch = fetch
        self.clock = clock
        self._lock = threading.Lock()
        self._failed: tuple[datetime, date, dict | BaseException] | None = None
        self._good: dict | None = None
        self._extra: dict = {}  # extra record fields from the latest _fetch (under the lock)

    def _path(self, today: date) -> Path:
        return self.cache_dir / f"{self.prefix}-{today.isoformat()}.json"

    def _fetch(self, start: date, end: date) -> object:
        raise NotImplementedError

    def _valid(self, reply: object, now: datetime, start: date, end: date) -> bool:
        raise NotImplementedError

    def get(self, start: date, end: date) -> dict:
        """{"fetched_at", "from", "to", "reply"} for today's cached range, fetching it if there
        is none (or it is unreadable or too short). Raises on a failed fetch."""
        path = self._path(start)
        with self._lock:  # one fetch at a time: threads that miss together fetch once
            try:
                cached = json.loads(path.read_text(encoding="utf-8"))
                if (isinstance(cached, dict) and cached.get("from") == start.isoformat()
                        and isinstance(cached.get("to"), str)
                        and cached["to"] >= end.isoformat()
                        and isinstance(cached.get("fetched_at"), str) and "reply" in cached):
                    return cached
            except (OSError, ValueError, TypeError):
                pass  # unreadable or odd: fetch again rather than latch UNKNOWN for the day
            good = self._good
            if (good is not None and good.get("from") == start.isoformat()
                    and good.get("to", "") >= end.isoformat()):
                return good
            now = (self.clock or (lambda: datetime.now(NY)))()
            failed = self._failed
            wait = (self.retry_after if failed is not None
                    and isinstance(failed[2], BaseException) else self.invalid_retry_after)
            if (failed is not None and failed[1] == start
                    and failed[0] <= now < failed[0] + wait):
                outcome = failed[2]
                if isinstance(outcome, BaseException):
                    raise RuntimeError(_failure(outcome))
                return outcome
            self._extra: dict = {}
            try:
                reply = self._fetch(start, end)
            except Exception as exc:
                self._failed = (now, start, exc)
                # masked like a served failure: no caller can leak a key from the fetch error
                raise RuntimeError(_failure(exc)) from None
            record = {"fetched_at": now.astimezone(NY).isoformat(),
                      "from": start.isoformat(), "to": end.isoformat(), "reply": reply,
                      **self._extra}
            # Only a reply that validates is cached: a bad one would hold UNKNOWN all day.
            if not self._valid(reply, now, start, end):
                self._failed = (now, start, record)
                return record
            self._failed = None
            if self.remember:
                self._good = record
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                atomic_write_text(path, json.dumps(record))  # atomic; #213 on Windows
            except OSError:
                pass  # a cache that cannot be written only costs another fetch
            return record


class FmpCalendarCache(_DailyCalendarCache):
    """The FMP earnings calendar (secondary, #145), fetched at most once per New York day
    (on success). Billed per call on FMP's side."""

    prefix = "fmp-earnings"

    def __init__(self, cache_dir: Path = CACHE_DIR,
                 fetch: Callable[[date, date], list] = fetch_fmp_earnings_calendar,
                 clock: Callable[[], datetime] | None = None) -> None:
        super().__init__(cache_dir, fetch, clock)

    def _fetch(self, start: date, end: date) -> object:
        return self.fetch(start, end)

    def _valid(self, reply: object, now: datetime, start: date, end: date) -> bool:
        return parse_fmp_calendar(reply, now, start, end).get("ok") is True


class AvCalendarCache(_DailyCalendarCache):
    """The Alpha Vantage earnings calendar (primary, #167): one 3-month CSV per New York day
    (on success), kept for [start, end] on disk and in memory. A failed fetch is served from
    memory for AV_RETRY_AFTER, an invalid reply for AV_INVALID_RETRY_AFTER, so a bad day
    cannot spend the free key's 25 daily calls in a morning."""

    prefix = "av-earnings"
    retry_after = AV_RETRY_AFTER
    invalid_retry_after = AV_INVALID_RETRY_AFTER
    remember = True

    def __init__(self, cache_dir: Path = CACHE_DIR,
                 fetch: Callable[[], object] = fetch_av_earnings_calendar_typed,
                 clock: Callable[[], datetime] | None = None) -> None:
        super().__init__(cache_dir, fetch, clock)
        self._reference: tuple[date, dict | None] | None = None
        self._reference_lock = threading.Lock()  # the analysts' threads read it once

    def _fetch(self, start: date, end: date) -> object:
        """The CSV text. A fetch that returns (text, content_type) also records the reply's
        Content-Type in the cache record (#172: smoke_events prints it)."""
        out = self.fetch()
        if isinstance(out, tuple) and len(out) == 2:
            text, ctype = out
            self._extra = {"content_type": ctype if isinstance(ctype, str) else None}
            return text
        return out

    def _valid(self, reply: object, now: datetime, start: date, end: date) -> bool:
        return parse_av_calendar(reply, now, start, end).get("ok") is True

    def reference(self, today: date) -> dict | None:
        """The reference reply for `today`'s calendar (#385), or None: reference_calendar over
        the replies saved for the AV_REFERENCE_LOOKBACK_DAYS days before today. Reads files
        only (never fetches, never writes); kept in memory per day, as earlier days' files do
        not change."""
        with self._reference_lock:
            memo = self._reference
            if memo is not None and memo[0] == today:
                return memo[1]
            pick, _ = reference_calendar(today, saved_av_calendars(self.cache_dir, today))
            self._reference = (today, pick)
            return pick


def saved_av_path(cache_dir: Path, day: date) -> Path:
    """Where AvCalendarCache saves `day`'s Alpha Vantage reply."""
    return Path(cache_dir) / f"{AvCalendarCache.prefix}-{day.isoformat()}.json"


def read_saved_av_calendar(path: Path) -> dict:
    """parse_av_calendar(...) of the reply saved at `path`, for its own fetch time and range,
    as the gate's input parses it; {"ok": False, "reason"} when it is missing, unreadable or
    does not parse. Reads only."""
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
        return parse_av_calendar(record["reply"],
                                 datetime.fromisoformat(str(record["fetched_at"])),
                                 date.fromisoformat(str(record["from"])),
                                 date.fromisoformat(str(record["to"])))
    except FileNotFoundError:
        return {"ok": False, "reason": "no saved reply"}
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        return {"ok": False, "reason": f"saved reply unreadable ({type(exc).__name__})"}


def saved_av_calendars(cache_dir: Path, today: date,
                       days: int = AV_REFERENCE_LOOKBACK_DAYS) -> list[dict]:
    """read_saved_av_calendar of each Alpha Vantage reply saved in `cache_dir` for the `days`
    days before `today`, oldest first; those that are missing or do not parse are left out.
    Reads only."""
    out = []
    for back in range(days, 0, -1):
        parsed = read_saved_av_calendar(saved_av_path(cache_dir, today - timedelta(days=back)))
        if parsed.get("ok") is True:
            out.append(parsed)
    return out


def _read_calendar(data: Any, method: str, source: str, today: date,
                   parse: Callable[[object, datetime, date, date], dict]) -> dict:
    """parse(...) of data.<method>(today, today + CALENDAR_HORIZON_DAYS), or {"ok": False,
    "source", "reason"}. A failure keeps the source name, so the gate's reason says which
    calendar failed."""
    end = today + timedelta(days=CALENDAR_HORIZON_DAYS)
    fetch = getattr(data, method, None)
    if not callable(fetch):
        return {"ok": False, "source": source, "reason": f"no {method} source"}
    try:
        raw = fetch(today, end)
        fetched = datetime.fromisoformat(str(raw["fetched_at"]))
        start_d = date.fromisoformat(str(raw["from"]))
        end_d = date.fromisoformat(str(raw["to"]))
        result = parse(raw["reply"], fetched, start_d, end_d)
    except Exception as exc:  # noqa: BLE001 - every failure is an UNKNOWN input
        return {"ok": False, "source": source, "reason": _failure(exc)}
    if result.get("ok") is not True:
        # parse reasons quote a few characters of server text: mask keys like _failure does
        result = {"ok": False, "source": source, "reason": _mask(str(result.get("reason")))}
    if isinstance(raw, dict) and "content_type" in raw:
        ctype = raw["content_type"]
        result["content_type"] = _mask(ctype[:100]) if isinstance(ctype, str) else None
    return result


def calendar_input(data: Any, today: date) -> dict:
    """The gate's PRIMARY calendar input (Alpha Vantage, #167): parse_av_calendar(...) or
    {"ok": False, "source", "reason"} (no source, a fetch error, a malformed reply)."""
    return _read_calendar(data, "av_earnings_calendar", "alphavantage", today,
                          parse_av_calendar)


def reference_input(data: Any, today: date) -> dict | None:
    """The gate's `previous_calendar` (#385): data.av_reference_calendar(today), or None when
    the source has none or it fails. None holds today's calendar to the #112 / #167 rules."""
    fetch = getattr(data, "av_reference_calendar", None)
    if not callable(fetch):
        return None
    try:
        ref = fetch(today)
    except Exception:  # noqa: BLE001 - no reference is the fail-closed answer
        return None
    return ref if isinstance(ref, dict) else None


def fmp_calendar_input(data: Any, today: date) -> dict:
    """The gate's secondary FMP calendar input (#145): parse_fmp_calendar(...) or
    {"ok": False, "source", "reason"}. Block-only: a failure here never blocks on its own."""
    return _read_calendar(data, "earnings_calendar", "fmp", today, parse_fmp_calendar)


def halts_input(data: Any) -> dict:
    """The gate's halt-feed input: {"ok": True, "fetched_at", "feed": parse_halt_feed(...)} or
    {"ok": False, "reason"} (no source, a fetch error, a malformed feed)."""
    if not callable(getattr(data, "halt_feed", None)):
        return {"ok": False, "reason": "no halt feed source"}
    try:
        raw = data.halt_feed()
        feed = parse_halt_feed(raw["body"])
        if feed.get("ok") is not True:
            return {"ok": False, "reason": str(feed.get("reason"))}
        return {"ok": True, "fetched_at": str(raw["fetched_at"]), "feed": feed}
    except Exception as exc:  # noqa: BLE001 - every failure is an UNKNOWN input
        return {"ok": False, "reason": _failure(exc)}


def listing_input(data: Any, symbol: str) -> dict:
    """The symbol's listing (#168): tools.listing.parse_asset(data.listing(symbol)) or
    {"ok": False, "reason"} (no source, a fetch error, a malformed reply). A lookup that
    raised also carries "fetch_failed": True, so a caller looking up many symbols can stop."""
    fetch = getattr(data, "listing", None)
    if not callable(fetch):
        return {"ok": False, "reason": "no listing source", "fetch_failed": True}
    try:
        reply = fetch(symbol)
    except Exception as exc:  # noqa: BLE001 - every failure is an UNKNOWN input
        return {"ok": False, "reason": _failure(exc), "fetch_failed": True}
    return parse_asset(reply, symbol)


def filings_input(data: Any, symbol: str) -> dict:
    """The SEC input: {"ok": True, "submissions": ...} or {"ok": False, "reason"}."""
    try:
        return {"ok": True, "submissions": data.submissions(symbol)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": _failure(exc)}


def reporting_check(data: Any, symbol: str, now: datetime) -> dict:
    """tools.event_gate.reporting_coverage on `data`'s SEC submissions (#170): is `symbol`
    proven to report quarterly? Free (SEC EDGAR), so it runs before any billed call. Never
    raises for a data failure: that is "covered": False with the reason, and
    "fetch_failed": True when the SEC request itself failed (a caller may ask again)."""
    filings = filings_input(data, symbol)
    out = reporting_coverage(symbol, now, filings)
    if filings.get("ok") is not True:
        out["fetch_failed"] = True
    return out


_UNSET: Any = object()


def gate_inputs(data: Any, symbol: str, now: datetime, *, calendar: dict | None = None,
                halts: dict | None = None, fmp_calendar: dict | None = None,
                previous_calendar: Any = _UNSET) -> dict:
    """The gate inputs for `symbol` at `now`, each {"ok": True, ...} or {"ok": False,
    "reason"}: calendar (Alpha Vantage), fmp_calendar (FMP, secondary), filings (SEC), news
    (Alpaca, 24 h or back to the previous session's close if earlier), halts (Nasdaq feed)
    and listing (Alpaca asset, #168); and previous_calendar, the reference Alpha Vantage reply
    or None (#385). `calendar`, `fmp_calendar`, `halts` and `previous_calendar` may be passed
    in when already read (smoke_events shares them across symbols; event_precheck judged the
    calendar with them)."""
    today = now.astimezone(NY).date()
    filings = filings_input(data, symbol)
    try:
        # 24 hours, or back to the previous session's close if that is earlier (a weekend):
        # the earnings news signal looks back that far (#169)
        start = min(now - timedelta(hours=NEWS_LOOKBACK_HOURS), previous_session_close(now))
        news: dict = {"ok": True, "news": data.news([symbol], start, now)}
    except Exception as exc:  # noqa: BLE001
        news = {"ok": False, "reason": _failure(exc)}
    return {
        "calendar": calendar if calendar is not None else calendar_input(data, today),
        "fmp_calendar": (fmp_calendar if fmp_calendar is not None
                         else fmp_calendar_input(data, today)),
        "filings": filings, "news": news,
        "halts": halts if halts is not None else halts_input(data),
        "listing": listing_input(data, symbol),
        "previous_calendar": (reference_input(data, today) if previous_calendar is _UNSET
                              else previous_calendar),
    }


# The pre-check's FMP input (#230): FMP is block-only (it can add an EVENT, never clear one),
# and it is read at the ticket as before, so the pre-check never makes an FMP request.
FMP_NOT_READ = {"ok": False, "source": "fmp",
                "reason": "not read before the analysts (FMP is read at the ticket)"}


def _calendar_day(cal: object) -> str | None:
    """The New York day a parsed calendar was fetched, or None."""
    try:
        return datetime.fromisoformat(str(cal["fetched_at"])).astimezone(NY).date().isoformat()  # type: ignore[index]
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def calendar_verdict(data: Any, now: datetime, window_end: datetime) -> dict:
    """Can today's primary calendar (Alpha Vantage) prove ANY symbol clear at `now`?
    {"clear": bool, "problems": [...], "fetched_at", "reference_day", "calendar",
    "reference"}: tools.event_gate.calendar_problems over data.av_earnings_calendar and
    data.av_reference_calendar (#385). Not clear means no symbol's gate can say CLEAR, so no
    entry can be sent while it holds.

    Reads the day's cache: it fetches only when no valid reply is saved for today (and not
    within the cache's retry wait), and run_day's metered fetch counts that request toward
    the Alpha Vantage cap before it is made (CLAUDE.md rule 6). Never raises: a failure is
    not clear, with its reason."""
    try:
        today = now.astimezone(NY).date()
        calendar = calendar_input(data, today)
        reference = reference_input(data, today)
        problems = calendar_problems(now, window_end, calendar, reference)
    except Exception as exc:  # noqa: BLE001 - a check that fails is not clear (fail closed)
        return {"clear": False, "problems": [f"calendar check failed ({type(exc).__name__})"],
                "fetched_at": None, "reference_day": None, "calendar": None,
                "reference": None}
    return {"clear": not problems, "problems": problems,
            "fetched_at": calendar.get("fetched_at") if calendar.get("ok") is True else None,
            "reference_day": _calendar_day(reference) if isinstance(reference, dict) else None,
            "calendar": calendar, "reference": reference}


def event_precheck(data: Any, symbol: str, now: datetime, window_end: datetime) -> dict:
    """The event gate before the analysts (#230): {"status", "scope", "reason", "findings",
    "checked_at", "window_end"}. Only CLEAR lets the decision go on. Never raises.

    scope "calendar": today's calendar cannot prove any symbol clear (calendar_verdict), so
    the status is UNKNOWN and no other source is read. scope "symbol": the gate itself
    (tools.event_gate.event_gate) on the same calendar and reference, with every input read
    as at the ticket except FMP (FMP_NOT_READ: block-only, read at the ticket, so the
    pre-check makes no FMP request). scope "error": the pre-check failed, which is UNKNOWN.

    A pre-check never replaces the gate at the ticket and at the approval re-check, which
    read every source again: a CLEAR here proves nothing later."""
    try:
        at = now.astimezone(NY).isoformat()
        end = window_end.astimezone(NY).isoformat()
    except (AttributeError, TypeError, ValueError, OverflowError):
        return {"status": UNKNOWN, "scope": "error", "findings": [], "checked_at": None,
                "window_end": None,
                "reason": "UNKNOWN (gate): pre-check called without a valid time"}
    verdict = calendar_verdict(data, now, window_end)
    if not verdict["clear"]:
        source = calendar_source(verdict["calendar"])
        findings = [{"check": "earnings", "source": source, "status": UNKNOWN, "reason": p}
                    for p in verdict["problems"]]
        return {"status": UNKNOWN, "scope": "calendar", "findings": findings,
                "checked_at": at, "window_end": end,
                "reason": "; ".join(f"UNKNOWN ({source}): {p}" for p in verdict["problems"])}
    try:
        gate = event_gate(symbol, now, window_end, **gate_inputs(
            data, symbol, now, calendar=verdict["calendar"], fmp_calendar=dict(FMP_NOT_READ),
            previous_calendar=verdict["reference"]))
        if not isinstance(gate, dict):
            raise TypeError("the event gate returned no result")
        status = gate.get("status") if gate.get("status") in (CLEAR, EVENT, UNKNOWN) \
            else UNKNOWN
        return {"status": status, "scope": "symbol",
                "findings": list(gate.get("findings") or []), "checked_at": at,
                "window_end": end, "reason": str(gate.get("reason") or "")}
    except Exception as exc:  # noqa: BLE001 - a pre-check that errors is a skip, not a pass
        return {"status": UNKNOWN, "scope": "error", "findings": [], "checked_at": at,
                "window_end": end,
                "reason": f"UNKNOWN (gate): pre-check failed ({type(exc).__name__})"}


def events_from(data: Any) -> EventSource:
    """An EventSource reading `data` (LiveData in production, ScenarioData in the smoke run)."""
    def gate(symbol: str, now: datetime, window_end: datetime) -> dict:
        return event_gate(symbol, now, window_end, **gate_inputs(data, symbol, now))
    return gate
