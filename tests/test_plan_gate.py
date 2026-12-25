"""The pre-AI plan gate (#297), plan_exit's attempts in the record (#386) and the Trader's check
order (#387). Offline: synthetic bars, scripted fake clients, the network blocked, no billed call.

The replay at the end rebuilds the 19 empty-ledger "fatal Bear" PASSes in the journal through
2026-12-24 from their SHAPE only, under neutral labels: the time of day, the refusal plan_exit
gave the analyst for ORB and for the VWAP level (from the technical report), and whether the
tools had a plan at another price level (from a local replay of evals.baseline's menu over the
cached bars). The bars here are synthetic, built to give the same refusals; no real market data
is committed.
"""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import agents.tool_registry as registry
import pipeline.decide as decide
import pipeline.plan_gate as gate_mod
import pipeline.run_day as rd
from agents.schemas import PLAN_ATTEMPT_REASON_MAX, DecisionPacket, PlanAttempt
from agents.tool_registry import ToolSession
from agents.trader import build_trader_payload, run_trader
from journal.log import Journal
from pipeline.ledger import PlanLedger
from pipeline.plan_gate import NO_PLANS, PLANS, UNCHECKED, check_plans, setup_menu
from tests.debate_helpers import make_packet
from tests.fakes import FakeAllData, FakeClient
from tests.order_helpers import QuietGateData, StepClock
from tests.test_orchestrator import clean_env, loopback_only  # noqa: F401  (autouse)
from tests.test_phase4b_proofs import (  # noqa: F401 - autouse fixtures
    LIMITS,
    SYMBOL,
    Router,
    fixed_limits,
    go,
    isolated_agent_env,
    scripts,
)
from tests.test_trader import debate as trader_debate
from tools.scan import ScanCriteria

NY = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")
DAY = datetime(2026, 11, 3).date()  # a full NYSE session (NOON's day)
OPEN = datetime.combine(DAY, time(9, 30), tzinfo=NY)


# ---- synthetic bars ------------------------------------------------------------------------

