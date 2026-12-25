"""#230: the event gate before the analysts, and the Alpha Vantage calendar read at every scan.

  - pipeline.events.calendar_verdict / event_precheck: what the pre-check reads and says;
  - run_decision: the order is the SEC check, the event gate, the plan gate, the analysts. A
    symbol the gate does not clear makes no billed call and is not counted; a CLEAR proves
    nothing later (the gates at the ticket and at the re-check still run);
  - run_day: the calendar is read after each scan, even with no candidate, through the day's
    cache and the Alpha Vantage cap; a calendar that cannot prove any symbol clear alerts once;
  - two replays: Dec 24, 2026 with the gate UNKNOWN all day (no usable reference, as the
    server had it), and the quiet stretch Dec 24 - Jan 5 with no candidate, where the daily
    read keeps the #385 reference chain alive.

Offline: a fake clock, fake market data, synthetic Alpha Vantage replies (tests/av_shapes.py,
shapes only, made-up symbols), a real AvCalendarCache in tmp_path whose fetch is metered in a
real DailyBudget. No network, no billed call: every model client raises if it is touched.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime, time, timedelta

import pytest

import pipeline.decide as decide
import pipeline.run_day as rd
from evals.baseline import skipped as b0_skipped
from evals.funnel import day_reasons
from journal.log import Journal
from pipeline.budget import DailyBudget, config_from_dict
from pipeline.decide import EVENT_GATE_SKIP, SymbolSkipped, run_decision
from pipeline.events import (
    FMP_NOT_READ,
    AvCalendarCache,
    calendar_verdict,
    event_precheck,
    saved_av_path,
)
from pipeline.metering import metered_fetch
from pipeline.notify import summary_message
from pipeline.plan_gate import NO_PLANS, PlanGate
from pipeline.terminal import WatchedTerminal
from tests.av_shapes import NY, by_day, replies, roll, to_csv
from tests.fakes import asset_reply, fresh_halt_feed
from tests.order_helpers import submissions_202
from tests.test_orchestrator import clean_env, loopback_only  # noqa: F401  (autouse fixtures)
from tests.test_run_day import EXAMPLE, LIMITS, Clock, Data, Silent
from tools.event_gate import CLEAR, EVENT, UNKNOWN, reference_calendar

DEC_21, DEC_24 = date(2026, 12, 21), date(2026, 12, 24)
# every NYSE day of the stretch: Dec 25 and Jan 1 are holidays, the rest weekends
STRETCH = [DEC_24, date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30),
           date(2026, 12, 31), date(2027, 1, 4), date(2027, 1, 5)]
EVENT_SYMBOL = "EVTA"  # added to the Dec 24 reply on Dec 28: an estimate within 3 trading days


def at(day: date, hh: int = 9, mm: int = 30) -> datetime:
    return datetime.combine(day, time(hh, mm), tzinfo=NY)


class NoClient:
    """A model client that must never be touched: no billed call."""

    def __getattr__(self, name):
        raise AssertionError(f"a model client was used ({name}): a billed call")


class AvServer:
    """Alpha Vantage, faked: serves the fake day's synthetic CSV and records each request."""

    def __init__(self, clock, rows_by_day: dict[date, tuple]) -> None:
        self.clock, self.rows_by_day = clock, rows_by_day
        self.calls: list[date] = []

    def __call__(self):
        day = self.clock().astimezone(NY).date()
        self.calls.append(day)
        return to_csv(self.rows_by_day[day])


class GateData(Data):
    """run_day's test data (fresh, Nasdaq-listed, an item 2.02 30 days ago) with the event
    gate's other sources: the Alpha Vantage calendar through a real AvCalendarCache, quiet news
    and a fresh halt feed. FMP is a tripwire: the pre-check never reads it. `gap=False` makes
    every symbol fail the scan (no candidate)."""

    def __init__(self, clock, cache: AvCalendarCache, *, gap: bool = True) -> None:
        super().__init__(clock)
        self.cache, self.gap = cache, gap
        self.reads: Counter = Counter()

    def snapshots(self, symbols):
        out = super().snapshots(symbols)
        if not self.gap:
            for snap in out.values():
                snap["prevDailyBar"]["c"] = snap["dailyBar"]["o"]  # no gap: no candidate
        return out

    def av_earnings_calendar(self, start, end):
        self.reads["av"] += 1
        return self.cache.get(start, end)

    def av_reference_calendar(self, today):
        return self.cache.reference(today)

    def earnings_calendar(self, start, end):
        raise AssertionError("the FMP calendar was read")

    def news(self, symbols, start, end):
        self.reads["news"] += 1
        return {"news": []}

    def halt_feed(self):
        self.reads["halts"] += 1
        return fresh_halt_feed(self.clock())

    def listing(self, symbol):
        self.reads["listing"] += 1
        return asset_reply(symbol)

    def submissions(self, symbol):
        return submissions_202(self.clock(), 30, symbol=symbol)


