"""No-plan PASSes (#387): the ledger classification, the pre-AI PASS (#297, #396's record
shape), B0's menu at the decision time, and the funnel's skip split (#230). Synthetic bars,
journal entries and records (tests/fixtures/evals_records); the network is blocked and
nothing is fetched."""
from __future__ import annotations

import copy
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

import evals.classify as cl
import evals.funnel as fn
import evals.passes as ps
import evals.weekly as wk
from evals.barcache import MINUTE, NY, BarCache
from evals.costs import CONFIG_DIR, EXAMPLE_NAME, load_fees
from evals.trades import Ledger
from tools.config import load_limits

D = Decimal
EXAMPLE = CONFIG_DIR / EXAMPLE_NAME
FIXTURES = Path(__file__).parent / "fixtures" / "evals_records"
TUE = date(2026, 12, 29)


def ny(hhmm: str, second: int = 0) -> datetime:
    return datetime.combine(TUE, datetime.strptime(hhmm, "%H:%M").time(),
                            tzinfo=NY).replace(second=second)


def raw(when: datetime, o, h, low, c) -> dict:
    return {"t": when.astimezone(UTC).isoformat().replace("+00:00", "Z"), "o": str(o),
            "h": str(h), "l": str(low), "c": str(c), "v": 1000}


def fading_day() -> list[dict]:
    """09:30-09:44 an opening range of 99.80-100.20; a fall to 98.90 by 09:59; a climb of
    0.01 a minute. At 10:29 the entry (99.19) is below the opening range and VWAP, so the
    ORB and VWAP setups are refused and only a session_low level plan is valid (the shape
    #387 found in the journal). Then a fill at 10:30 and the target (99.52) at 10:35."""
    out, t0, p = [], ny("09:30"), D("99.80")
    for i in range(15):
        out.append(raw(t0 + timedelta(minutes=i), "100.00", "100.20", "99.80",
                       "100.10" if i % 2 else "99.90"))
    for i in range(15, 30):
        p -= D("0.06")
        out.append(raw(t0 + timedelta(minutes=i), p + D("0.06"), p + D("0.08"),
                       p - D("0.02"), p))
    for i in range(30, 59):
        p += D("0.01")
        out.append(raw(t0 + timedelta(minutes=i), p - D("0.01"), p + D("0.04"),
                       p - D("0.04"), p))
    out += [raw(ny("10:30"), "99.19", "99.25", "99.15", "99.20"),
            raw(ny("10:35"), "99.30", "99.60", "99.28", "99.50"),
            raw(ny("15:55"), "99.50", "99.50", "99.50", "99.50")]
    return out


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def plan(pid="plan-1", extended=False, setup="orb", structure="or_low") -> dict:
    return {"plan_id": pid, "symbol": "DDD", "setup": setup, "entry": "100.00",
            "stop": "99.00", "target": "101.00", "risk_per_share": "1.00",
            "reward_to_risk": "1", "structure_level": structure,
            "as_of": ny("10:29", 3).isoformat(),
            "labels": {"extended": extended, "stop_within_max_width": True,
                       "suggested_multiple": "1", "atr_5m_provisional": False}}


def pass_entry(rec: dict, **kw) -> dict:
    return {"status": "pass", "run_id": rec["run_id"], "symbol": rec["symbol"],
            "forced_pass": rec["trader"]["forced_pass"],
            "checked_at": ny("10:29", 30).isoformat(), **kw}


@pytest.fixture
def cache(tmp_path) -> BarCache:
    return BarCache(tmp_path / "cache")


@pytest.fixture
def journal(cache):
    """Today's shape (AAA), #396's after the gate (BBB) and before the AI (CCC), a fatal
    Bear PASS with a plan B0's rule takes (DDD), and an every-plan-extended PASS (EEE).
    CCC's gate refused session_low live while the cached bars give one: the live feed and
    the cache can differ, which is what the check measures for a pre-AI PASS."""
    before, after, pre = (fixture("pass_no_plan_before_386"),
                          fixture("pass_no_plan_after_386"), fixture("pass_pre_ai"))
    fatal = {**copy.deepcopy(before), "run_id": "0000000000000a04", "symbol": "DDD",
             "exit_plans": [plan()]}
    extended = {**copy.deepcopy(before), "run_id": "0000000000000a05", "symbol": "EEE",
                "exit_plans": [plan(extended=True), plan("plan-2", extended=None)]}
    extended["trader"] = {**extended["trader"], "forced_pass": None}
    records = {r["run_id"]: r for r in (before, after, pre, fatal, extended)}
    entries = [pass_entry(before), pass_entry(after),
               pass_entry(pre, pre_ai=True, checked_at=ny("10:29", 3).isoformat()),
               pass_entry(fatal), pass_entry(extended)]
    for s in ("AAA", "BBB", "CCC", "DDD", "EEE"):
        cache.save(MINUTE, s, TUE, fading_day())
    return entries, records