def bars(points: list[tuple[int, float]], half: float) -> dict:
    """An Alpaca bars reply: one 1-minute bar per minute from 09:30 to the last point's minute,
    closes linear between the points, each bar's open the previous close and its high / low
    `half` beyond them."""
    closes: list[float] = []
    for (m0, c0), (m1, c1) in zip(points, points[1:], strict=False):
        closes += [c0 + (c1 - c0) * (m - m0) / (m1 - m0) for m in range(m0, m1)]
    closes.append(points[-1][1])
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        ts = (OPEN + timedelta(minutes=i)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        out.append({"t": ts, "o": round(prev, 2), "h": round(max(prev, c) + half, 2),
                    "l": round(min(prev, c) - half, 2), "c": round(c, 2), "v": 1000})
        prev = c
    return {"bars": out}


def zigzag(low: float, high: float, n: int = 15) -> list[tuple[int, float]]:
    return [(i, low if i % 2 == 0 else high) for i in range(n)]


def decline(minute: int) -> dict:
    """A session that falls all day: price under every structure, the session low a few
    cents under the close. No setup can be planned."""
    return bars([(0, 50.0), (minute - 1, 47.0)], 0.03)


# One builder per refusal pattern; `m` is the decision's minute after 09:30 (bars end at m-1).
SHAPES = {
    # ORB and VWAP: "entry must be above structure"; no other level either
    "below": lambda m: decline(m),
    # the same, after a late fall and a bounce: the session low gives a level plan
    "below+low": lambda m: bars([(0, 50.0), (m - 86, 50.2), (m - 26, 46.0), (m - 1, 47.0)],
                                0.03),
    # 09:45: the range is incomplete; VWAP's risk under the 1-minute ATR; a session-low plan
    "incomplete+atr": lambda m: bars([(0, 30.0), (1, 28.6), *zigzag(30.0, 30.6)[2:14],
                                      (m - 1, 30.35)], 0.02),
    # 09:45: incomplete; VWAP's risk under the provisional 5-minute ATR; a session-low plan
    "incomplete+atr5": lambda m: bars([(0, 300.0), (4, 290.0), (9, 302.0), (m - 1, 300.5)],
                                      0.2),
    # ORB's risk under the provisional 5-minute ATR; VWAP's under min_risk_per_share
    "atr5+min": lambda m: bars([(0, 10.2), (5, 11.0), (10, 10.2), (14, 10.6), (16, 11.3),
                                (18, 10.6), (20, 10.6), (m - 2, 10.6), (m - 1, 10.63)], 0.005),
    # the same, with a dip after the range: the session low gives a level plan
    "atr5+min+low": lambda m: bars([(0, 10.0), (3, 9.95), (8, 10.9), (14, 10.1), (17, 9.2),
                                    (21, 10.1), (m - 2, 10.1), (m - 1, 10.16)], 0.005),
    # ORB's risk under the provisional 5-minute ATR; price under VWAP
    "atr5+below": lambda m: bars([(0, 9.95), (5, 10.75), (10, 9.95), (14, 10.6),
                                  (m - 2, 10.35), (m - 1, 10.25)], 0.005),
    # ORB's risk under min_risk_pct of the entry; price under VWAP
    "pct+below": lambda m: bars([(0, 141.0), (2, 140.0), (8, 142.0), (14, 141.2),
                                 (m - 2, 140.2), (m - 1, 140.22)], 0.01),
    # ORB's risk under min_risk_per_share; price under VWAP
    "min+below": lambda m: bars([(0, 141.0), (2, 140.0), (8, 142.0), (14, 141.2),
                                 (m - 2, 140.2), (m - 1, 140.05)], 0.01),
}


class Bars:
    """Market data with the given bars reply (and nothing else)."""

    def __init__(self, raw: dict | Exception) -> None:
        self.raw = raw
        self.calls = 0

    def bars(self, symbol, start, end):
        self.calls += 1
        if isinstance(self.raw, Exception):
            raise self.raw
        return self.raw


class ShapeData(FakeAllData):
    """The decision path's fake data (SEC filings, news, quotes) with synthetic bars."""

    def __init__(self, raw: dict, **kw) -> None:
        super().__init__(**kw)
        self.raw = raw

    def bars(self, symbol, start, end):
        return self.raw


def at(minute: int) -> datetime:
    return OPEN + timedelta(minutes=minute, seconds=20)


def by_structure(g) -> dict:
    return {a["structure_level"]: a for a in g.attempts}


# ---- the menu -------------------------------------------------------------------------------

def test_the_menu_is_orb_and_every_distinct_level_other_than_the_entry():
    levels = {"session_low": "9.00", "session_high": "11.00", "last_close": "10.00",
              "or_low": "9.00", "or_high": "10.50", "vwap": "10.00"}
    assert setup_menu(levels) == [
        {"setup": "orb", "entry": "10.00"},
        {"setup": "level", "entry": "10.00", "level": "9.00"},  # session_low (= or_low)
        {"setup": "level", "entry": "10.00", "level": "11.00"},
        {"setup": "level", "entry": "10.00", "level": "10.50"},
    ]  # vwap equals the entry: plan_exit would refuse it, and it is not asked twice


def test_no_last_close_no_menu():
    assert setup_menu({"session_low": "9.00"}) == []


# ---- verdicts -------------------------------------------------------------------------------

def test_every_setup_refused_is_no_plans_with_each_refusal_recorded():
    g = check_plans(SYMBOL, at(30), Bars(decline(30)), LIMITS)
    assert g.status == NO_PLANS and g.no_plans and g.reason == gate_mod.EVERY_SETUP_REFUSED
    assert [(a["setup"], a["structure_level"]) for a in g.attempts] == [
        ("orb", "or_low"), ("level", "session_low"), ("level", "session_high"),
        ("level", "or_low"), ("level", "vwap")]
    assert not any(a["ok"] or a["error"] for a in g.attempts)
    assert all(a["plan_id"] is None and a["reason"] for a in g.attempts)
    assert g.to_record()["checked_at"] == at(30).isoformat()
    json.dumps(g.to_record())  # JSON types only


def test_one_plan_anywhere_lets_the_decision_go_on():
    g = check_plans(SYMBOL, at(336), Bars(SHAPES["below+low"](336)), LIMITS)
    assert g.status == PLANS and not g.no_plans
    s = by_structure(g)
    assert s["session_low"]["ok"] is True and s["session_low"]["plan_id"] is None
    assert s["vwap"]["ok"] is False


def test_no_bar_this_session_is_a_doubt():
    """An empty reply for a symbol the scan just saw trading may be a passing feed problem:
    the analysts run as before."""
    g = check_plans(SYMBOL, at(30), Bars({"bars": []}), LIMITS)
    assert (g.status, g.reason, g.attempts) == (UNCHECKED, gate_mod.NO_LAST_CLOSE, ())


def test_bars_that_cannot_be_fetched_are_a_doubt_never_a_pass():
    g = check_plans(SYMBOL, at(30), Bars(RuntimeError("feed down")), LIMITS)
    assert g.status == UNCHECKED and not g.no_plans


def test_a_bad_request_is_a_doubt(monkeypatch):
    monkeypatch.setattr(gate_mod, "setup_menu", lambda levels: [
        {"setup": "level", "entry": levels["last_close"], "level": "1.23"}])
    g = check_plans(SYMBOL, at(30), Bars(decline(30)), LIMITS)
    assert g.status == UNCHECKED and g.reason == gate_mod.BAD_REQUEST
    assert g.attempts[0]["error"] is True


def test_any_failure_inside_the_gate_is_a_doubt(monkeypatch):
    def boom(self, name, inp):
        raise RuntimeError("boom")
    monkeypatch.setattr(ToolSession, "execute", boom)
    assert check_plans(SYMBOL, at(30), Bars(decline(30)), LIMITS).status == UNCHECKED


def test_the_gate_never_records_into_a_ledger(monkeypatch):
    def refuse(self, plan):
        raise AssertionError("the gate recorded a plan")
    monkeypatch.setattr(PlanLedger, "record", refuse)
    g = check_plans(SYMBOL, at(336), Bars(SHAPES["below+low"](336)), LIMITS)
    assert g.status == PLANS


# ---- #386: plan_exit's attempts --------------------------------------------------------------

def session(raw: dict, minute: int, ledger: PlanLedger | None = None) -> ToolSession:
    return ToolSession(symbol=SYMBOL, now=at(minute), data=Bars(raw), limits=LIMITS,
                       criteria=ScanCriteria(), ledger=ledger)


def test_every_plan_exit_call_is_recorded_in_order_refused_ones_included():
    ledger = PlanLedger(SYMBOL)
    s = session(SHAPES["below+low"](336), 336, ledger)
    s.execute("plan_exit", {"setup": "orb", "entry": "1"})  # before get_bars: a bad request
    summary, _ = s.execute("get_bars", {"symbol": SYMBOL})
    lv = summary["price_levels"]
    refused, _ = s.execute("plan_exit", {"setup": "orb", "entry": lv["last_close"]})
    made, _ = s.execute("plan_exit", {"setup": "level", "entry": lv["last_close"],
                                      "level": lv["session_low"], "reward_multiple": "1"})
    s.execute("scan", {"symbols": "x"})  # not plan_exit: not an attempt
    assert [a.model_dump() for a in s.plan_attempts] == [
        {"setup": "orb", "structure_level": "or_low", "reward_multiple": None, "ok": False,
         "error": True, "reason": "call get_bars first", "plan_id": None},
        {"setup": "orb", "structure_level": "or_low", "reward_multiple": None, "ok": False,
         "error": False, "reason": refused["reason"], "plan_id": None},
        {"setup": "level", "structure_level": "session_low", "reward_multiple": "1",
         "ok": True, "error": False, "reason": None, "plan_id": made["plan_id"]},
    ]
    assert refused["reason"] == "entry must be above structure (long only)"
    # a refused attempt never becomes a plan
    assert [p.plan_id for p in s.exit_plans] == [made["plan_id"]]
    ledger.seal(accept=True)
    assert ledger.plan_ids() == [made["plan_id"]]


def test_no_plan_exit_call_no_attempts():
    s = session(decline(30), 30)
    s.execute("get_bars", {"symbol": SYMBOL})
    assert s.plan_attempts == []


def test_model_supplied_values_are_never_stored(monkeypatch):
    s = session(decline(30), 30)
    lv = s.execute("get_bars", {"symbol": SYMBOL})[0]["price_levels"]
    s.execute("plan_exit", {"setup": "short", "entry": lv["last_close"]})
    s.execute("plan_exit", {"setup": "level", "entry": lv["last_close"], "level": "12.34",
                            "reward_multiple": "9"})
    s.execute("plan_exit", {"setup": "orb", "entry": lv["last_close"], "atr": "0.01"})
    a, b, c = s.plan_attempts
    assert (a.setup, a.error) == (None, True)
    assert (b.structure_level, b.reward_multiple, b.error) == (None, None, True)
    assert c.error is True and "come from get_bars" in c.reason
    assert all("12.34" not in (x.reason or "") for x in s.plan_attempts)


def test_a_long_refusal_is_cut_to_the_fixed_length(monkeypatch):
    monkeypatch.setattr(registry, "exit_plan", lambda *a, **k: {"ok": False, "reason": "x" * 999})
    s = session(decline(30), 30)
    lv = s.execute("get_bars", {"symbol": SYMBOL})[0]["price_levels"]
    s.execute("plan_exit", {"setup": "orb", "entry": lv["last_close"]})
    assert len(s.plan_attempts[0].reason) == PLAN_ATTEMPT_REASON_MAX


def test_recording_an_attempt_never_changes_the_tool_result(monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(registry, "PlanAttempt", broken)
    s = session(decline(30), 30)
    lv = s.execute("get_bars", {"symbol": SYMBOL})[0]["price_levels"]
    result, is_error = s.execute("plan_exit", {"setup": "orb", "entry": lv["last_close"]})
    assert result["ok"] is False and not is_error and s.plan_attempts == []


def test_an_older_packet_without_attempts_still_loads():
    data = make_packet().model_dump(mode="json")
    data.pop("plan_attempts")
    assert DecisionPacket.model_validate(data).plan_attempts == []


def test_attempts_never_reach_the_trader_or_the_debate():
    from agents.debate_common import build_payload
    packet = make_packet().model_copy(update={"plan_attempts": [PlanAttempt(
        setup="orb", structure_level="or_low", reward_multiple=None, ok=False, error=False,
        reason="UNIQUE-REFUSAL-TEXT")]})
    deb = trader_debate()
    assert "UNIQUE-REFUSAL-TEXT" not in build_trader_payload(packet, deb)
    assert "UNIQUE-REFUSAL-TEXT" not in build_payload(packet, None, 1)


def test_the_record_keeps_the_analysts_attempts_and_the_gate(tmp_path):
    result, router, journal = go(tmp_path, scripts())
    rec = json.loads(next((tmp_path / "records").rglob("*.json")).read_text(encoding="utf-8"))
    assert [a["plan_id"] for a in rec["plan_attempts"]] == ["plan-1"]
    assert rec["plan_gate"]["status"] == PLANS and result.plan_gate.status == PLANS
    assert not result.pre_ai and router.calls  # the analysts ran


# ---- #297: no plan, no model ----------------------------------------------------------------

def run_no_plans(tmp_path, raw, minute, **kw):
    router = Router({})  # any model call raises "unexpected API call"
    journal = Journal(tmp_path / "j.jsonl")
    counted = []
    # QuietGateData: the event gate's pre-check (#230) reads CLEAR, so the plan gate decides
    result = decide.run_decision(
        SYMBOL, data=QuietGateData(ShapeData(raw)), clients=router, journal=journal,
        clock=StepClock(at(minute)), ask=lambda _: "yes", rounds=1, timeout_s=10,
        before_analysts=lambda: counted.append(1), **kw)
    return result, router, journal, counted


def test_no_plan_is_a_forced_pass_with_no_model_call_and_not_counted(tmp_path):
    result, router, journal, counted = run_no_plans(tmp_path, decline(30), 30)
    assert router.calls == [] and counted == []  # no billed call, not a decision
    assert result.pre_ai and result.packet is None and result.debate is None
    assert result.trader.forced_pass == "no_plans" and result.trader.run.calls == []
    assert result.trader.decision.action == "PASS" and result.proposal is None
    assert result.plan_gate.status == NO_PLANS and result.record_error is None
    (entry,) = journal.entries()
    assert entry == {"status": "pass", "run_id": result.ledger_run_id, "symbol": SYMBOL,
                     "forced_pass": "no_plans", "pre_ai": True,
                     "checked_at": at(30).isoformat()}
    rec = json.loads(next((tmp_path / "records").rglob("*.json")).read_text(encoding="utf-8"))
    assert rec["trader"]["forced_pass"] == "no_plans" and rec["outcome"]["status"] == "pass"
    assert rec["analysts"] == {} and rec["debate"] is None and rec["exit_plans"] == []
    assert rec["plan_attempts"] == [] and rec["error"] is None
    assert rec["plan_gate"]["status"] == NO_PLANS and len(rec["plan_gate"]["attempts"]) == 5


def test_a_pass_the_journal_cannot_take_is_reported_not_raised(tmp_path, monkeypatch):
    from journal.log import JournalError

    def fail(self, entry):
        raise JournalError("journal write failed (OSError)")
    monkeypatch.setattr(Journal, "append", fail)
    result, router, journal, counted = run_no_plans(tmp_path, decline(30), 30)
    assert result.pre_ai and "could not be journaled" in result.record_error


def test_a_doubt_goes_on_to_the_analysts(tmp_path, monkeypatch):
    monkeypatch.setattr(decide, "check_plans", lambda *a: gate_mod.PlanGate(
        UNCHECKED, gate_mod.GET_BARS_FAILED, None))
    result, router, journal = go(tmp_path, scripts())
    assert not result.pre_ai and "technical" in router.calls
    assert result.trader.decision.action == "BUY"


def test_a_skip_still_comes_first(tmp_path, monkeypatch):
    monkeypatch.setattr(decide, "reporting_check", lambda *a: {
        "covered": False, "reason": "no 8-K item 2.02 in the last 100 days"})
    seen = []
    monkeypatch.setattr(decide, "check_plans", lambda *a: seen.append(1))
    with pytest.raises(decide.SymbolSkipped):
        run_no_plans(tmp_path, decline(30), 30)
    assert seen == []


# ---- #387: the Trader checks the ledger before the Bear --------------------------------------

def test_no_plans_is_checked_before_a_fatal_bear():
    from tests.test_trader import bear
    client = FakeClient([])
    r = run_trader(make_packet(plans=[]), trader_debate(final_bear=bear(fatal=True)),
                   client=client)
    assert r.forced_pass == "no_plans" and client.calls == []
    r = run_trader(make_packet(), trader_debate(final_bear=bear(fatal=True)), client=client)
    assert r.forced_pass == "fatal_bear"  # with a plan, the Bear still decides


# ---- run_day: not a decision, not checked again today ----------------------------------------

def test_run_day_does_not_count_or_recheck_a_pre_ai_pass(tmp_path, monkeypatch):
    from tests.test_run_day import SYMS, Decisions, entries, make_day

    class Gated(Decisions):
        def __call__(self, symbol, *, before_analysts, ask, broker=None, journal=None,
                     **kw):
            if symbol in ("SA", "SB"):
                self.calls.append((symbol, "gated"))
                journal.append({"status": "pass", "symbol": symbol, "run_id": f"g-{symbol}",
                                "forced_pass": "no_plans", "pre_ai": True,
                                "checked_at": self.clock().isoformat()})
                return SimpleNamespace(pre_ai=True, record_error=None, outcome=None,
                                       ledger_run_id=f"g-{symbol}", trader=None,
                                       plan_gate=gate_mod.PlanGate(
                                           NO_PLANS, gate_mod.EVERY_SETUP_REFUSED, None))
            return super().__call__(symbol, before_analysts=before_analysts, ask=ask,
                                    broker=broker, **kw)

    day, clock, _, out = make_day(tmp_path, monkeypatch, universe=SYMS)
    dec = Gated(clock)  # on the day's own clock
    monkeypatch.setattr(rd, "run_decision", dec)
    rd.run_day(day, limits=LIMITS)
    gated = [s for s, t in dec.calls if t == "gated"]
    assert gated == ["SA", "SB"]  # each checked once, never again that day
    assert [s for s, t in dec.calls if t != "gated"] == SYMS[2:12]  # 10 decisions besides
    assert entries(day, "run_day_end")[-1]["decisions"] == 10
    assert any("SA: PASS before the AI (no_plans" in line for line in out)


def test_a_restart_does_not_recheck_a_pre_ai_pass(tmp_path):
    j = Journal(tmp_path / "j.jsonl")
    j.append({"status": "pass", "symbol": "SA", "run_id": "a", "forced_pass": "no_plans",
              "pre_ai": True, "checked_at": "2026-11-23T09:46:00-05:00"})
    j.append({"status": "pass", "symbol": "SB", "run_id": "b", "forced_pass": "no_plans",
              "checked_at": "2026-11-23T09:51:00-05:00"})  # after the analysts: the budget's
    j.append({"status": "pass", "symbol": "SC", "run_id": "c", "forced_pass": "no_plans",
              "pre_ai": True, "checked_at": "2026-11-20T09:46:00-05:00"})  # another day
    assert rd.skipped_today(j, datetime(2026, 11, 23).date()) == {"SA"}


# ---- the replay: the 19 empty-ledger fatal-Bear PASSes, by shape ------------------------------

ABOVE = "entry must be above structure (long only)"
INCOMPLETE = "opening range incomplete"
ATR1 = "x ATR "  # the 1-minute ATR
ATR5 = "x provisional 5-minute ATR"
MIN = "below min_risk_per_share"
PCT = "% of entry"
# (record, decision time ET, shape, the analyst's ORB refusal, its VWAP refusal, whether the
# tools had a plan at another level: from the cached bars; None = no cached bars)
RECORDS = [
    ("r01", "15:06", "below+low", ABOVE, ABOVE, True),
    ("r02", "09:55", "below", ABOVE, ABOVE, False),
    ("r03", "09:45", "incomplete+atr", INCOMPLETE, ATR1, True),
    ("r04", "09:45", "incomplete+atr5", INCOMPLETE, ATR5, True),
    ("r05", "10:05", "below", ABOVE, ABOVE, False),
    ("r06", "09:51", "below", ABOVE, ABOVE, False),
    ("r07", "10:00", "below", ABOVE, ABOVE, False),
    ("r08", "10:05", "atr5+min+low", ATR5, MIN, True),
    ("r09", "09:55", "below", ABOVE, ABOVE, False),
    ("r10", "10:00", "below", ABOVE, ABOVE, False),
    ("r11", "09:55", "below", ABOVE, ABOVE, False),
    ("r12", "09:55", "atr5+min", ATR5, MIN, False),
    ("r13", "09:50", "atr5+below", ATR5, ABOVE, False),
    ("r14", "09:50", "atr5+below", ATR5, ABOVE, False),
    ("r15", "09:55", "pct+below", PCT, ABOVE, False),
    ("r16", "09:55", "below", ABOVE, ABOVE, False),
    ("r17", "09:51", "below", ABOVE, ABOVE, False),
    ("r18", "10:00", "below", ABOVE, ABOVE, False),
    # no cached bars for this one: modelled with no plan at another level
    ("r19", "09:50", "min+below", MIN, ABOVE, None),
]


def minute_of(hhmm: str) -> int:
    h, m = map(int, hhmm.split(":"))
    return (h - 9) * 60 + m - 30


@pytest.mark.parametrize("name,hhmm,shape,orb,vwap,other", RECORDS, ids=[r[0] for r in RECORDS])
def test_replay_gives_the_recorded_refusals_and_the_verdict(name, hhmm, shape, orb, vwap,
                                                            other):
    m = minute_of(hhmm)
    g = check_plans(SYMBOL, at(m), Bars(SHAPES[shape](m)), LIMITS)
    s = by_structure(g)
    orb_attempt = next(a for a in g.attempts if a["setup"] == "orb")
    assert orb in orb_attempt["reason"]
    vwap_attempt = s.get("vwap")
    assert vwap_attempt is not None and vwap_attempt["ok"] is False and vwap in \
        vwap_attempt["reason"]
    assert g.status == (PLANS if other else NO_PLANS)


@pytest.mark.parametrize("name,hhmm,shape", [r[:3] for r in RECORDS if not r[5]],
                         ids=[r[0] for r in RECORDS if not r[5]])
def test_replay_without_a_plan_makes_no_billed_call(tmp_path, name, hhmm, shape):
    m = minute_of(hhmm)
    result, router, journal, counted = run_no_plans(tmp_path, SHAPES[shape](m), m)
    assert router.calls == [] and counted == [] and result.pre_ai
    assert [e["forced_pass"] for e in journal.entries()] == ["no_plans"]


def test_replay_counts():
    """15 of the 19 are settled before any model call (14 confirmed on cached bars, 1 with
    no cached bars); 4 had a session-low plan the analyst did not ask for, so they still go
    to the analysts."""
    settled = [r for r in RECORDS if not r[5]]
    assert (len(RECORDS), len(settled), sum(r[5] is None for r in RECORDS)) == (19, 15, 1)


# ---- review follow-ups ------------------------------------------------------------------------

def test_a_plan_at_the_gate_but_none_from_the_analyst_is_the_traders_no_plans(tmp_path):
    """The gate's plans never stand in for the analyst's: with no plan_exit call from the
    analyst, the ledger is empty and the Trader's no_plans applies (before the Bear, #387)."""
    from tests.fakes import response, text, tool_use
    from tests.test_phase4b_proofs import report_json
    scr = scripts()
    scr["technical"] = [
        response([tool_use("b", "get_bars", {"symbol": SYMBOL})], "tool_use"),
        response([text(report_json(agent="technical", symbol=SYMBOL, evidence=[
            {"point": "no setup", "source": "get_bars"}]))], "end_turn")]
    result, router, journal = go(tmp_path, scr)
    assert result.plan_gate.status == PLANS and not result.pre_ai
    assert result.packet.exit_plans == [] and result.packet.plan_attempts == []
    assert result.trader.forced_pass == "no_plans" and "trader" not in router.calls
    assert result.proposal is None


def test_the_day_summary_counts_pre_ai_passes_apart():
    from datetime import date

    from pipeline.notify import summary_message
    at_ = "2026-11-23T10:00:00-05:00"
    entries = [{"status": "pass", "run_id": "a", "symbol": "SA", "checked_at": at_},
               {"status": "pass", "run_id": "b", "symbol": "SB", "checked_at": at_,
                "forced_pass": "no_plans", "pre_ai": True},
               {"status": "pass", "run_id": "c", "symbol": "SC", "checked_at": at_,
                "forced_pass": "no_plans", "pre_ai": True}]
    msg = summary_message(entries, {}, date(2026, 11, 23), {"decisions": 1}, "done",
                          dd="not computed")
    assert "Decisions 1: BUY 0, PASS 1," in msg.body
    assert "No plan before the AI (not decisions) 2." in msg.body
    plain = summary_message(entries[:1], {}, date(2026, 11, 23), {"decisions": 1}, "done",
                            dd="not computed")
    assert "before the AI" not in plain.body


def test_a_pre_ai_pass_leaves_the_api_streak_alone(tmp_path, monkeypatch):
    from tests.test_run_day import make_day
    day, clock, _, out = make_day(tmp_path, monkeypatch, universe=["SA"])
    day.api_streak.count = 2  # two failed decisions in a row so far
    pre = SimpleNamespace(pre_ai=True, record_error=None, outcome=None, ledger_run_id="g",
                          trader=None, plan_gate=gate_mod.PlanGate(
                              NO_PLANS, gate_mod.EVERY_SETUP_REFUSED, None))
    monkeypatch.setattr(rd, "run_decision", lambda *a, **k: pre)
    day.budget = SimpleNamespace(start_decision=lambda s: None)
    assert rd.decide_one(day, "SA", LIMITS) is None
    assert day.api_streak.count == 2 and "SA" in day.skipped
