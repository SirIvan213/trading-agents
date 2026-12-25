"""Shared offline helpers for the Phase 4B order-path tests (no network, no Claude API)."""
from __future__ import annotations

import itertools
import json
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from agents.schemas import ExitPlanRecord
from journal.log import APPROVED, Journal
from pipeline.ledger import PlanLedger
from tests.fakes import HaltFeedFake

NY = ZoneInfo("America/New_York")
AS_OF = datetime(2026, 10, 19, 10, 15, tzinfo=NY)  # a Monday
T0 = AS_OF + timedelta(seconds=30)  # "just after" the plan was made


def plan(plan_id: str = "plan-1", **over) -> ExitPlanRecord:
    """TSLA plan: entry 364.18, stop 358.32, target 370.04 (risk 5.86). Sizes to 8 shares."""
    d = {
        "plan_id": plan_id, "symbol": "TSLA", "setup": "level", "entry": "364.18",
        "stop": "358.32", "target": "370.04", "risk_per_share": "5.86",
        "reward_to_risk": "1.00", "time_exit": "15:55", "entry_level": "last_close",
        "structure_level": "vwap", "as_of": AS_OF.isoformat(), "last_close": "364.18",
    }
    d.update(over)
    return ExitPlanRecord(**d)


def sealed_ledger(plans: Iterable[ExitPlanRecord] | None = None, symbol: str = "TSLA",
                  accept: bool = True) -> PlanLedger:
    led = PlanLedger(symbol)
    for p in [plan()] if plans is None else plans:
        led.record(p)
    led.seal(accept=accept)
    return led


class StepClock:
    """A clock that returns the given times in order, then repeats the last. Counts calls."""

    def __init__(self, *times: datetime) -> None:
        self.times = list(times)
        self.calls = 0

    def __call__(self) -> datetime:
        i = min(self.calls, len(self.times) - 1)
        self.calls += 1
        return self.times[i]


_APPROVALS = itertools.count(1)


def approved_entry(when: datetime, max_loss: str = "1.00", *, symbol: str = "TSLA",
                   qty: int = 8, run_id: str | None = None,
                   plan_id: str = "plan-1", plan_age_s: int = 300) -> dict:
    """An "approved_not_sent" entry as order_flow writes it: the fields day_state replays
    (journal/orders.py). Each call gets its own run id, so its own client_order_id. The plan
    is taken as made at `when`, so it expires `plan_age_s` later (limits.max_plan_age_s)."""
    from journal.orders import client_order_id
    run_id = run_id or f"run-{next(_APPROVALS):06d}"
    return {"status": APPROVED, "approved_at": when.isoformat(), "max_loss": max_loss,
            "run_id": run_id, "plan_id": plan_id, "symbol": symbol,
            "order": {"symbol": symbol, "side": "buy", "qty": qty},
            "client_order_id": client_order_id(run_id, plan_id),
            "expires_at": (when + timedelta(seconds=plan_age_s)).isoformat()}


def sent_order(when: datetime, max_loss: str = "1.00", **kw) -> list[dict]:
    """An approved order that was sent ("submitting"): it took a trade slot (#109)."""
    a = approved_entry(when, max_loss, **kw)
    return [a, {"status": "submitting", "client_order_id": a["client_order_id"],
                "at": (when + timedelta(seconds=1)).isoformat()}]


def closed_trade(when: datetime, max_loss: str = "1.00", *, pnl: str = "10.00",
                 closed_by: str = "target", symbol: str = "TSLA", qty: int = 8) -> list[dict]:
    """An approved order and the lifecycle events of a whole trade (submitted, filled,
    closed), so it no longer holds a position (#109)."""
    a = approved_entry(when, max_loss, symbol=symbol, qty=qty)
    cid = a["client_order_id"]

    def ev(status: str, seconds: int, **fields: object) -> dict:
        return {"status": status, "client_order_id": cid,
                "at": (when + timedelta(seconds=seconds)).isoformat(), **fields}

    return [a, ev("submitting", 1), ev("submitted", 2),
            ev("filled", 3, filled_qty=qty, avg_price="100.00"),
            ev("closed", 60, closed_by=closed_by, realized_pnl=pnl)]


def journal_with(path: Path, entries: Iterable[dict]) -> Journal:
    j = Journal(path)
    for e in entries:
        j.append(e)
    return j


def raw_lines(j: Journal) -> list[dict]:
    if not j.path.exists():
        return []
    return [json.loads(x) for x in j.path.read_text(encoding="utf-8").splitlines() if x.strip()]