def limits():
    return load_limits()


def fees():
    return load_fees(EXAMPLE)[0]


# ---- the classification --------------------------------------------------------------

def test_a_pass_is_grouped_by_its_ledger_first(journal):
    entries, records = journal
    rows = {r["symbol"]: r for r in ps.decisions(entries, records)}
    assert {s: r["group"] for s, r in rows.items()} == {
        "AAA": cl.NO_PLAN,  # fatal_bear, empty ledger: the tools settled it
        "BBB": cl.NO_PLAN,  # #396's shape after the gate
        "CCC": cl.PRE_AI,  # #396's pre-AI PASS
        "DDD": cl.FATAL_BEAR,  # a plan B0's rule takes: the Bear's call
        "EEE": cl.EXTENDED}
    assert [s for s, r in rows.items() if not r["decision"]] == ["CCC"]


def test_the_classifier_s_rules():
    rec = fixture("pass_no_plan_before_386")
    assert cl.pass_group(rec, "fatal_bear", pre_ai=False) == cl.NO_PLAN
    assert cl.pass_group(rec, None, pre_ai=False) == cl.NO_PLAN
    assert cl.pass_group({**rec, "exit_plans": [plan()]}, None, pre_ai=False) == cl.CHOSEN
    assert cl.pass_group({**rec, "exit_plans": [plan()]}, "analyst_failed",
                         pre_ai=False) == cl.FORCED
    # a technical run that did not finish: its empty ledger is not the tools' verdict
    failed = copy.deepcopy(rec)
    failed["analysts"]["technical"]["run"]["ok"] = False
    assert cl.pass_group(failed, "analyst_failed", pre_ai=False) == cl.FORCED
    # no record: the journal's code alone
    assert cl.pass_group(None, "fatal_bear", pre_ai=False) == cl.FATAL_BEAR
    assert cl.pass_group(None, None, pre_ai=False) == cl.CHOSEN
    # a pre-AI PASS from its record alone, or from its entry alone
    pre = fixture("pass_pre_ai")
    assert cl.is_pre_ai([], pre) and cl.is_pre_ai([{"status": "pass", "pre_ai": True}], None)
    assert not cl.is_pre_ai([{"status": "pass"}], rec)
    assert not cl.gate_no_plans({**pre, "analysts": {"technical": {}}})
    # no finished technical run in the record: the empty ledger is not the tools' verdict
    for analysts in ({}, {"technical": {}}, {"technical": {"run": None}},
                     {"technical": {"run": {"ok": None}}}):
        assert cl.pass_group({**rec, "analysts": analysts}, "fatal_bear",
                             pre_ai=False) == cl.FATAL_BEAR
    # a ledger the rule cannot read is not "no plan": its extension is unknown
    unread = {**plan(), "labels": None}
    assert cl.pass_group({**rec, "exit_plans": [unread]}, "fatal_bear",
                         pre_ai=False) == cl.EXTENDED


def test_whether_plan_exit_was_asked_for_a_setup():
    before, after, pre = (fixture("pass_no_plan_before_386"),
                          fixture("pass_no_plan_after_386"), fixture("pass_pre_ai"))
    assert cl.asked(before, "level", "session_low", pre_ai=False) == "unknown"
    assert cl.asked({**before, "exit_plans": [plan(setup="level", structure="session_low")]},
                    "level", "session_low", pre_ai=False) == "yes"
    assert cl.asked(after, "level", "session_low", pre_ai=False) == "no"
    assert cl.asked(after, "level", "vwap", pre_ai=False) == "yes"
    assert cl.asked(after, "orb", "or_low", pre_ai=False) == "yes"
    assert cl.asked(pre, "level", "session_low", pre_ai=True) == "yes"  # the gate's attempts
    assert cl.asked(pre, "level", "session_high", pre_ai=True) == "no"
    # an attempt refused as a bad request was never planned: not asked
    bad = copy.deepcopy(after)
    bad["plan_attempts"][1] |= {"error": True, "reason": "call get_bars first"}
    assert cl.asked(bad, "level", "vwap", pre_ai=False) == "no"