def seed_chain(cache_dir, through: date = DEC_21) -> None:
    """The shaped replies saved Nov 9 - `through`, as AvCalendarCache saved them (the
    server's journal/cache). Dec 21's passes only against Dec 18's, Dec 18's against
    Dec 17's (the last to pass the old rules): the chain the reference is chosen from."""
    for r in replies():
        if r["day"] > through:
            continue
        path = saved_av_path(cache_dir, r["day"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "fetched_at": r["fetched_at"].isoformat(), "from": r["day"].isoformat(),
            "to": (r["day"] + timedelta(days=7)).isoformat(), "reply": to_csv(r["rows"])}),
            encoding="utf-8")


def dec_24_rows(*, with_event: bool = False) -> tuple:
    rows = by_day("2026-12-24")["rows"]
    if with_event:
        rows = tuple(sorted((*rows, (EVENT_SYMBOL, "2026-12-28")), key=lambda r: (r[1], r[0])))
    return rows


def gate_day(tmp_path, monkeypatch, day: date, rows_by_day, *, universe, gap=True,
             journal: Journal | None = None, **config_over):
    """A run_day Day for `day` with the REAL run_decision, a real budget and a real AV cache.
    `config_over` overrides config/run_day.example.json keys (scan_time, ...)."""
    clock = Clock(at(day))
    monkeypatch.setattr(rd, "HEARTBEAT_S", 900.0)
    config = config_from_dict({**EXAMPLE, "universe": universe, **config_over})
    budget = DailyBudget(config.caps, day, tmp_path / "state")
    server = AvServer(clock, rows_by_day)
    cache = AvCalendarCache(tmp_path / "cache", fetch=metered_fetch(budget, "av", server),
                            clock=clock)
    data = GateData(clock, cache, gap=gap)
    console, out = Silent(), []
    d = rd.Day(config=config, data=data, clients=NoClient(),
               journal=journal or Journal(tmp_path / "j.jsonl"), clock=clock,
               sleep=clock.sleep,
               terminal=WatchedTerminal(readline=console.readline, write=console.write),
               state_dir=tmp_path / "state", budget=budget, write=out.append)
    return d, server, data, out


def of(journal: Journal, status: str, day: date | None = None) -> list[dict]:
    def on(e):
        when = e.get("checked_at") or e.get("at")
        return day is None or (isinstance(when, str)
                               and datetime.fromisoformat(when).astimezone(NY).date() == day)
    return [e for e in journal.entries() if e.get("status") == status and on(e)]


def alerts(journal: Journal) -> list[str]:
    return [e.get("message", "") for e in journal.entries() if e.get("status") == "run_day_alert"]


@pytest.fixture
def no_plans(monkeypatch):
    """The plan gate, stubbed to NO_PLANS: a symbol that reaches it ends as a pre-AI PASS, so a
    CLEAR pre-check never reaches a model. Records the symbols it was asked about."""
    asked: list[str] = []

    def gate(sym, now, data, limits):
        asked.append(sym)
        return PlanGate(NO_PLANS, "plan_exit refused every setup", now.isoformat())

    monkeypatch.setattr(decide, "check_plans", gate)
    return asked


# ==================== calendar_verdict and event_precheck ====================

def cache_for(tmp_path, clock, rows_by_day):
    server = AvServer(clock, rows_by_day)
    return AvCalendarCache(tmp_path / "cache", fetch=server, clock=clock), server


def test_dec_24_without_a_reference_cannot_prove_any_symbol_clear(tmp_path):
    clock = Clock(at(DEC_24, 9, 40))
    cache, server = cache_for(tmp_path, clock, {DEC_24: dec_24_rows()})
    v = calendar_verdict(GateData(clock, cache), clock(), at(DEC_24, 12, 55))
    assert v["clear"] is False and v["reference_day"] is None and server.calls == [DEC_24]
    (problem,) = v["problems"]
    assert "rows start at 2026-12-28, after today 2026-12-24" in problem
    assert "no saved Alpha Vantage reply from the last 7 days passed the checks" in problem


def test_dec_24_with_the_dec_21_reference_clears_the_calendar(tmp_path):
    clock = Clock(at(DEC_24, 9, 40))
    seed_chain(tmp_path / "cache")
    cache, _ = cache_for(tmp_path, clock, {DEC_24: dec_24_rows()})
    v = calendar_verdict(GateData(clock, cache), clock(), at(DEC_24, 12, 55))
    assert v["clear"] is True and v["problems"] == [] and v["reference_day"] == "2026-12-21"
    assert v["fetched_at"] == at(DEC_24, 9, 40).isoformat()