# ---- live quotes and slippage (#68) ----

def fresh_quote(entry: str | Decimal, now: datetime, spread: str = "0.02",
                age_s: float = 1) -> dict:
    """An Alpaca latestQuote whose ask equals `entry` and whose bid is `spread` below it,
    stamped `age_s` seconds before `now` (a naive `now` gives a quote at the same wall time)."""
    ask = Decimal(str(entry))
    bid = ask - Decimal(spread)
    t = now - timedelta(seconds=age_s)
    return {"ap": float(ask), "bp": float(bid), "t": t.isoformat()}


class QuoteSource:
    """A `Quotes` callable (symbol -> latestQuote) that counts its reads and remembers symbols.
    `quote` may be a dict, None, or a callable(symbol) -> object (to raise or change per read)."""

    def __init__(self, quote: object) -> None:
        self.quote = quote
        self.calls = 0
        self.symbols: list[str] = []

    def __call__(self, symbol: str) -> object:
        self.calls += 1
        self.symbols.append(symbol)
        return self.quote(symbol) if callable(self.quote) else self.quote


def quotes_at(now: datetime, entry: str | Decimal = "364.18", spread: str = "0.02",
              age_s: float = 1) -> QuoteSource:
    """A quote source for the TSLA test plan, fresh at `now` (ask == entry)."""
    return QuoteSource(fresh_quote(entry, now, spread, age_s))


def with_slippage(order: dict, limits, slippage: str | Decimal | None = None) -> dict:
    """A copy of a hand-built order with a valid slippage allowance (default: the minimum
    allowance for its entry), so risk_check judges the rule under test and not the missing field."""
    from tools.slippage import minimum_allowance
    out = dict(order)
    out["slippage"] = str(minimum_allowance(Decimal(str(order["entry"])), limits)
                          if slippage is None else slippage)
    return out


class QuotingData:
    """Wraps a fake market-data object (FakeAllData) so snapshots() also returns a live
    latestQuote for `symbol`, stamped `age_s` before the clock's latest reading (read without
    advancing a StepClock). Lets run_decision's `quotes_from(data)` find a fresh quote at the
    time propose() and approve() read it (#68). Every other attribute is the wrapped object's."""

    def __init__(self, inner, clock, symbol: str, entry: str, spread: str = "0.02",
                 age_s: float = 1, quiet_gate: bool = True) -> None:
        # quiet_gate: the event gate (#112) reads CLEAR from the wrapped data, so a test of the
        # order flow is not decided by the fixture's halt headline; False keeps the raw data
        self._inner = QuietGateData(inner) if quiet_gate else inner
        self._clock = clock
        self.symbol, self.entry, self.spread, self.age_s = symbol, entry, spread, age_s
        self.quote_reads = 0

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def _last_reading(self) -> datetime:
        times = getattr(self._clock, "times", None)
        if times:
            return times[max(0, min(self._clock.calls - 1, len(times) - 1))]
        return self._clock()

    def snapshots(self, symbols: list[str]) -> dict:
        out = self._inner.snapshots(symbols)
        if self.symbol in symbols and out.get(self.symbol) is None:
            self.quote_reads += 1
            q = fresh_quote(self.entry, self._last_reading(), self.spread, self.age_s)
            out[self.symbol] = {"latestQuote": q}
        return out


# ---- event gate inputs (#112): real tools.event_gate results built from small, honest inputs ----

def fmp_row(symbol: str, day: str, time: str | None = "bmo", confirmed: bool = True,
            **over) -> dict:
    """One FMP /stable/earnings-calendar row as returned with includeReportTimes=true (same
    shape as tests/fixtures/scenarios/build.py fmp_row and tests/fixtures/fmp/)."""
    row = {"symbol": symbol, "date": day, "epsActual": None, "epsEstimated": 1.12,
           "revenueActual": None, "revenueEstimated": 412000000, "time": time,
           "periodEnding": "2026-09-30", "fiscalPeriod": "Q3", "fiscalYear": 2026,
           "confirmed": confirmed, "lastUpdated": "2026-11-02"}
    row.update(over)
    return row


