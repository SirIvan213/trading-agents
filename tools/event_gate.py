"""Event gate: earnings and trading halts (issues #13, #112). Pure: no network.

Status is CLEAR, EVENT or UNKNOWN, and ONLY CLEAR lets an order through (risk_check BLOCKs
EVENT, UNKNOWN and a missing result). No setting changes that.

Earnings (`earnings_status`):
  CLEAR needs positive proof from both required sources:
    - the primary calendar (`calendar`): a fresh, well-formed, PLAUSIBLE whole-market reply
      covering the window, with no event for the symbol in it. In production this is Alpha
      Vantage (#167), whose dates are all estimates; the check itself does not depend on the
      source, and findings carry the calendar's own "source" ("alphavantage" or "fmp").
      Plausible means at least MIN_CALENDAR_ROWS reports dated from today to the end of the
      range, on at least MIN_CALENDAR_TRADING_DAYS different trading days: a near-empty
      calendar (FMP's free tier listed 3 reports for a week of earnings season) proves
      nothing. A sorted Alpha Vantage reply with a reference reply (an earlier saved reply,
      at most REFERENCE_MAX_AGE_DAYS old, that passed these checks) is instead judged by its
      own shape: start, end, total and carry-over checks (#385, `calendar_problems`), so a
      quiet holiday week is not mistaken for a cut reply; and
    - SEC (coverage): an 8-K item 2.02 (results of operations) filed in the last
      COVERAGE_DAYS days, proof the company reports quarterly so the calendar's silence
      means something (an empty calendar for a company it does not cover proves nothing).
  EVENT: earnings dated today (any hour, confirmed or estimated, with or without a report
    time); earnings inside the window; an ESTIMATED date within ESTIMATE_TRADING_DAYS
    trading days (dates move); an item 2.02 filed today; or a secondary source's EVENT
    (a headline published since the previous session's close in which this company reports
    or schedules earnings, #169; or a report on FMP's calendar).
  UNKNOWN: calendar transport errors, malformed, stale or sparse replies, a reply that does
    not cover the window; SEC unavailable or malformed; no item 2.02 in the last
    COVERAGE_DAYS days.
  Secondary sources (SECONDARY_EARNINGS_SIGNALS) can only ADD an EVENT: their failure never
  blocks on its own and never clears. FMP's calendar (`fmp_calendar`) is one (#145). Add
  another by appending (name, fn) where fn(symbol, now, window_end, sources) -> list of EVENT
  reasons; `sources` holds calendar, fmp_calendar, filings and news.

Halts (`halt_status`), from two REQUIRED sources (#112, #144):
  - the Nasdaq Trader trade-halt feed (tools.halt_feed): any halt or pause for the symbol
    dated today (incl. LULD LUDP / LUDS), any older halt still listed without a resumption,
    or a future-dated one, is EVENT. A failed, malformed, cut-short or stale feed is UNKNOWN.
  - news headlines: a headline flagged "halt" dated today is EVENT; a failed or malformed news
    fetch, or any item that cannot be read, is UNKNOWN ("cannot rule out a halt"). Except
    (#182): an item whose timestamp parses to a time before today's New York midnight is
    skipped, however malformed, as it cannot be today's halt; an unparseable time still counts.
  CLEAR only when BOTH load cleanly and neither shows a halt.
  The feed's coverage is proven only for Nasdaq, NYSE and NYSE American listings (#168): a
  symbol whose listing (tools.listing.parse_asset) is missing, failed, or on another venue is
  UNKNOWN ("listing"), since a halt there might never reach the feed.

`event_gate` combines both: EVENT if any EVENT, CLEAR only if both are CLEAR, else UNKNOWN.
Each finding keeps its own status and source, so EVENT and UNKNOWN reasons stay distinct in
the ticket and the journal. Inputs are tool output only, never model text (CLAUDE.md rule 2).

Input shapes (each fetched by the caller; a failed fetch is {"ok": False, "reason"}):
  calendar  tools.earnings_calendar.parse_av_calendar(...) (or parse_fmp_calendar) result;
            its "names" (symbol -> company name) also feed the news signal (#169)
  previous_calendar  reference_calendar(...)'s pick from earlier saved Alpha Vantage replies,
            or None (#385)
  fmp_calendar  tools.earnings_calendar.parse_fmp_calendar(...) result (secondary)
  filings   {"ok": True, "submissions": <EDGAR submissions dict or None>}
  news      {"ok": True, "news": <Alpaca news reply {"news": [...]}>}
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from tools.halt_feed import HALT_CODES, resumed_before
from tools.listing import listing_problem
from tools.market_calendar import CalendarError, session_hours
from tools.news import earnings_event_headline, headline_flags, parse_8k_filings

NY = ZoneInfo("America/New_York")
CLEAR, EVENT, UNKNOWN = "CLEAR", "EVENT", "UNKNOWN"

COVERAGE_DAYS = 100           # an item 2.02 in this many days proves quarterly reporting
ESTIMATE_TRADING_DAYS = 3     # an estimated date this close blocks
MAX_CALENDAR_AGE = timedelta(hours=20)  # fetched once per day, before the open
CALENDAR_HORIZON_DAYS = 7     # callers fetch [today, today + 7 days]: covers the 3rd
                              # trading day after a long weekend, stays far under FMP's row cap
# Plausibility of the primary calendar (#167): a whole-market calendar lists many reports
# over [today, today + 7]. Fewer rows, or rows on fewer trading days, is UNKNOWN. A starting
# floor, to be recalibrated from live counts (pipeline.smoke_events prints rows per day); a
# quiet week (late December) may fall below it, which fails closed.
MIN_CALENDAR_ROWS = 50
MIN_CALENDAR_TRADING_DAYS = 3
# Alpha Vantage's whole-reply shape (#385). With a usable reference (a saved Alpha Vantage
# reply from the last REFERENCE_MAX_AGE_DAYS days that passed these checks itself), a SORTED
# Alpha Vantage reply is judged by its own shape instead of by how busy the coming week is
# (the start, end and plausibility checks above). Calibrated on the 9 saved replies of
# Nov 9 - Dec 24, 2026: last row 87-90 days out, 1,032-2,213 reports, 96.3-100% carry-over
# from a reply 1-7 days older (tests/fixtures/av_shapes.json; pinned in tests).
REFERENCE_MAX_AGE_DAYS = 7    # a reference older than this is not used
AV_MIN_HORIZON_DAYS = 80      # the reply's last row at least this many days after today
AV_MIN_TOTAL_REPORTS = 800    # distinct (symbol, date) reports in the whole reply
AV_MIN_CARRY_OVER_PCT = 95    # % of the reference's companies listed from today on that are
                              # still listed today (on any date: dates move)
CALENDAR_SOURCES = {"alphavantage": "Alpha Vantage", "fmp": "FMP"}
FUTURE_SKEW = timedelta(minutes=5)
NEWS_LOOKBACK_HOURS = 24
# The earnings news window where the market calendar has no coverage (#169)
NEWS_FALLBACK_WINDOW = timedelta(hours=96)
MAX_HALT_FEED_AGE = timedelta(minutes=3)   # our fetch of the feed (cached for 60 s)
MAX_HALT_FEED_LAG = timedelta(minutes=10)  # the feed's own pubDate vs our fetch

Finding = dict  # {"check": "earnings"|"halt", "source", "status": EVENT|UNKNOWN, "reason"}


def _finding(check: str, source: str, status: str, reason: str) -> Finding:
    return {"check": check, "source": source, "status": status, "reason": reason}


def _aware(dt: object) -> bool:
    return isinstance(dt, datetime) and dt.tzinfo is not None and dt.utcoffset() is not None


def _trading_days_after(day: date, n: int) -> date:
    """The n-th trading day after `day` (NYSE calendar; weekdays where it has no coverage)."""
    d, found, guessed = day, 0, False
    while found < n:
        d += timedelta(days=1)
        try:
            open_ = session_hours(d) is not None
        except CalendarError:
            open_, guessed = d.weekday() < 5, True
        if open_:
            found += 1
    if guessed:
        # A weekday the calendar does not cover may be a holiday (e.g. Jan 1): one more
        # weekday of slack keeps the horizon from coming out short (the unsafe direction).
        d += timedelta(days=1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
    return d


def _is_trading_day(day: date) -> bool:
    """NYSE session that day; a weekday where the calendar has no coverage (as
    _trading_days_after guesses). risk_check blocks every order on an uncovered date anyway
    ("market calendar does not cover this date")."""
    try:
        return session_hours(day) is not None
    except CalendarError:
        return day.weekday() < 5


def _compact(text: object) -> str:
    """A ticker with every separator removed ("BRK.B", "BRK B", "BRKB" -> "BRKB"): used where
    matching more items only ever over-blocks (the halt scan)."""
    return "".join(ch for ch in norm_ticker(text) if ch.isalnum())


def compact_ticker(text: object) -> str:
    """Public name for the separator-free ticker form used by the halt checks."""
    return _compact(text)


def norm_ticker(text: object) -> str:
    """Upper case with ".", "-" and "/" share-class separators unified ("BRK-B" == "BRK.B")."""
    if not isinstance(text, str):
        return ""
    return text.strip().upper().replace("-", ".").replace("/", ".")


def _aliases(symbol: str, filings: object) -> frozenset[str]:
    """The symbol plus every ticker the SEC filer lists ("tickers" in its submissions), all
    normalised: an FMP row under a share-class sibling (GOOG / GOOGL) is the same company's
    report, so it must not read as "no earnings" for the other class (#112 review)."""
    out = {norm_ticker(symbol)}
    subs = filings.get("submissions") if isinstance(filings, dict) else None
    tickers = subs.get("tickers") if isinstance(subs, dict) else None
    if isinstance(tickers, list):
        out.update(norm_ticker(t) for t in tickers if isinstance(t, str) and t.strip())
    out.discard("")
    return frozenset(out)


def _parse_time(text: object) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if _aware(dt) else None


# --------------------------------------------------------------------------------------
# Earnings: primary calendar, SEC item 2.02 (coverage), secondary signals (EVENT only)
# --------------------------------------------------------------------------------------

def calendar_source(calendar: object) -> str:
    """The calendar's source name for findings: "alphavantage", "fmp", or "calendar"."""
    src = calendar.get("source") if isinstance(calendar, dict) else None
    return src if isinstance(src, str) and src in CALENDAR_SOURCES else "calendar"


def _row_finding(row: object, symbol: str, today: date, window_day: date, horizon: date,
                 aliases: frozenset[str], source: str) -> Finding | None:
    """The EVENT for one calendar row of this company, or None. Raises ValueError when the
    row is this company's but has no valid date."""
    if not isinstance(row, dict) or norm_ticker(row.get("symbol")) not in aliases:
        return None
    day = date.fromisoformat(str(row.get("date")))
    when = row.get("time") or "no report time given"
    listed = norm_ticker(row.get("symbol"))
    under = "" if listed == norm_ticker(symbol) else f", listed as {listed}"
    kind = "confirmed" if row.get("confirmed") is True else "estimated"
    if day == today:
        return _finding("earnings", source, EVENT,
                        f"earnings today {day} ({when}, {kind}{under})")
    if today < day <= window_day:
        return _finding("earnings", source, EVENT,
                        f"earnings {day} inside the trade window ({when}, {kind}{under})")
    if kind == "estimated" and today < day <= horizon:
        return _finding("earnings", source, EVENT,
                        f"estimated earnings date {day} within {ESTIMATE_TRADING_DAYS} trading "
                        f"days (estimated dates move{under})")
    return None


def _usable_reference(reference: object, today: date) -> tuple[dict, date] | None:
    """(reference, its fetch day) when `reference` can stand as today's reference reply, else
    None. It must be an ok, sorted Alpha Vantage reply with the whole-reply fields, fetched
    1 to REFERENCE_MAX_AGE_DAYS days before today, whose own shape passes (last row at least
    AV_MIN_HORIZON_DAYS after its fetch day, at least AV_MIN_TOTAL_REPORTS reports). That it
    also passed the carry-over and start checks against ITS reference is reference_calendar's
    job: callers pass only what reference_calendar returns."""
    if (not isinstance(reference, dict) or reference.get("ok") is not True
            or reference.get("source") != "alphavantage"
            or reference.get("sorted_by_date") is not True):
        return None
    fetched = _parse_time(reference.get("fetched_at"))
    listed = reference.get("listed")
    if fetched is None or not isinstance(listed, dict):
        return None
    day = fetched.astimezone(NY).date()
    if not 1 <= (today - day).days <= REFERENCE_MAX_AGE_DAYS:
        return None
    if _shape_problems(reference, day):
        return None
    return reference, day


def _listed_dates(calendar: dict) -> dict[str, list[str]] | None:
    """`listed` normalised: ticker -> sorted distinct ISO dates; None when malformed."""
    listed = calendar.get("listed")
    if not isinstance(listed, dict):
        return None
    out: dict[str, set[str]] = {}
    for sym, days in listed.items():
        if not isinstance(days, list) or not norm_ticker(sym):
            return None
        for d in days:
            try:
                out.setdefault(norm_ticker(sym), set()).add(date.fromisoformat(str(d)).isoformat())
            except ValueError:
                return None
    return {sym: sorted(days) for sym, days in out.items()}


def _shape_problems(calendar: dict, today: date) -> list[str]:
    """What is wrong with a sorted Alpha Vantage reply's own shape, judged on `today` (its
    fetch day): it must reach AV_MIN_HORIZON_DAYS past today, have rows after its range, and
    hold at least AV_MIN_TOTAL_REPORTS distinct reports. [] when whole."""
    listed = _listed_dates(calendar)
    last = (date.fromisoformat(max(days[-1] for days in listed.values()))
            if listed and all(listed.values()) else None)
    if listed is None or last is None or calendar.get("last_date") != last.isoformat():
        return ["earnings calendar has no consistent whole-reply listing: cannot judge its "
                "shape"]
    problems = []
    need = today + timedelta(days=AV_MIN_HORIZON_DAYS)
    after = calendar.get("rows_after_end")
    if last < need:
        problems.append(
            f"END check failed: the reply's last row is {last}, {(last - today).days} days "
            f"after today {today} (at least {AV_MIN_HORIZON_DAYS} needed, {need} or later: "
            "Alpha Vantage serves 3 months): the reply may be cut at its end")
    elif isinstance(after, bool) or not isinstance(after, int) or after <= 0:
        problems.append(
            "END check failed: the reply lists no reports after its requested range: it may "
            "be cut at its end")
    total = sum(len(days) for days in listed.values())
    if total < AV_MIN_TOTAL_REPORTS:
        problems.append(
            f"VOLUME check failed: the reply lists only {total} reports in all, through {last} "
            f"(at least {AV_MIN_TOTAL_REPORTS} needed: 3 months of a whole market always "
            "hold more): the reply may be partial")
    return problems


def _reference_problems(calendar: dict, today: date, earliest: date, reference: dict,
                        ref_day: date) -> list[str]:
    """The checks against the reference reply: the START check (every company the reference
    listed for a date in [today, today's first row) is still listed) and the CARRY-OVER
    check (at least AV_MIN_CARRY_OVER_PCT % of the companies it listed from today on still
    are). Symbols match on any date: estimated dates move."""
    listed = _listed_dates(calendar) or {}
    ref_listed = _listed_dates(reference) or {}
    problems = []
    t, first = today.isoformat(), earliest.isoformat()
    if earliest > today:
        gone = sorted(sym for sym, days in ref_listed.items()
                      if any(t <= d < first for d in days) and sym not in listed)
        if gone:
            problems.append(
                f"START check failed: rows start at {earliest}, after today {today}, and "
                f"{len(gone)} compan{'y' if len(gone) == 1 else 'ies'} the reference reply of "
                f"{ref_day} listed for {today}..{earliest - timedelta(days=1)} "
                f"{'is' if len(gone) == 1 else 'are'} missing from it "
                f"({', '.join(gone[:3])}{', ...' if len(gone) > 3 else ''}): the reply may be "
                "cut at its start")
    ahead = {sym for sym, days in ref_listed.items() if days and days[-1] >= t}
    kept = len(ahead & set(listed))
    if not ahead or kept * 100 < AV_MIN_CARRY_OVER_PCT * len(ahead):
        share = f"{kept * 100 / len(ahead):.1f}%" if ahead else "none"
        problems.append(
            f"CARRY-OVER check failed: the reply still lists only {kept} of the {len(ahead)} "
            f"companies the reference reply of {ref_day} listed from {today} on ({share}, at "
            f"least {AV_MIN_CARRY_OVER_PCT}% needed): the reply may be partial")
    return problems


def calendar_problems(now: datetime, window_end: datetime, calendar: object,
                      reference: object = None) -> list[str]:
    """Why the primary calendar cannot prove ANY symbol clear at `now`, one reason per failed
    check; [] when it can (then only the symbol's own rows decide). Pure; never raises.

    Always: the calendar loaded, is well formed, fresh (fetched today, at most
    MAX_CALENDAR_AGE old), and its requested range covers today..need_to (the later of the
    window's end and ESTIMATE_TRADING_DAYS trading days ahead). Then one of two rule sets:
      - an Alpha Vantage reply that is sorted by date, with a usable `reference`
        (reference_calendar's pick, #385): judged by its own shape. START: if its rows start
        after today, every company the reference listed for those skipped days is still
        listed. END: its last row is at least AV_MIN_HORIZON_DAYS after today, with rows
        after the range. VOLUME: at least AV_MIN_TOTAL_REPORTS reports in all, and at least
        AV_MIN_CARRY_OVER_PCT % of the companies the reference listed from today on are still
        listed (CARRY-OVER);
      - otherwise (no usable reference, FMP, an unsorted reply): the rules of #112 and #167,
        unchanged. Rows start on or before today, reach need_to, and list at least
        MIN_CALENDAR_ROWS reports on MIN_CALENDAR_TRADING_DAYS trading days in the next
        CALENDAR_HORIZON_DAYS days. The first failure is returned."""
    if not _aware(now) or not _aware(window_end):
        return ["earnings calendar checked without a valid now or window"]
    if not isinstance(calendar, dict) or calendar.get("ok") is not True:
        why = calendar.get("reason") if isinstance(calendar, dict) else None
        return [f"earnings source unavailable: {why or 'no calendar'}"]
    fetched = _parse_time(calendar.get("fetched_at"))
    try:
        start = date.fromisoformat(str(calendar.get("from")))
        end = date.fromisoformat(str(calendar.get("to")))
    except ValueError:
        return ["earnings calendar has no valid date range"]
    rows = calendar.get("rows")
    if fetched is None or not isinstance(rows, list):
        return ["earnings calendar is malformed"]
    now_utc, fetched_utc = now.astimezone(UTC), fetched.astimezone(UTC)
    today = now.astimezone(NY).date()
    if fetched_utc > now_utc + FUTURE_SKEW:
        return ["earnings calendar is dated in the future"]
    if fetched.astimezone(NY).date() != today or now_utc - fetched_utc > MAX_CALENDAR_AGE:
        stamp = f"{fetched.astimezone(NY):%Y-%m-%d %H:%M}"
        return [f"earnings calendar is stale (fetched {stamp} ET)"]
    horizon = _trading_days_after(today, ESTIMATE_TRADING_DAYS)
    need_to = max(window_end.astimezone(NY).date(), horizon)
    if start > today or end < need_to:
        return [f"earnings calendar covers {start}..{end}, not {today}..{need_to}"]
    # The requested range is not proof by itself: a reply that is cut short (row cap, a
    # shorter range served) has no rows near its end (#112 review).
    try:
        dates = [date.fromisoformat(str(r.get("date"))) for r in rows if isinstance(r, dict)]
        earliest, latest = min(dates), max(dates)
    except ValueError:
        return ["earnings calendar has no dated rows"]
    av = calendar_source(calendar) == "alphavantage"
    picked = (_usable_reference(reference, today)
              if av and calendar.get("sorted_by_date") is True
              and isinstance(calendar.get("listed"), dict) else None)
    if picked is not None:
        ref, ref_day = picked
        return _shape_problems(calendar, today) + _reference_problems(
            calendar, today, earliest, ref, ref_day)
    # No usable reference: the rules of #112 / #167, unchanged. For Alpha Vantage, say why
    # the shape checks (#385) could not apply.
    if not av:
        note = ""
    elif calendar.get("sorted_by_date") is not True:
        note = " (the reply is not sorted by date, so its shape cannot be judged)"
    elif not isinstance(calendar.get("listed"), dict):
        note = " (the reply has no whole-reply listing, so its shape cannot be judged)"
    else:
        note = (f" (no saved Alpha Vantage reply from the last {REFERENCE_MAX_AGE_DAYS} days "
                "passed the checks, so there is no reference to confirm it)")
    if earliest > today:
        # a reply cut at its START (newest-first truncation, a later range served) could drop
        # today's row; a whole-market calendar lists someone reporting on a trading day
        return [f"earnings calendar rows start at {earliest}, after today {today}: "
                f"the reply may be cut short{note}"]
    if latest < need_to:
        return [f"earnings calendar rows stop at {latest}, before {need_to}: "
                f"the reply may be cut short{note}"]
    # Plausibility (#167): the source answered, but a near-empty answer proves nothing. FMP's
    # free tier listed 3 reports for a week of earnings season, and the gate said CLEAR.
    # Counted over [today, today + CALENDAR_HORIZON_DAYS] whatever range the reply covers (a
    # wider one must not spread the floor over months), one per (symbol, date): repeated rows
    # do not pad it.
    upto = min(end, today + timedelta(days=CALENDAR_HORIZON_DAYS))
    ahead = {(norm_ticker(r.get("symbol")), str(r.get("date"))) for r in rows
             if isinstance(r, dict) and today.isoformat() <= str(r.get("date")) <= upto.isoformat()}
    if len(ahead) < MIN_CALENDAR_ROWS:
        return [f"earnings calendar lists only {len(ahead)} reports for {today}..{upto} "
                f"(at least {MIN_CALENDAR_ROWS} needed): too sparse to prove a symbol "
                f"clear{note}"]
    trading = sum(1 for d in {date.fromisoformat(d) for _, d in ahead} if _is_trading_day(d))
    if trading < MIN_CALENDAR_TRADING_DAYS:
        return [f"earnings calendar lists reports on only {trading} trading day(s) in "
                f"{today}..{upto} (at least {MIN_CALENDAR_TRADING_DAYS} needed): too "
                f"sparse to prove a symbol clear{note}"]
    return []


def reference_calendar(today: date, saved: list) -> tuple[dict | None, list[dict]]:
    """(reference, verdicts): the reference reply for `today`'s Alpha Vantage calendar
    (#385), chosen from `saved`, parse_av_calendar results of earlier days' saved replies.
    Pure; never raises.

    Each saved reply is judged in date order as the gate judged it on its own fetch day:
    calendar_problems(fetched_at, fetched_at, reply, its reference), where its reference is
    the latest earlier reply that PASSED, 1 to REFERENCE_MAX_AGE_DAYS days older. With none,
    the #112 / #167 rules apply to it. To pass, it must also be sorted and pass the shape
    checks (END, VOLUME) itself, so a partial reply never becomes a reference, and a run of
    identical partial replies cannot vouch for each other. The reference is the latest reply
    that passed, fetched 1 to REFERENCE_MAX_AGE_DAYS days before `today`; None when there is
    none (then today's calendar is held to the #112 / #167 rules: fail closed).

    verdicts: one {"day", "passed", "reference_day", "reasons"} per saved reply judged, in
    date order. Entries that are not ok Alpha Vantage replies, or are fetched on or after
    `today`, are skipped (with a verdict saying why when they carry a day)."""
    by_day: dict[date, dict] = {}
    verdicts: list[dict] = []
    for cal in saved if isinstance(saved, list) else []:
        fetched = _parse_time(cal.get("fetched_at")) if isinstance(cal, dict) else None
        if fetched is None:
            continue
        day = fetched.astimezone(NY).date()
        if day >= today:
            continue
        if cal.get("ok") is not True or cal.get("source") != "alphavantage":
            verdicts.append({"day": day.isoformat(), "passed": False, "reference_day": None,
                             "reasons": ["not a valid Alpha Vantage reply"]})
            continue
        by_day[day] = cal  # one per day: the last one wins
    passed: list[tuple[date, dict]] = []
    for day in sorted(by_day):
        cal = by_day[day]
        fetched = _parse_time(cal["fetched_at"])
        ref = next(((d, c) for d, c in reversed(passed)
                    if 1 <= (day - d).days <= REFERENCE_MAX_AGE_DAYS), None)
        reasons = calendar_problems(fetched, fetched, cal, ref[1] if ref else None)
        if not reasons:
            if cal.get("sorted_by_date") is not True:
                reasons = ["the reply is not sorted by date, so its shape cannot be judged"]
            else:
                reasons = _shape_problems(cal, day)
        verdicts.append({"day": day.isoformat(), "passed": not reasons,
                         "reference_day": ref[0].isoformat() if ref else None,
                         "reasons": reasons})
        if not reasons:
            passed.append((day, cal))
    verdicts.sort(key=lambda v: v["day"])
    pick = next((c for d, c in reversed(passed)
                 if 1 <= (today - d).days <= REFERENCE_MAX_AGE_DAYS), None)
    return pick, verdicts


def _calendar_findings(symbol: str, now: datetime, window_end: datetime, calendar: object,
                       aliases: frozenset[str],
                       reference: object = None) -> tuple[list[Finding], bool]:
    """(findings, proven_clear) from the primary earnings calendar."""
    source = calendar_source(calendar)
    problems = calendar_problems(now, window_end, calendar, reference)
    if problems:
        return [_finding("earnings", source, UNKNOWN, p) for p in problems], False
    today = now.astimezone(NY).date()
    horizon = _trading_days_after(today, ESTIMATE_TRADING_DAYS)
    findings: list[Finding] = []
    window_day = window_end.astimezone(NY).date()
    for row in calendar["rows"]:
        try:
            found = _row_finding(row, symbol, today, window_day, horizon, aliases, source)
        except ValueError:
            return [_finding("earnings", source, UNKNOWN, "earnings calendar is malformed")], False
        if found is not None:
            findings.append(found)
    return findings, not findings


def _sec_findings(symbol: str, now: datetime,
                  filings: object) -> tuple[list[Finding], bool, str | None]:
    """(findings, covered, last item 2.02 date) from EDGAR submissions."""
    def unknown(reason: str) -> tuple[list[Finding], bool, str | None]:
        return [_finding("earnings", "sec", UNKNOWN, reason)], False, None

    if not isinstance(filings, dict) or filings.get("ok") is not True:
        why = filings.get("reason") if isinstance(filings, dict) else None
        return unknown(f"SEC filings unavailable: {why or 'no filings'}")
    subs = filings.get("submissions")
    if subs is None:
        return unknown(f"no SEC filer found for {symbol}: cannot prove quarterly reporting")
    try:
        recent = parse_8k_filings(subs, now - timedelta(days=COVERAGE_DAYS))
    except ValueError:
        return unknown("SEC filings are malformed")
    today = now.astimezone(NY).date()
    now_utc = now.astimezone(UTC)
    results, today_or_later = [], False
    for f in recent:
        filed = _parse_time(f.get("filed_at"))
        if filed is None or "2.02" not in f.get("items", []):
            continue
        # A filing time estimated as 23:59:59 ET, or one a few minutes ahead of our clock, is
        # still today's results: the EVENT check ignores `now` (#112 review). Coverage counts
        # only filings already made.
        if filed.astimezone(NY).date() >= today:
            today_or_later = True
        if filed.astimezone(UTC) <= now_utc:
            results.append(filed)
    findings = []
    if today_or_later:
        findings.append(_finding("earnings", "sec", EVENT,
                                 "8-K item 2.02 (results of operations) filed today"))
    if not results:
        if findings:
            return findings, False, None
        return unknown(
            f"no 8-K item 2.02 in the last {COVERAGE_DAYS} days: cannot prove {symbol} "
            "reports quarterly, so an empty calendar proves nothing")
    last = max(results)
    return findings, True, last.astimezone(NY).date().isoformat()


def reporting_coverage(symbol: str, now: datetime, filings: object) -> dict:
    """Whether EDGAR shows `symbol` reporting quarterly: an 8-K item 2.02 filed in the last
    COVERAGE_DAYS days (the gate's own coverage rule, unchanged). {"covered": bool,
    "reason": str | None, "last_item_202": ISO date | None}.

    Used BEFORE a decision is spent (#170): a symbol the gate can only call UNKNOWN on this
    rule (a foreign private issuer filing 6-K / 20-F, no SEC filer, SEC unavailable) is
    skipped by the scan and by run_decision before any billed call. `filings` is the gate's
    {"ok", "submissions"} input. An item 2.02 filed today counts as reporting: whether it
    blocks (EVENT) stays the gate's call."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    findings, covered, last = _sec_findings(symbol, now, filings)
    if covered or any(f["status"] == EVENT for f in findings):
        return {"covered": True, "reason": None, "last_item_202": last}
    reason = "; ".join(f["reason"] for f in findings) or "quarterly reporting not proven"
    return {"covered": False, "reason": reason, "last_item_202": last}


def company_names(symbol: str, sources: dict) -> list[str]:
    """The company's names from tool output: the SEC filer's name and Alpha Vantage's name
    for the symbol (or a share-class sibling). Never model text. Only exact repeats are
    dropped: "BERKSHIRE HATHAWAY INC" and "Berkshire Hathaway Inc" are both kept (the same
    name forms, so harmless)."""
    names: list[str] = []
    filings = sources.get("filings")
    subs = filings.get("submissions") if isinstance(filings, dict) else None
    if isinstance(subs, dict) and isinstance(subs.get("name"), str):
        names.append(subs["name"])
    cal = sources.get("calendar")
    av_names = cal.get("names") if isinstance(cal, dict) and cal.get("ok") is True else None
    if isinstance(av_names, dict):
        for alias in sorted(_aliases(symbol, filings)):
            name = av_names.get(alias) or av_names.get(alias.replace(".", "-"))
            if isinstance(name, str) and name not in names:
                names.append(name)
    return names


def previous_session_close(now: datetime) -> datetime:
    """The close of the latest regular NYSE session that ended before `now` (16:00 ET, 13:00
    on an early close). Monday 10:30 -> Friday 16:00; Monday 17:00 -> Monday 16:00. Where the
    market calendar has no coverage, `now` - NEWS_FALLBACK_WINDOW (a wider window: the news
    signal only ever adds a block)."""
    ny_now = now.astimezone(NY)
    day = ny_now.date()
    for _ in range(15):  # the longest market closure is far shorter
        try:
            hours = session_hours(day)
        except CalendarError:
            return now - NEWS_FALLBACK_WINDOW
        if hours is not None:
            close = datetime.combine(day, hours[1], tzinfo=NY)
            if close < ny_now:
                return close
        day -= timedelta(days=1)
    return now - NEWS_FALLBACK_WINDOW


def news_earnings_headlines(symbol: str, now: datetime, window_end: datetime,
                            sources: dict) -> list[str]:
    """Secondary signal (#169): a headline published since the previous regular session's
    close (previous_session_close) in which one clause names this company (its SEC or Alpha
    Vantage name, or its ticker or a share-class sibling's) AND a report-event phrase
    (tools.news.earnings_event_headline). So Wednesday evening's "X to report Q3 earnings
    Thursday" still counts on Thursday, and the morning after an after-close report may be
    blocked too: acceptable for a block-only signal. The bare word "earnings", a market
    roundup about another company, or a story from before the last close adds nothing.
    Block-only: Alpha Vantage's calendar and the SEC item 2.02 check carry the earnings
    proof; this only adds an EVENT they have not seen yet.

    Scans EVERY raw news item for the symbol, not the de-duplicated digest: the digest keeps a
    repeated headline's EARLIEST copy, so a story that also ran yesterday would hide today's
    (the same reason as the halt scan). Items after `now` are ignored."""
    news = sources.get("news")
    reply = news.get("news") if isinstance(news, dict) and news.get("ok") is True else None
    items = reply.get("news") if isinstance(reply, dict) else None
    if not isinstance(items, list):
        return []  # a secondary source's failure never blocks on its own
    sym = symbol.strip().upper()
    since = previous_session_close(now).astimezone(UTC)
    now_utc = now.astimezone(UTC)
    tickers = sorted(_aliases(symbol, sources.get("filings")))
    names = company_names(symbol, sources)
    out: list[str] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("symbols"), list):
            continue
        if sym not in {str(s).strip().upper() for s in item["symbols"]}:
            continue
        headline, when = item.get("headline"), _parse_time(item.get("created_at"))
        if not isinstance(headline, str) or when is None:
            continue
        if not since < when.astimezone(UTC) <= now_utc:
            continue
        reason = f"earnings headline in the news: {headline.strip()[:160]!r}"
        if reason not in out and earnings_event_headline(headline, tickers, names):
            out.append(reason)
    return out


def fmp_calendar_events(symbol: str, now: datetime, window_end: datetime,
                        sources: dict) -> list[str]:
    """Secondary signal (#145): FMP's calendar lists this company (any share class) today,
    inside the trade window, or on an estimated date within ESTIMATE_TRADING_DAYS trading
    days. Block-only: it never clears (the primary calendar decides CLEAR). A failed or
    malformed FMP calendar adds nothing and a row that cannot be read is skipped; a sparse or
    stale one still adds the rows it lists for this company, which can only over-block."""
    cal = sources.get("fmp_calendar")
    rows = cal.get("rows") if isinstance(cal, dict) and cal.get("ok") is True else None
    if not isinstance(rows, list):
        return []
    today = now.astimezone(NY).date()
    horizon = _trading_days_after(today, ESTIMATE_TRADING_DAYS)
    window_day = window_end.astimezone(NY).date()
    aliases = _aliases(symbol, sources.get("filings"))
    reasons = []
    for row in rows:
        try:
            found = _row_finding(row, symbol, today, window_day, horizon, aliases, "fmp")
        except ValueError:
            continue
        if found is not None:
            reasons.append(f"FMP calendar: {found['reason']}")
    return reasons


SecondarySignal = Callable[[str, datetime, datetime, dict], list[str]]
SECONDARY_EARNINGS_SIGNALS: tuple[tuple[str, SecondarySignal], ...] = (
    ("news", news_earnings_headlines),
    ("fmp", fmp_calendar_events),
)


def earnings_status(
    symbol: str, now: datetime, window_end: datetime, *, calendar: object, filings: object,
    news: object = None, fmp_calendar: object = None, previous_calendar: object = None,
    secondary: tuple[tuple[str, SecondarySignal], ...] = SECONDARY_EARNINGS_SIGNALS,
) -> dict:
    """{"status": CLEAR|EVENT|UNKNOWN, "findings": [...], "clear_through", "calendar_source",
    "last_item_202"}. See the module docstring for the rule. `previous_calendar` is the
    reference Alpha Vantage reply (reference_calendar's pick, #385) or None. Never raises."""
    sym = symbol.strip().upper() if isinstance(symbol, str) else ""
    if not sym or not _aware(now) or not _aware(window_end):
        return {"status": UNKNOWN, "findings": [_finding(
            "earnings", "gate", UNKNOWN, "event gate called without a symbol, now or window")],
            "clear_through": None, "calendar_source": calendar_source(calendar),
            "last_item_202": None}
    cal, cal_clear = _calendar_findings(sym, now, window_end, calendar, _aliases(sym, filings),
                                        previous_calendar)
    sec, covered, last_202 = _sec_findings(sym, now, filings)
    extra: list[Finding] = []
    sources = {"calendar": calendar, "fmp_calendar": fmp_calendar, "filings": filings,
               "news": news}
    for name, signal in secondary:
        try:
            reasons = signal(sym, now, window_end, sources)
        except Exception:  # noqa: BLE001 - a secondary failure never blocks or clears
            continue
        extra.extend(_finding("earnings", name, EVENT, str(r)) for r in reasons or [])
    findings = cal + sec + extra
    if any(f["status"] == EVENT for f in findings):
        status = EVENT
    elif cal_clear and covered and not findings:
        status = CLEAR
    else:
        status = UNKNOWN
    clear_through = calendar.get("to") if status == CLEAR and isinstance(calendar, dict) else None
    return {"status": status, "findings": findings, "clear_through": clear_through,
            "calendar_source": calendar_source(calendar), "last_item_202": last_202}


def _news_halt_findings(symbol: str, now: datetime, news: object) -> list[Finding]:
    """Halt findings from news. Scans EVERY raw news item (not the de-duplicated digest,
    which keeps a repeated headline's earliest copy, so a halt that also ran yesterday would
    hide today's): an item for this symbol flagged "halt" (halt, trading paused, LULD, trading
    suspended ...) dated today in New York is EVENT. A failed or malformed fetch, or ANY item
    that cannot be read (not an object, no symbols list, a symbols list without this symbol in
    any spelling, no headline, no valid time), is UNKNOWN: the fetch was for this symbol, so
    such an item might be today's halt. Clean news with no halt today adds nothing.

    Except (#182): an item whose `created_at` parses to a time BEFORE today's New York
    midnight is skipped, however malformed the rest of it is. It cannot be today's halt, and
    since #169 the fetch reaches back to the previous session's close (a Monday sees Friday
    evening). An item whose time does not parse still counts as unreadable."""
    sym = _compact(symbol)
    ok = isinstance(news, dict) and news.get("ok") is True
    reply = news.get("news") if ok else None
    items = reply.get("news") if isinstance(reply, dict) else None
    if not isinstance(items, list):
        why = news.get("reason") if isinstance(news, dict) and not ok else "malformed news reply"
        return [_finding("halt", "news", UNKNOWN,
                         f"news unavailable ({why}): cannot rule out a halt today")]
    today = now.astimezone(NY).date()
    midnight = datetime.combine(today, datetime.min.time(), tzinfo=NY).astimezone(UTC)
    findings: list[Finding] = []
    unreadable = 0
    for item in items:
        # The item's time in UTC, or None when it is missing, does not parse, or cannot be
        # converted (a year-1 or year-9999 stamp overflows): all of those are unreadable.
        when = _parse_time(item.get("created_at")) if isinstance(item, dict) else None
        try:
            when_utc = when.astimezone(UTC) if when is not None else None
        except OverflowError:
            when_utc = None
        if when_utc is not None and when_utc < midnight:
            continue  # #182: before today in New York, so not today's halt
        if not isinstance(item, dict) or not isinstance(item.get("symbols"), list):
            unreadable += 1
            continue
        if sym not in {_compact(x) for x in item["symbols"]}:
            # The fetch was for this one symbol: an item that does not list it (empty list,
            # another spelling) is a mismatch we cannot read, not proof of "no halt".
            unreadable += 1
            continue
        headline = item.get("headline")
        if not isinstance(headline, str) or not headline.strip() or when_utc is None:
            unreadable += 1
            continue
        if "halt" in headline_flags(headline) and when_utc.astimezone(NY).date() == today:
            findings.append(_finding("halt", "news", EVENT,
                                     f"trading halt today: {headline.strip()[:160]!r}"))
    if unreadable:
        findings.append(_finding(
            "halt", "news", UNKNOWN,
            f"{unreadable} news item(s) unreadable: cannot rule out a halt today"))
    return findings


def _feed_halt_findings(symbol: str, now: datetime, halts: object) -> list[Finding]:
    """Halt findings from the Nasdaq Trader halt feed (#144). `halts` is
    {"ok": True, "fetched_at", "feed": tools.halt_feed.parse_halt_feed(...)} or a failure."""
    def unknown(reason: str) -> list[Finding]:
        return [_finding("halt", "nasdaq", UNKNOWN, reason)]

    if not isinstance(halts, dict) or halts.get("ok") is not True:
        why = halts.get("reason") if isinstance(halts, dict) else None
        return unknown(f"Nasdaq halt feed unavailable: {why or 'no halt feed result'}")
    feed = halts.get("feed")
    if not isinstance(feed, dict) or feed.get("ok") is not True:
        why = feed.get("reason") if isinstance(feed, dict) else None
        return unknown(f"Nasdaq halt feed unusable: {why or 'malformed'}")
    fetched, pub = _parse_time(halts.get("fetched_at")), _parse_time(feed.get("pub_date"))
    items = feed.get("items")
    if fetched is None or pub is None or not isinstance(items, list):
        return unknown("Nasdaq halt feed result is malformed")
    now_utc = now.astimezone(UTC)
    if fetched.astimezone(UTC) > now_utc + FUTURE_SKEW:
        return unknown("Nasdaq halt feed fetch is dated in the future")
    if now_utc - fetched.astimezone(UTC) > MAX_HALT_FEED_AGE:
        return unknown(f"Nasdaq halt feed is stale (fetched {fetched.astimezone(NY):%H:%M:%S} ET)")
    if pub.astimezone(UTC) > fetched.astimezone(UTC) + FUTURE_SKEW:
        # a clock off by more than a few minutes would switch the lag check off
        return unknown(f"Nasdaq halt feed pubDate {pub.astimezone(NY):%Y-%m-%d %H:%M} ET is "
                       "in the future")
    if fetched.astimezone(UTC) - pub.astimezone(UTC) > MAX_HALT_FEED_LAG:
        return unknown(f"Nasdaq halt feed not updated since {pub.astimezone(NY):%H:%M:%S} ET")
    sym, today = _compact(symbol), now.astimezone(NY).date()
    findings: list[Finding] = []
    for it in items:
        if not isinstance(it, dict) or _compact(it.get("symbol")) != sym:
            continue
        try:
            day = date.fromisoformat(str(it.get("halt_date")))
        except ValueError:
            return unknown("Nasdaq halt feed result is malformed")
        code = str(it.get("reason") or "").strip() or "no code"
        what = f"{code} ({HALT_CODES.get(code, 'halt')})"
        at = f"{it.get('halt_time', '?')} ET"
        if day == today:
            findings.append(_finding("halt", "nasdaq", EVENT,
                                     f"Nasdaq trade halt today: {what} at {at}"))
        elif day > today:
            findings.append(_finding("halt", "nasdaq", EVENT,
                                     f"Nasdaq trade halt dated {day}: {what} at {at}"))
        elif not resumed_before(it, today):
            findings.append(_finding("halt", "nasdaq", EVENT,
                                     f"halted since {day} with no resumption listed: {what}"))
    return findings


def halt_status(symbol: str, now: datetime, news: object, halts: object = None,
                listing: object = None) -> dict:
    """{"status": CLEAR|EVENT|UNKNOWN, "findings": [...]}. Never raises.

    Two required sources: the Nasdaq halt feed (`halts`, #144) and news headlines (`news`).
    EVENT if either shows a halt; CLEAR only when both load cleanly with none; otherwise
    UNKNOWN. A missing feed result (None) is UNKNOWN, never "no halts". `listing`
    (tools.listing.parse_asset result) must prove a Nasdaq, NYSE or NYSE American listing, or
    the halt check is UNKNOWN (#168); a missing listing (None) is UNKNOWN too."""
    if not _compact(symbol) or not _aware(now):
        return {"status": UNKNOWN, "findings": [_finding(
            "halt", "gate", UNKNOWN, "event gate called without a symbol or now")]}
    findings = _feed_halt_findings(symbol, now, halts) + _news_halt_findings(symbol, now, news)
    problem = listing_problem(listing, symbol)
    if problem:
        findings.append(_finding("halt", "listing", UNKNOWN,
                                 f"{problem}: cannot rule out a halt"))
    if any(f["status"] == EVENT for f in findings):
        status = EVENT
    elif findings:
        status = UNKNOWN
    else:
        status = CLEAR
    return {"status": status, "findings": findings}


def event_gate(
    symbol: str, now: datetime, window_end: datetime, *, calendar: object, filings: object,
    news: object, halts: object = None, fmp_calendar: object = None,
    listing: object = None, previous_calendar: object = None,
    secondary: tuple[tuple[str, SecondarySignal], ...] = SECONDARY_EARNINGS_SIGNALS,
) -> dict:
    """The combined gate result risk_check requires: {"status", "symbol", "checked_at",
    "window_end", "earnings", "halt", "findings", "reason"}. EVENT if any EVENT finding,
    CLEAR only when earnings and halt are both CLEAR, else UNKNOWN. Never raises."""
    earn = earnings_status(symbol, now, window_end, calendar=calendar, filings=filings,
                           news=news, fmp_calendar=fmp_calendar,
                           previous_calendar=previous_calendar, secondary=secondary)
    halt = halt_status(symbol, now, news, halts, listing)
    findings = earn["findings"] + halt["findings"]
    if any(f["status"] == EVENT for f in findings):
        status = EVENT
    elif earn["status"] == CLEAR and halt["status"] == CLEAR:
        status = CLEAR
    else:
        status = UNKNOWN
    if status == CLEAR:
        label = CALENDAR_SOURCES.get(earn["calendar_source"], "calendar")
        reason = (f"no earnings through {earn['clear_through']} ({label}); last 8-K item "
                  f"2.02 filed {earn['last_item_202']}; no halt today")
    else:
        # EVENT findings first, then UNKNOWN: the two kinds stay distinct and labelled
        ordered = sorted(findings, key=lambda f: f["status"] != EVENT)
        reason = "; ".join(f"{f['status']} ({f['source']}): {f['reason']}" for f in ordered)
    sym = symbol.strip().upper() if isinstance(symbol, str) else ""
    return {
        "status": status, "symbol": sym,
        "checked_at": now.astimezone(NY).isoformat() if _aware(now) else None,
        "window_end": window_end.astimezone(NY).isoformat() if _aware(window_end) else None,
        "earnings": earn, "halt": halt, "findings": findings, "reason": reason,
    }