def test_a_calendar_that_cannot_clear_anyone_reads_no_other_source(tmp_path):
    clock = Clock(at(DEC_24, 10, 0))
    cache, _ = cache_for(tmp_path, clock, {DEC_24: dec_24_rows()})
    data = GateData(clock, cache)
    pre = event_precheck(data, "SA", clock(), at(DEC_24, 12, 55))
    assert pre["status"] == UNKNOWN and pre["scope"] == "calendar"
    assert pre["reason"].startswith("UNKNOWN (alphavantage): earnings calendar rows start at "
                                    "2026-12-28")
    assert pre["findings"][0]["source"] == "alphavantage"
    assert data.reads == Counter({"av": 1})  # no news, halt feed, listing; never FMP


def test_with_a_clear_calendar_the_gate_decides_per_symbol_without_fmp(tmp_path):
    clock = Clock(at(DEC_24, 10, 0))
    seed_chain(tmp_path / "cache")
    cache, _ = cache_for(tmp_path, clock, {DEC_24: dec_24_rows(with_event=True)})
    data = GateData(clock, cache)  # its earnings_calendar (FMP) raises if read
    clear = event_precheck(data, "SB", clock(), at(DEC_24, 12, 55))
    assert clear["status"] == CLEAR and clear["scope"] == "symbol", clear["reason"]
    event = event_precheck(data, EVENT_SYMBOL, clock(), at(DEC_24, 12, 55))
    assert event["status"] == EVENT and event["scope"] == "symbol"
    assert "estimated earnings date 2026-12-28" in event["reason"]
    assert data.reads["halts"] == 2 and data.reads["news"] == 2


def test_the_pre_check_gives_fmp_a_failed_input_that_never_blocks():
    from tools.event_gate import fmp_calendar_events
    assert FMP_NOT_READ["ok"] is False and FMP_NOT_READ["source"] == "fmp"
    assert fmp_calendar_events("SB", at(DEC_24, 10), at(DEC_24, 12, 55),
                               {"fmp_calendar": FMP_NOT_READ}) == []


def test_a_halt_feed_failure_is_unknown_for_that_symbol(tmp_path):
    clock = Clock(at(DEC_24, 10, 0))
    seed_chain(tmp_path / "cache")
    cache, _ = cache_for(tmp_path, clock, {DEC_24: dec_24_rows()})
    data = GateData(clock, cache)
    data.halt_feed = lambda: (_ for _ in ()).throw(RuntimeError("HTTP 503 from /rss.aspx"))
    pre = event_precheck(data, "SB", clock(), at(DEC_24, 12, 55))
    assert pre["status"] == UNKNOWN and pre["scope"] == "symbol"
    assert "Nasdaq halt feed unavailable: HTTP 503 from /rss.aspx" in pre["reason"]


def test_a_pre_check_that_raises_is_unknown_never_a_pass(tmp_path, monkeypatch):
    clock = Clock(at(DEC_24, 10, 0))
    seed_chain(tmp_path / "cache")
    cache, _ = cache_for(tmp_path, clock, {DEC_24: dec_24_rows()})
    import pipeline.events as ev
    monkeypatch.setattr(ev, "event_gate", lambda *a, **k: 1 / 0)
    pre = event_precheck(GateData(clock, cache), "SB", clock(), at(DEC_24, 12, 55))
    assert pre["status"] == UNKNOWN and pre["scope"] == "error"
    assert "ZeroDivisionError" in pre["reason"]


@pytest.mark.parametrize(("now", "scope"), [
    (None, "error"), ("10:00", "error"),
    # naive: astimezone reads it as local time, so it gets as far as the calendar, which
    # this data object does not have
    (datetime(2026, 12, 24, 10, 0), "calendar"),
])
def test_a_pre_check_without_a_valid_time_is_unknown(tmp_path, now, scope):
    pre = event_precheck(object(), "SB", now, at(DEC_24, 12, 55))
    assert pre["status"] == UNKNOWN and pre["scope"] == scope


def test_a_gate_that_returns_no_result_is_unknown(tmp_path, monkeypatch):
    clock = Clock(at(DEC_24, 10, 0))
    seed_chain(tmp_path / "cache")
    cache, _ = cache_for(tmp_path, clock, {DEC_24: dec_24_rows()})
    import pipeline.events as ev
    monkeypatch.setattr(ev, "event_gate", lambda *a, **k: None)
    pre = event_precheck(GateData(clock, cache), "SB", clock(), at(DEC_24, 12, 55))
    assert pre["status"] == UNKNOWN and pre["scope"] == "error"


def test_a_failed_calendar_fetch_is_not_clear_with_its_reason(tmp_path):
    clock = Clock(at(DEC_24, 10, 0))

    def boom():
        raise RuntimeError("HTTP 503 from /query")

    cache = AvCalendarCache(tmp_path / "cache", fetch=boom, clock=clock)
    v = calendar_verdict(GateData(clock, cache), clock(), at(DEC_24, 12, 55))
    assert v["clear"] is False and v["fetched_at"] is None
    assert v["problems"] == ["earnings source unavailable: HTTP 503 from /query"]