def calendar_ok(now: datetime, rows=(), *, fetched_at: datetime | None = None,
                start: date | None = None, end: date | None = None,
                background: bool = True) -> dict:
    """A parse_fmp_calendar result fetched a minute before `now`, covering [today, today+14].
    Other companies' background rows across the range are added unless background=False (a
    real whole-market reply is never empty or cut short; the gate treats those as UNKNOWN)."""
    from tests.fakes import background_rows
    from tools.earnings_calendar import parse_fmp_calendar
    today = now.astimezone(NY).date()
    start, end = start or today, end or today + timedelta(days=14)
    extra = background_rows(start, end) if background else []
    return parse_fmp_calendar([*rows, *extra], fetched_at or now - timedelta(minutes=1),
                              start, end)


# Real filer names for the common test symbols, so the news signal (#169) can match a headline
# that names the company ("Tesla to report ...").
FILER_NAMES = {"TSLA": "Tesla, Inc.", "AAPL": "Apple Inc.", "MSFT": "MICROSOFT CORP",
               "OMH": "Ohmyhome Ltd", "OMF": "OneMain Holdings, Inc.",
               "CEG": "Constellation Energy Corp",
               "TKC": "TURKCELL ILETISIM HIZMETLERI A S", "VNTR": "Ventara Inc."}


def submissions_202(now: datetime, days_ago: float = 30, items: str = "2.02,9.01",
                    symbol: str = "TSLA") -> dict:
    """EDGAR submissions with one 8-K carrying `items`, accepted `days_ago` days before `now`."""
    accepted = (now - timedelta(days=days_ago)).astimezone(ZoneInfo("UTC"))
    stamp = accepted.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return {
        "cik": "0000012345", "name": FILER_NAMES.get(symbol, f"{symbol} (fixture)"),
        "tickers": [symbol],
        "filings": {"recent": {
            "accessionNumber": ["0000012345-26-000001"], "filingDate": [stamp[:10]],
            "acceptanceDateTime": [stamp], "form": ["8-K"], "items": [items],
            "primaryDocument": ["8k.htm"]}, "files": []},
    }


def filings_ok(now: datetime, days_ago: float = 30, items: str = "2.02,9.01",
               symbol: str = "TSLA") -> dict:
    return {"ok": True, "submissions": submissions_202(now, days_ago, items, symbol)}


def news_item(symbol: str, headline: str, created_at: datetime) -> dict:
    t = created_at.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"id": 1, "headline": headline, "summary": "", "author": "fixture",
            "source": "fixture", "url": "https://example.invalid/n", "symbols": [symbol],
            "created_at": t, "updated_at": t}


def news_ok(items=()) -> dict:
    return {"ok": True, "news": {"news": list(items), "next_page_token": None}}


def halts_ok(now: datetime, items=(), *, fetched_ago_s: float = 5, pub_ago_s: float = 60,
             num_items: int | str | None = None) -> dict:
    """A clean, fresh halts input for the gate: parse_halt_feed over a synthetic feed fetched
    `fetched_ago_s` before `now`, published `pub_ago_s` before. `items` are halt_item_xml
    strings (#144)."""
    from tests.fakes import halt_feed_xml
    from tools.halt_feed import parse_halt_feed
    body = halt_feed_xml(now - timedelta(seconds=pub_ago_s), items, num_items=num_items)
    feed = parse_halt_feed(body)
    assert feed["ok"], feed
    return {"ok": True, "fetched_at": (now - timedelta(seconds=fetched_ago_s)).isoformat(),
            "feed": feed}


def window_end_for(now: datetime) -> datetime:
    return now.astimezone(NY).replace(hour=15, minute=55, second=0, microsecond=0)


def listing_ok(symbol: str, exchange: str = "NASDAQ") -> dict:
    """A clean listing input for the gate (#168): parse_asset over a synthetic Alpaca asset."""
    from tests.fakes import asset_reply
    from tools.listing import parse_asset
    return parse_asset(asset_reply(symbol, exchange), symbol)


def gate_for(symbol: str, now: datetime, *, calendar=None, filings=None, news=None,
             halts=None, listing=None, window_end: datetime | None = None, **kw) -> dict:
    """A real event_gate result; every input defaults to its clear form. listing=None means
    the default (a matching Nasdaq listing); to test a missing listing, call event_gate."""
    from tools.event_gate import event_gate
    if listing is None:
        # Built directly (not via parse_asset), so a test of another rule with a malformed
        # symbol still gets a matching Nasdaq listing.
        listing = {"ok": True, "symbol": symbol.strip().upper() if isinstance(symbol, str)
                   else "", "exchange": "NASDAQ"}
    return event_gate(
        symbol, now, window_end or window_end_for(now),
        calendar=calendar if calendar is not None else calendar_ok(now),
        filings=filings if filings is not None else filings_ok(now, symbol=symbol),
        news=news if news is not None else news_ok(),
        halts=halts if halts is not None else halts_ok(now), listing=listing, **kw)