# ---- B0's menu at the decision time ---------------------------------------------------

def test_b0_s_menu_finds_a_level_plan_the_ledger_lacked(journal, cache):
    entries, records = journal
    rep = ps.report(entries, records, cache, limits(), fees(), resamples=50)
    assert (rep["decisions"], rep["pre_ai"]) == (4, 1)
    mc = rep["menu_check"]
    rows = {i["symbol"]: i for i in mc["rows"]}
    assert set(rows) == {"AAA", "BBB", "CCC", "EEE"}  # DDD's ledger had a plan to replay
    for s in ("AAA", "BBB", "CCC"):
        f = rows[s]["found"]
        assert (f["setup"], f["structure"], f["kind"]) == ("level", "session_low",
                                                           "session_low")
        assert (f["entry"], f["stop"], f["target"]) == (D("99.19"), D("98.86"), D("99.52"))
        assert rows[s]["at"] == ny("10:29", 3)
        assert (rows[s]["replay"]["outcome"], rows[s]["replay"]["exit_reason"]) == \
            ("filled", "target")
    assert {s: rows[s]["asked"] for s in ("AAA", "BBB", "CCC")} == {
        "AAA": "unknown", "BBB": "no", "CCC": "yes"}
    n = mc["no_plan"]
    assert (n["passes"], n["with_b0_plan"], n["filled"], n["not_known"]) == (3, 3, 3, 0)
    assert n["by_group"] == {cl.NO_PLAN: 2, cl.PRE_AI: 1}
    assert n["by_setup"]["session_low"]["filled"] == 3
    assert n["by_setup"]["ORB"]["decisions"] == 0 and n["mean_r"] > 0
    assert n["asked"] == {"no": 1, "unknown": 1, "yes": 1} and n["too_small"] is True
    assert mc["extended"]["passes"] == 1
    # the check stays out of every group and comparison: the agents never saw these plans
    g = rep["groups"]
    assert g[cl.NO_PLAN]["decisions"] == 2 and g[cl.NO_PLAN]["filled"] == 0
    assert g[cl.NO_PLAN]["outcomes"] == {"no plan": 2}
    assert g[cl.PRE_AI]["decisions"] == 1 and g[cl.PRE_AI]["filled"] == 0
    assert rep["buy_vs_pass"]["pass_n"] == 1  # DDD's ledger plan only
    assert rep["same_ledger"]["candidates"] == 1
    text = ps.render(rep)
    assert "B0's menu at the agents' decision time" in text
    assert "by group: PASS: no plan, before the AI 1 plans (filled 1" in text
    assert "measures the live feed against the cached bars" in text
    assert "Too small to conclude anything: 3 filled plans, fewer than 40." in text
    assert "Also 1 PASSes the plan gate decided before the AI" in text
    assert "level/session_low 99.19 98.86 0.33 x1.00 asked unknown filled" in text


def test_the_pick_is_sent_at_the_decision_s_end_not_its_menu_time(journal, cache):
    entries, records = journal
    rec = records["0000000000000a01"]  # AAA: menu at 10:29:03
    rec["timings_ms"] = {"analysts": 30_000, "debate": 40_000, "trader": 5_000}
    rows = {r["symbol"]: r for r in ps.decisions(entries, records)}
    assert rows["AAA"]["menu_at"] == ny("10:29", 3)
    assert rows["AAA"]["menu_sent_at"] == ny("10:30", 17)  # 10:29:02 + 75 s
    item = ps.menu_pick(rows["AAA"], rec, cache, limits(), fees())
    # sent at 10:30:17, the next bar starts 10:35 and stays above the limit: no fill (a
    # send at the menu's time would have filled on the 10:30 bar)
    assert item["found"]["structure"] == "session_low"
    assert item["replay"]["outcome"] == "no fill"


def test_a_post_ai_record_without_a_packet_time_has_no_menu_time():
    rec = {**fixture("pass_no_plan_after_386"), "debate": None}
    assert ps.menu_time(rec, [], pre_ai=False) is None
    assert ps.menu_time(fixture("pass_pre_ai"), [], pre_ai=True) == ny("10:29", 3)
    assert ps.menu_time(None, [{"pre_ai": True, "checked_at": ny("10:29", 9).isoformat()}],
                        pre_ai=True) == ny("10:29", 9)