# ==================== run_decision ====================

def decide_at(tmp_path, data, clock, *, counted=None, journal=None):
    journal = journal or Journal(tmp_path / "j.jsonl")
    counted = counted if counted is not None else []
    return run_decision("SB", data=data, clients=NoClient(), journal=journal, clock=clock,
                        ask=lambda _: "no", rounds=1, timeout_s=10,
                        before_analysts=lambda: counted.append(1)), journal


def test_a_skip_by_the_event_gate_makes_no_billed_call_and_is_not_counted(tmp_path,
                                                                           no_plans):
    clock = Clock(at(DEC_24, 10, 0))
    cache, _ = cache_for(tmp_path, clock, {DEC_24: dec_24_rows()})
    counted: list = []
    with pytest.raises(SymbolSkipped) as info:
        decide_at(tmp_path, GateData(clock, cache), clock, counted=counted)
    exc = info.value
    assert exc.kind == EVENT_GATE_SKIP and exc.gate["scope"] == "calendar"
    assert exc.reason.startswith("event gate UNKNOWN: UNKNOWN (alphavantage): earnings "
                                 "calendar rows start at 2026-12-28")
    assert counted == [] and no_plans == []  # not a decision; the plan gate never ran
    (entry,) = Journal(tmp_path / "j.jsonl").entries()
    assert entry["status"] == "skipped" and entry["skip"] == EVENT_GATE_SKIP
    assert entry["gate_status"] == UNKNOWN and entry["gate_scope"] == "calendar"
    assert entry["symbol"] == "SB" and entry["checked_at"] == at(DEC_24, 10, 0).isoformat()
    assert entry["reason"] == exc.reason[:decide.MAX_SKIP_REASON] and entry["run_id"]
    rec = json.loads(next((tmp_path / "records").rglob("*.json")).read_text(encoding="utf-8"))
    assert rec["outcome"]["status"] == "skipped" and rec["error"] is None
    assert rec["event_gate"]["status"] == UNKNOWN and rec["event_gate"]["scope"] == "calendar"
    assert rec["plan_gate"] is None and rec["analysts"] == {}


def test_the_order_is_sec_then_event_gate_then_plan_gate(tmp_path, monkeypatch):
    seen: list[str] = []
    real_sec = decide.reporting_check
    monkeypatch.setattr(decide, "reporting_check",
                        lambda *a: seen.append("sec") or real_sec(*a))
    monkeypatch.setattr(decide, "event_precheck", lambda data, sym, now, end: seen.append(
        "event") or {"status": CLEAR, "scope": "symbol", "reason": "", "findings": [],
                     "checked_at": now.isoformat(), "window_end": end.isoformat()})
    monkeypatch.setattr(decide, "check_plans", lambda *a: seen.append("plans") or PlanGate(
        NO_PLANS, "plan_exit refused every setup", None))
    clock = Clock(at(DEC_24, 10, 0))
    cache, _ = cache_for(tmp_path, clock, {DEC_24: dec_24_rows()})
    result, _ = decide_at(tmp_path, GateData(clock, cache), clock)
    assert seen == ["sec", "event", "plans"] and result.pre_ai


def test_the_pre_check_asks_for_the_tickets_window_at_the_sec_checks_reading(tmp_path,
                                                                             monkeypatch):
    asked: list = []
    monkeypatch.setattr(decide, "event_precheck", lambda data, sym, now, end: asked.append(
        (sym, now, end)) or {"status": EVENT, "scope": "symbol", "reason": "EVENT (x): y",
                             "findings": [], "checked_at": now.isoformat(),
                             "window_end": end.isoformat()})
    monkeypatch.setattr(decide, "reporting_check",
                        lambda data, sym, now: {"covered": True, "reason": None})
    clock = Clock(at(DEC_24, 10, 0))
    with pytest.raises(SymbolSkipped):
        decide_at(tmp_path, object(), clock)
    # Dec 24 is an early close: the flat-by is 12:55, as order_flow.gate_window_end says
    assert asked == [("SB", at(DEC_24, 10, 0), at(DEC_24, 12, 55))]


def test_a_skip_the_journal_cannot_take_is_still_a_skip(tmp_path, monkeypatch):
    from journal.log import JournalError

    def fail(self, entry):
        raise JournalError("journal write failed (OSError)")

    monkeypatch.setattr(Journal, "append", fail)
    clock = Clock(at(DEC_24, 10, 0))
    cache, _ = cache_for(tmp_path, clock, {DEC_24: dec_24_rows()})
    with pytest.raises(SymbolSkipped):
        decide_at(tmp_path, GateData(clock, cache), clock)