def clear_gate(symbol: str, now: datetime) -> dict:
    """A real CLEAR event-gate result for `symbol` at `now` (asserted, so a broken helper cannot
    silently turn a risk test into something else)."""
    gate = gate_for(symbol, now)
    assert gate["status"] == "CLEAR", gate["reason"]
    return gate


def precheck_clear(monkeypatch) -> list[tuple]:
    """Stub run_decision's event-gate pre-check (#230) to CLEAR, so a test reaches the analysts
    and the ticket's own gate, which reads every source again (a CLEAR pre-check proves
    nothing later). Returns the (symbol, now, window_end) of each pre-check asked."""
    import pipeline.decide as decide
    calls: list[tuple] = []

    def clear(data, symbol: str, now: datetime, window_end: datetime) -> dict:
        calls.append((symbol, now, window_end))
        return {"status": "CLEAR", "scope": "symbol", "reason": "stubbed CLEAR (test)",
                "findings": [], "checked_at": now.astimezone(NY).isoformat(),
                "window_end": window_end.astimezone(NY).isoformat()}

    monkeypatch.setattr(decide, "event_precheck", clear)
    return calls


def events_clear():
    """An EventSource that reports CLEAR for whatever (symbol, now, window_end) it is asked."""
    calls: list[tuple] = []

    def source(symbol: str, now: datetime, window_end: datetime) -> dict:
        calls.append((symbol, now, window_end))
        return gate_for(symbol, now, window_end=window_end)

    source.calls = calls  # type: ignore[attr-defined]
    return source


def events_of(**inputs):
    """An EventSource built from gate_for inputs (calendar=, filings=, news=...)."""
    def source(symbol: str, now: datetime, window_end: datetime) -> dict:
        return gate_for(symbol, now, window_end=window_end, **inputs)
    return source


class QuietGateData(HaltFeedFake):
    """Wraps a fake data object so the event gate reads CLEAR from it: Alpha Vantage and FMP
    calendars with only other companies' rows, an item 2.02 filing 30 days ago, and the news
    without halt or earnings headlines. Every other attribute is the wrapped object's. Used
    where a test is about something else (the order flow) and runs through
    pipeline.decide.run_decision (#112)."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.halt_items = getattr(inner, "halt_items", ())  # listed halts the inner fake carries

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def earnings_calendar(self, start: date, end: date) -> dict:
        fetched = datetime.combine(start, datetime.min.time().replace(hour=8, minute=30),
                                   tzinfo=NY)
        from tests.fakes import background_rows
        return {"fetched_at": fetched.isoformat(), "from": start.isoformat(),
                "to": end.isoformat(), "reply": background_rows(start, end)}

    def av_earnings_calendar(self, start: date, end: date) -> dict:
        fetched = datetime.combine(start, datetime.min.time().replace(hour=8, minute=30),
                                   tzinfo=NY)
        from tests.fakes import av_csv
        return {"fetched_at": fetched.isoformat(), "from": start.isoformat(),
                "to": end.isoformat(), "reply": av_csv(start=start, end=end)}

    def submissions(self, symbol: str):
        return submissions_202(datetime(2026, 11, 3, 12, 0, tzinfo=NY), 30, symbol=symbol)

    def news(self, symbols, start, end):
        out = self._inner.news(symbols, start, end)
        self._note_now(end)  # the halt feed is fresh as of the gate's clock (#144)
        words = ("halt", "earnings", "quarterly results")
        # Quiet = no halt or earnings headline AND nothing unreadable: the gate treats an
        # item it cannot read (no valid time or headline) as a possible halt (UNKNOWN).
        out["news"] = [n for n in out["news"]
                       if isinstance(n, dict) and isinstance(n.get("headline"), str)
                       and n["headline"].strip() and _readable_time(n.get("created_at"))
                       and not any(w in n["headline"].lower() for w in words)]
        return out


def _readable_time(value) -> bool:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return False
    return dt.tzinfo is not None


def gate_for_order(order, now):
    """A real CLEAR gate for the order's symbol at `now`, for tests of other risk rules that
    call check_order directly. None when `now` is not a usable clock (check_order blocks that
    before it reads the gate). An order with no symbol gets a gate with an empty symbol."""
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        return None
    raw = order.get("symbol") if isinstance(order, dict) else None
    sym = raw.strip().upper() if isinstance(raw, str) else ""
    try:
        gate = clear_gate(sym or "TSLA", now)
    except (OverflowError, ValueError):  # a clock at the edge of the date range
        return None
    if not sym:
        gate["symbol"] = ""
    return gate


# ---- check_order on a real sized order, judged only by the gate (#112) ----

def _example_limits():
    from tools.config import CONFIG_DIR, load_limits
    return load_limits(CONFIG_DIR / "limits.example.json")


def sized_order(symbol: str = "TSLA") -> dict:
    """The TSLA test order (8 shares, 0.37 allowance) from size_position, under example limits."""
    from tools.size import Plan, size_position
    return size_position(Plan(symbol, Decimal("364.18"), Decimal("358.32"), Decimal("370.04")),
                         _example_limits(), slippage=Decimal("0.37"))["order"]


def verdict_for(gate, now: datetime, symbol: str = "TSLA") -> dict:
    """check_order for the sized order at `now` with this gate result and nothing else wrong."""
    from tools.risk_check import DayState, check_order
    return check_order(sized_order(symbol), _example_limits(), DayState(), now, gate=gate)


# ---- the paper broker, faked (Phase 5 PR 3: pipeline/send.py) ----

BROKER_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "alpaca_broker"


def broker_reply(body: dict, *, order_id: str = "ord-1", **over) -> dict:
    """Alpaca's reply to a bracket POST `body` (tools.broker.bracket_request), parsed:
    the saved bracket fixture with the request's id, symbol, quantity and limit price."""
    from tools.broker import parse_order
    raw = json.loads((BROKER_FIXTURES / "order_bracket_new.json").read_text(encoding="utf-8"))
    raw.update({"id": order_id, "client_order_id": body["client_order_id"],
                "symbol": body["symbol"], "qty": body["qty"],
                "limit_price": body["limit_price"]})
    for leg in raw.get("legs") or []:
        leg.update({"symbol": body["symbol"], "qty": body["qty"]})
        # the legs Alpaca makes from the request: target and stop (tools.broker checks them)
        if leg.get("type") == "limit":
            leg["limit_price"] = body["take_profit"]["limit_price"]
        elif leg.get("type") == "stop":
            leg["stop_price"] = body["stop_loss"]["stop_price"]
    raw.update(over)
    return parse_order(raw)