def test_the_report_with_the_check_is_json(journal, cache):
    from evals.source import to_json
    entries, records = journal
    data = json.loads(to_json(ps.report(entries, records, cache, limits(), fees(),
                                        resamples=50)))
    mc = data["menu_check"]
    assert mc["no_plan"]["with_b0_plan"] == 3 and mc["missing"] == []
    assert mc["no_plan"]["group_stats"][cl.PRE_AI]["filled"] == 1
    found = next(i for i in mc["rows"] if i["symbol"] == "AAA")
    assert found["found"]["entry"] == "99.19" and found["at"].startswith("2026-12-29T10:29")


def test_the_menu_uses_only_the_bars_completed_by_the_decision_time(journal, cache):
    entries, records = journal
    for r in records.values():  # an earlier decision: the session_low plan is not there yet
        if r["debate"]:
            r["debate"]["as_of"] = ny("10:00", 3).isoformat()
    rows = {r["symbol"]: r for r in ps.decisions(entries, records)}
    item = ps.menu_pick(rows["AAA"], records[rows["AAA"]["run_id"]], cache, limits(), fees())
    assert item["found"] is None and item["replay"] == {"outcome": "no plan",
                                                        "why": "no valid plan"}


def test_missing_bars_and_no_decision_time_are_not_known(journal, cache, tmp_path):
    entries, records = journal
    empty = BarCache(tmp_path / "empty")
    rep = ps.report(entries, records, empty, limits(), fees(), resamples=50)
    assert rep["menu_check"]["no_plan"]["not_known"] == 3
    assert (MINUTE, "AAA", TUE) in rep["menu_missing"]
    assert (MINUTE, "AAA", TUE) in rep["missing"]
    assert "1Min AAA 2026-12-29" in ps.render(rep)
    row = {"run_id": "x", "day": TUE, "symbol": "AAA", "group": cl.NO_PLAN,
           "menu_at": None, "menu_sent_at": None}
    assert ps.menu_pick(row, None, cache, limits(), fees())["replay"]["why"] == ps.NO_TIME


def test_the_setup_kinds():
    assert [ps.setup_kind(p) for p in (
        {"setup": "orb", "structure": "or_low"}, {"setup": "level", "structure": "vwap"},
        {"setup": "level", "structure": "session_low"},
        {"setup": "level", "structure": "or_high"})] == ["ORB", "VWAP", "session_low",
                                                          "other levels"]


# ---- the funnel and the weekly report ------------------------------------------------

def scan(when: datetime, *cands: str) -> dict:
    return {"status": "run_day_scan", "ok": True, "at": when.isoformat(),
            "candidates": list(cands), "rejected": 0}


def skip(symbol: str, **kw) -> dict:
    return {"status": "skipped", "run_id": f"s-{symbol}", "symbol": symbol,
            "checked_at": ny("10:00", 5).isoformat(), "reason": "synthetic", **kw}


def test_the_funnel_keeps_pre_ai_passes_out_and_splits_its_skips(journal):
    entries, records = journal
    entries = [scan(ny("10:00"), "AAA", "BBB", "CCC", "DDD", "EEE", "SEC", "EVS", "EVC",
                    "EVE"),
               skip("SEC"), skip("EVS", skip="event_gate", gate_status="EVENT",
                                 gate_scope="symbol"),
               skip("EVC", skip="event_gate", gate_status="UNKNOWN", gate_scope="calendar"),
               skip("EVE", skip="event_gate", gate_status="UNKNOWN", gate_scope="error"),
               *entries]
    rep = fn.report(entries, records, Ledger(), limits())
    steps = {s["step"]: s for s in rep["steps"]}
    assert steps["candidates (day, symbol)"]["lost"] == {
        "no plan before the AI (#297, not decisions)": 1,
        "skipped: SEC reporting check (#170)": 1,
        "skipped: event gate, the symbol (#230)": 1,
        "skipped: event gate, the day's calendar (#230)": 1,
        "skipped: event gate, error (#230)": 1}
    assert steps["decisions"]["n"] == 4
    assert steps["decisions"]["lost"] == {"no plan (tools)": 2, "forced: fatal_bear": 1,
                                          "every plan extended (tools)": 1}
    assert "no plan before the AI" in fn.render(rep)


def test_weekly_counts_pre_ai_passes_apart(journal):
    entries, records = journal
    decided = wk.decisions(entries, records)
    assert {r["symbol"] for r in decided} == {"AAA", "BBB", "DDD", "EEE"}
    assert wk.pre_ai_runs(entries, records) == {"0000000000000a03": TUE}