def test_the_pre_check_adds_no_alpha_vantage_or_fmp_request(tmp_path, monkeypatch):
    """The same per-day caches as the ticket: the morning's saved reply serves the pre-check
    and the ticket's gate alike, and FMP is never read before the analysts."""
    clock = Clock(at(DEC_24, 9, 40))
    budget = DailyBudget(config_from_dict(EXAMPLE).caps, DEC_24, tmp_path / "state")
    budget.open_day(started_today=False)
    server = AvServer(clock, {DEC_24: dec_24_rows()})
    cache = AvCalendarCache(tmp_path / "cache", fetch=metered_fetch(budget, "av", server),
                            clock=clock)
    data = GateData(clock, cache)
    calendar_verdict(data, clock(), at(DEC_24, 12, 55))  # run_day's read at the scan
    for _ in range(5):
        clock.advance(60)
        with pytest.raises(SymbolSkipped):
            decide_at(tmp_path, data, clock)
    snap = budget.snapshot()
    assert server.calls == [DEC_24] and snap["av_calls"] == 1 and snap["fmp_requests"] == 0


# --- a CLEAR pre-check proves nothing later ---------------------------------------------------

def test_a_clear_pre_check_still_meets_the_gate_at_the_ticket(monkeypatch, tmp_path):
    """The halt feed shows a halt only after the pre-check: the ticket's own gate refuses."""
    from pipeline.scenarios import ScenarioData
    from tests.fakes import halt_item_xml
    from tests.test_phase5_gate_d import run_scenario

    original = ScenarioData.halt_feed
    reads = []

    def later_halted(self):
        reads.append(1)
        if len(reads) == 1:  # the pre-check's read
            return original(self)
        item = halt_item_xml("BRKO", "T1", halt_date="11/03/2026", halt_time="10:58:00")
        return fresh_halt_feed(self.as_of() - timedelta(seconds=20), [item])

    monkeypatch.setattr(ScenarioData, "halt_feed", later_halted)
    result, journal, asked, client = run_scenario(monkeypatch, tmp_path, "clean-buy")
    assert result.trader.decision.action == "BUY"  # the pre-check said CLEAR: models ran
    p = result.proposal
    assert p.ok is False and p.stage == "risk" and "Nasdaq trade halt today: T1" in p.reason
    assert result.outcome.status == "no_order" and asked == []


def test_red_flag_is_now_skipped_before_any_model_call(monkeypatch, tmp_path):
    """#112's proof scenario without the bypass: the gate refuses it before the analysts."""
    from tests.test_phase5_gate_d import run_scenario

    counted: list = []
    monkeypatch.setattr(decide, "reporting_check",
                        lambda data, sym, now: {"covered": True, "reason": None})
    with pytest.raises(SymbolSkipped) as info:
        run_scenario(monkeypatch, tmp_path, "red-flag", before_analysts=lambda: counted.append(1))
    assert info.value.kind == EVENT_GATE_SKIP and info.value.gate["status"] == EVENT
    assert "earnings today 2026-11-03" in info.value.reason
    assert "FMP" not in info.value.reason  # FMP is read at the ticket only
    assert counted == []


def _av_down(monkeypatch):
    from pipeline.scenarios import ScenarioData
    monkeypatch.setattr(ScenarioData, "av_earnings_calendar", lambda self, s, e: (
        _ for _ in ()).throw(RuntimeError("HTTP 503 from /query")))


def _halt_headline(monkeypatch):
    from pipeline.scenarios import ScenarioData
    from tests.order_helpers import news_item
    original = ScenarioData.news

    def with_halt(self, symbols, start, end):
        out = original(self, symbols, start, end)
        halt = news_item("BRKO", "Trading halted in BRKO pending news", end - timedelta(minutes=5))
        return {**out, "news": [*out["news"], halt]}

    monkeypatch.setattr(ScenarioData, "news", with_halt)


def _feed(make):
    def patch(monkeypatch):
        from pipeline.scenarios import ScenarioData
        monkeypatch.setattr(ScenarioData, "halt_feed", make)
    return patch


def _ludp(self):
    from tests.fakes import halt_item_xml
    item = halt_item_xml("BRKO", "LUDP", halt_date="11/03/2026", halt_time="10:58:10.500")
    return fresh_halt_feed(self.as_of() - timedelta(seconds=25), [item])


def _feed_down(self):
    raise RuntimeError("HTTP 503 from /rss.aspx")


def _feed_cut(self):
    from tests.fakes import halt_feed_xml, halt_item_xml
    now = self.as_of()
    body = halt_feed_xml(now - timedelta(seconds=60),
                         [halt_item_xml("QQQQ", "T1", halt_date="11/03/2026")], num_items=4)
    return {"fetched_at": (now - timedelta(seconds=5)).isoformat(), "body": body}


def _feed_stale(self):
    return fresh_halt_feed(self.as_of() - timedelta(minutes=4))