class FakePaperBroker:
    """The calls pipeline/send.py makes on tools.broker.AlpacaPaperBroker, offline. Records
    every call; `submit` / `lookup` / `verify` / `cancel` may be set to an exception to raise
    or (submit, lookup) a reply. By default the POST is accepted and a lookup finds the order
    once it was posted."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.held: dict[str, dict] = {}  # client_order_id -> the broker's order
        self.verify: Exception | None = None
        self.submit: object = None  # None: accept; an Exception: raise; a dict: reply
        self.lookup: object = "held"  # "held": what was posted; an Exception; a dict; None
        self.cancel: Exception | None = None
        self.hold_on_failure = False  # a failed POST that still created the order
        self.during_call = None  # called (with the method name) inside every call

    def _hook(self, name: str) -> None:
        if self.during_call is not None:
            self.during_call(name)

    def verify_paper_account(self) -> dict:
        self.calls.append(("verify",))
        self._hook("verify")
        if self.verify is not None:
            raise self.verify
        return {"account_number": "PA-FAKE", "status": "ACTIVE"}

    def submit_bracket(self, order: dict, client_order_id: str) -> dict:
        from tools.broker import bracket_request
        self.calls.append(("submit", client_order_id))
        self._hook("submit")
        body = bracket_request(order, client_order_id)
        if isinstance(self.submit, Exception):
            if self.hold_on_failure:
                self.held[client_order_id] = broker_reply(body)
            raise self.submit
        reply = self.submit if isinstance(self.submit, dict) else broker_reply(body)
        self.held[client_order_id] = reply
        return reply

    def get_order_by_client_id(self, client_order_id: str) -> dict | None:
        self.calls.append(("lookup", client_order_id))
        self._hook("lookup")
        if isinstance(self.lookup, Exception):
            raise self.lookup
        if self.lookup == "held":
            return self.held.get(client_order_id)
        return self.lookup  # type: ignore[return-value]

    def cancel_order(self, order_id: str) -> None:
        self.calls.append(("cancel", order_id))
        if self.cancel is not None:
            raise self.cancel

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]