@pytest.mark.parametrize(("change", "status", "words"), [
    (_av_down, UNKNOWN, "earnings source unavailable: HTTP 503 from /query"),
    (_halt_headline, EVENT, "trading halt today: 'Trading halted in BRKO pending news'"),
    (_feed(_ludp), EVENT, "Nasdaq trade halt today: LUDP"),
    (_feed(_feed_down), UNKNOWN, "Nasdaq halt feed unavailable: HTTP 503 from /rss.aspx"),
    (_feed(_feed_cut), UNKNOWN, "cut short"),
    (_feed(_feed_stale), UNKNOWN, "Nasdaq halt feed is stale"),
], ids=["av-503", "halt-headline", "ludp", "feed-503", "feed-cut", "feed-stale"])
def test_the_ticket_refusal_scenarios_are_now_skipped_before_any_model(
        monkeypatch, tmp_path, change, status, words):
    """The twins of the #112 and #144 end-to-end refusals (tests/test_phase5_gate_d.py and
    _e.py, which now turn the pre-check off to prove the ticket's gate on its own): with the
    real SEC check and the real pre-check, each is skipped before the analysts, uncounted."""
    from tests.test_phase5_gate_d import run_scenario
    change(monkeypatch)
    counted: list = []
    with pytest.raises(SymbolSkipped) as info:
        run_scenario(monkeypatch, tmp_path, "clean-buy",
                     before_analysts=lambda: counted.append(1))
    assert info.value.kind == EVENT_GATE_SKIP and info.value.gate["status"] == status
    assert words in info.value.reason and counted == []


def test_a_clear_pre_check_adds_no_fmp_read_on_the_way_to_the_ticket(monkeypatch, tmp_path):
    """clean-buy through the ticket and the approval: the FMP calendar is read exactly as
    often with the real pre-check as with none (the ticket and the re-check, never before)."""
    from pipeline.scenarios import ScenarioData
    from tests.test_phase5_gate_d import run_scenario
    original = ScenarioData.earnings_calendar
    reads: list[str] = []

    def counted(self, start, end):
        reads.append("fmp")
        return original(self, start, end)

    monkeypatch.setattr(ScenarioData, "earnings_calendar", counted)
    result, *_ = run_scenario(monkeypatch, tmp_path, "clean-buy")
    assert result.proposal.ok and result.outcome.status == "approved_not_sent"
    with_pre = len(reads)
    reads.clear()
    other = tmp_path / "bypassed"
    other.mkdir()
    again, *_ = run_scenario(monkeypatch, other, "clean-buy", bypass_event_precheck=True)
    assert again.outcome.status == "approved_not_sent"
    assert with_pre == len(reads) == 2


# ==================== run_day ====================

def test_the_calendar_is_read_at_the_scan_even_with_no_candidate(tmp_path, monkeypatch):
    seed_chain(tmp_path / "cache")
    day, server, data, out = gate_day(tmp_path, monkeypatch, DEC_24, {DEC_24: dec_24_rows()},
                                      universe=["SA", "SB"], gap=False)
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    assert server.calls == [DEC_24]  # once for the day: the cycles reuse the saved reply
    assert saved_av_path(tmp_path / "cache", DEC_24).exists()
    (cal,) = of(day.journal, "run_day_calendar")
    assert cal["clear"] is True and cal["reference_day"] == "2026-12-21"
    assert cal["at"] == at(DEC_24, 9, 40).isoformat()
    assert alerts(day.journal) == [] and of(day.journal, "skipped") == []
    snap = day.budget.snapshot()
    assert (snap["decisions"], snap["av_calls"], snap["fmp_requests"]) == (0, 1, 0)


@pytest.mark.parametrize("scan_time", ["09:42", "09:50"])  # 09:50: the server's
def test_the_calendar_read_follows_the_configured_scan_time(tmp_path, monkeypatch, scan_time):
    """Not a fixed 09:40: the read comes right after the scan at config scan_time, before the
    first cycle's scan and before any candidate is decided. 09:42 is before the entry window
    (09:45), so only the read at the scan can explain a request at 09:42."""
    seed_chain(tmp_path / "cache")
    day, server, data, out = gate_day(tmp_path, monkeypatch, DEC_24, {DEC_24: dec_24_rows()},
                                      universe=["SA"], scan_time=scan_time)
    monkeypatch.setattr(decide, "check_plans", lambda sym, now, data, limits: PlanGate(
        NO_PLANS, "plan_exit refused every setup", now.isoformat()))
    real = server.__call__
    asked_at: list[datetime] = []

    def timed():
        asked_at.append(day.clock())
        return real()

    day.data.cache.fetch = metered_fetch(day.budget, "av", timed)
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    hh, mm = map(int, scan_time.split(":"))
    assert asked_at == [at(DEC_24, hh, mm)]
    (cal,) = of(day.journal, "run_day_calendar")
    assert cal["at"] == at(DEC_24, hh, mm).isoformat() and cal["clear"] is True
    order = [e["status"] for e in day.journal.entries()
             if e["status"] in ("run_day_scan", "run_day_calendar", "pass", "skipped")]
    assert order[:4] == ["run_day_scan", "run_day_calendar", "run_day_scan", "pass"]


def test_a_failed_morning_read_is_retried_after_a_scan_within_the_cap(tmp_path, monkeypatch):
    seed_chain(tmp_path / "cache")
    day, server, data, out = gate_day(tmp_path, monkeypatch, DEC_24, {DEC_24: dec_24_rows()},
                                      universe=["SA"], gap=False)
    served = server.__call__
    fails = {"left": 2}

    def flaky():
        if fails["left"]:
            fails["left"] -= 1
            server.calls.append(day.clock().astimezone(NY).date())
            raise RuntimeError("HTTP 503 from /query")
        return served()

    day.data.cache.fetch = metered_fetch(day.budget, "av", flaky)
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    assert len(server.calls) == 3 and day.budget.snapshot()["av_calls"] == 3
    first, second = of(day.journal, "run_day_calendar")
    assert first["clear"] is False and "HTTP 503 from /query" in first["problems"][0]
    assert second["clear"] is True
    assert len([a for a in alerts(day.journal) if "cannot prove any symbol" in a]) == 1
    assert any("can prove symbols clear again" in line for line in out)


def test_check_calendar_journals_each_change_and_alerts_once_per_hold(tmp_path, monkeypatch):
    day, *_ = gate_day(tmp_path, monkeypatch, DEC_24, {DEC_24: dec_24_rows()}, universe=["SA"])
    verdicts = iter([
        {"clear": False, "problems": ["p1"], "fetched_at": None, "reference_day": None},
        {"clear": False, "problems": ["p2"], "fetched_at": None, "reference_day": None},
        {"clear": True, "problems": [], "fetched_at": "x", "reference_day": "2026-12-21"},
        {"clear": True, "problems": [], "fetched_at": "x", "reference_day": "2026-12-21"},
    ])
    monkeypatch.setattr(rd, "calendar_verdict", lambda *a: next(verdicts))
    for _ in range(4):
        rd.check_calendar(day, LIMITS)
    notes = of(day.journal, "run_day_calendar")
    assert [n["clear"] for n in notes] == [False, True]
    assert len(alerts(day.journal)) == 1 and "p1" in alerts(day.journal)[0]


def test_check_calendar_never_raises(tmp_path, monkeypatch):
    day, *_ = gate_day(tmp_path, monkeypatch, DEC_24, {DEC_24: dec_24_rows()}, universe=["SA"])
    monkeypatch.setattr(rd, "calendar_verdict", lambda *a: 1 / 0)
    v = rd.check_calendar(day, LIMITS)
    assert v["clear"] is False and "ZeroDivisionError" in v["problems"][0]
    assert day.calendar_clear is False


def test_an_event_gate_skip_is_not_retried_after_a_restart(tmp_path, monkeypatch):
    j = Journal(tmp_path / "j.jsonl")
    j.append({"status": "skipped", "symbol": "SA", "run_id": "r1", "reason": "event gate EVENT",
              "checked_at": at(DEC_24, 10, 0).isoformat(), "skip": EVENT_GATE_SKIP,
              "gate_status": EVENT, "gate_scope": "symbol"})
    assert rd.skipped_today(j, DEC_24) == {"SA"}


# ==================== replay: Dec 24, the gate UNKNOWN all day ====================

def test_replay_dec_24_with_the_calendar_unknown_all_day(tmp_path, monkeypatch, no_plans):
    """As the server had it: no usable reference, so the Dec 24 reply ("rows start at
    2026-12-28") cannot prove any symbol clear. Every candidate is journaled as an event-gate
    skip, no model is called, nothing is counted, one Alpha Vantage request all day."""
    universe = ["SA", "SB", "SC", "SD", "SE"]
    day, server, data, out = gate_day(tmp_path, monkeypatch, DEC_24, {DEC_24: dec_24_rows()},
                                      universe=universe)
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    j = day.journal
    (cal,) = of(j, "run_day_calendar")
    assert cal["clear"] is False and cal["reference_day"] is None
    assert "rows start at 2026-12-28, after today 2026-12-24" in cal["problems"][0]
    (alert,) = alerts(j)
    assert "cannot prove any symbol clear" in alert and "pipeline.check_av_calendar" in alert
    skips = of(j, "skipped")
    assert sorted(e["symbol"] for e in skips) == universe  # each once, at its cycle
    assert {(e["skip"], e["gate_status"], e["gate_scope"]) for e in skips} == {
        (EVENT_GATE_SKIP, UNKNOWN, "calendar")}
    assert no_plans == [] and data.reads["news"] == 0 and data.reads["halts"] == 0
    snap = day.budget.snapshot()
    assert (snap["decisions"], snap["tokens_used"], snap["av_calls"], snap["fmp_requests"]) \
        == (0, 0, 1, 0)
    assert server.calls == [DEC_24] and saved_av_path(tmp_path / "cache", DEC_24).exists()
    (end,) = of(j, "run_day_end")
    assert end["reason"] == "entry window closed" and end["decisions"] == 0
    # B0 and the funnel see each candidate as skipped (their slot used, no decision)
    entries = list(j.entries())
    assert {s for d, s in b0_skipped(entries) if d == DEC_24} == set(universe)
    assert {s for d, s in day_reasons(entries)[1] if d == DEC_24} == set(universe)
    summary = summary_message(entries, {}, DEC_24, {"decisions": 0}, end["reason"], dd="n/a")
    assert ("Skipped by the event gate 5 (5 because the earnings calendar could not prove any "
            "symbol clear).") in summary.body


def test_replay_dec_24_with_the_dec_21_reference_decides_per_symbol(tmp_path, monkeypatch,
                                                                    no_plans):
    """The same day once #392's reference is saved: the calendar clears, the symbol with an
    estimate on Dec 28 is skipped by the gate, the other goes on to the plan gate."""
    seed_chain(tmp_path / "cache")
    day, server, data, out = gate_day(tmp_path, monkeypatch, DEC_24,
                                      {DEC_24: dec_24_rows(with_event=True)},
                                      universe=[EVENT_SYMBOL, "SB"])
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    j = day.journal
    (cal,) = of(j, "run_day_calendar")
    assert cal["clear"] is True and cal["reference_day"] == "2026-12-21"
    (skip,) = of(j, "skipped")
    assert skip["symbol"] == EVENT_SYMBOL and skip["gate_status"] == EVENT
    assert skip["gate_scope"] == "symbol" and "estimated earnings date 2026-12-28" in \
        skip["reason"]
    assert no_plans == ["SB"]  # the CLEAR symbol reached the plan gate; the EVENT one never
    (passed,) = of(j, "pass")
    assert passed["symbol"] == "SB" and passed["pre_ai"] is True
    snap = day.budget.snapshot()
    assert (snap["decisions"], snap["av_calls"], snap["fmp_requests"]) == (0, 1, 0)
    assert alerts(j) == []


# ==================== replay: the quiet stretch, Dec 24 - Jan 5 ====================

def stretch_rows() -> dict[date, tuple]:
    """Dec 24's shaped reply, then each NYSE day the previous one rolled forward (#385's
    simulation, as tests/test_av_calendar_shape.py builds it)."""
    rows = dec_24_rows()
    out = {DEC_24: rows}
    for i, d in enumerate(STRETCH[1:]):
        rows = roll(rows, d, start=90000 + 1000 * i)
        out[d] = rows
    return out


def test_replay_a_quiet_stretch_keeps_the_reference_chain_alive(tmp_path, monkeypatch):
    """No candidate on any day from Dec 24 to Jan 5 (no BUY ever reaches the ticket). The read
    at the scan saves a reply every NYSE day, so each day's reference is the day before and
    every day's calendar clears: one Alpha Vantage request a day, no decision."""
    seed_chain(tmp_path / "cache")
    rows = stretch_rows()
    journal = Journal(tmp_path / "j.jsonl")
    previous = DEC_21
    for d in STRETCH:
        day, server, data, out = gate_day(tmp_path, monkeypatch, d, rows, universe=["SA", "SB"],
                                          gap=False, journal=journal)
        assert rd.run_day(day, limits=LIMITS) == rd.OK
        (cal,) = of(journal, "run_day_calendar", d)
        assert cal["clear"] is True, (d, cal["problems"])
        assert cal["reference_day"] == previous.isoformat(), d
        snap = day.budget.snapshot()
        assert (server.calls, snap["av_calls"], snap["decisions"]) == ([d], 1, 0), d
        previous = d
    assert alerts(journal) == []


def test_without_the_daily_read_the_same_stretch_loses_its_reference(tmp_path):
    """The contrast (#230's reason): replies saved only on days a BUY reaches the gate. With
    none after Dec 24, the reference is gone from Jan 4 (11 days later), and the day's reply
    is held to the old rules, which a holiday week fails."""
    from tests.av_shapes import parsed, parsed_reply
    rows = stretch_rows()
    saved = [parsed_reply(r["day"].isoformat()) for r in replies()]  # through Dec 24
    for d in STRETCH[1:]:
        ref, _ = reference_calendar(d, saved)
        cal = parsed(rows[d], at(d, 9, 40))
        from tools.event_gate import calendar_problems
        problems = calendar_problems(at(d, 10), at(d, 15, 55), cal, ref)
        if (d - DEC_24).days <= 7:
            assert ref is not None and problems == [], d
        else:
            assert ref is None, d
            assert problems and "too sparse" in problems[0], (d, problems)
