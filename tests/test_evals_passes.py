"""PASS scoring (#334's addition, Phase 6 PR 7). Small synthetic bars, journal copies and
decision records; the network is blocked and nothing is fetched."""
from __future__ import annotations

import dataclasses
import json
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

import evals.baseline as b0
import evals.passes as ps
from evals.barcache import MINUTE, NY, BarCache
from evals.costs import CONFIG_DIR, EXAMPLE_NAME, load_fees
from tests.evals_helpers import write_copy
from tools.config import load_limits

D = Decimal
EXAMPLE = CONFIG_DIR / EXAMPLE_NAME
TUE = date(2026, 12, 29)


def ny(hhmm: str, second: int = 0, day: date = TUE) -> datetime:
    return datetime.combine(day, datetime.strptime(hhmm, "%H:%M").time(),
                            tzinfo=NY).replace(second=second)


def bar(hhmm: str, o, h, low, c) -> dict:
    return {"t": ny(hhmm).astimezone(UTC).isoformat().replace("+00:00", "Z"), "o": str(o),
            "h": str(h), "l": str(low), "c": str(c), "v": 1000}


def flat(hhmm: str, price) -> dict:
    return bar(hhmm, price, price, price, price)


@pytest.fixture
def cache(tmp_path) -> BarCache:
    return BarCache(tmp_path / "cache")


def target_day(cache, symbol="AAA"):
    """Fills at 10:01 (low 100.00, at or below the 100.10 limit), target 101.00 at 10:05."""
    cache.save(MINUTE, symbol, TUE, [bar("10:01", 100, 100.5, 100, 100.4),
                                     bar("10:05", 100.4, 101.5, 100.3, 101.2),
                                     flat("15:55", 101)])


def plan(pid="plan-1", extended=False, multiple="1", setup="orb", entry="100.00",
         stop="99.00", target="101.00", as_of: datetime | None = None) -> dict:
    risk = D(entry) - D(stop)
    return {"plan_id": pid, "symbol": "AAA", "setup": setup, "entry": entry, "stop": stop,
            "target": target, "risk_per_share": str(risk), "reward_to_risk": multiple,
            "structure_level": "or_low" if setup == "orb" else "vwap",
            "as_of": (as_of or ny("10:00")).isoformat(),
            "labels": {"extended": extended, "stop_within_max_width": True,
                       "suggested_multiple": multiple, "atr_5m_provisional": False}}


def record(rid, action="PASS", plans=(), pid=None, forced: str | None = None,
           fatal_debate: bool = False, start: datetime | None = None,
           timings=(10_000, 15_000, 5_000)) -> dict:
    """A decision record shaped like pipeline/records.py's: forced_pass is the Trader's
    reason code ("fatal_bear", "analyst_failed", "no_plans") or None."""
    return {"run_id": rid, "symbol": "AAA", "checked_at": (start or ny("10:00")).isoformat(),
            "exit_plans": list(plans), "analysts": {"technical": {"run": {"ok": True}}},
            "timings_ms": dict(zip(ps.TIMINGS, timings, strict=True)),
            "debate": {"fatal": fatal_debate},
            "trader": {"action": action, "plan_id": pid, "forced_pass": forced}}


def entry(status, rid, symbol="AAA", when: datetime | None = None, **kw) -> dict:
    return {"status": status, "run_id": rid, "symbol": symbol,
            "checked_at": (when or ny("10:00")).isoformat(), **kw}


def limits():
    return load_limits()


def fees():
    return load_fees(EXAMPLE)[0]


# ---- which plan, and when ------------------------------------------------------------

def test_a_pass_replays_b0_s_pick_and_a_buy_its_own_plan():
    plans = [plan("plan-1", extended=True, multiple="2"), plan("plan-2", multiple="1.5"),
             plan("plan-3", multiple="1")]
    records = {"p": record("p", plans=plans),
               "b": record("b", "BUY", plans=plans, pid="plan-3"),
               "x": record("x", plans=[plan(extended=True), plan("plan-2", extended=None)])}
    rows = {r["run_id"]: r for r in ps.decisions(
        [entry("pass", "p"), entry("no_order", "b", reason="risk", stage="risk"),
         entry("pass", "x")], records)}
    assert rows["p"]["plan"]["plan_id"] == "plan-2"  # B0: not extended, highest multiple
    assert rows["b"]["plan"]["plan_id"] == "plan-3"  # the Trader's choice
    assert rows["x"]["plan"] is None
    assert rows["x"]["no_plan"] == "PASS: every plan extended or its extension unknown"


def test_groups_and_fates_from_the_real_entry_shapes():
    buys = ("sent", "moved", "declined", "late", "refused", "changed", "unsent")
    records = {rid: record(rid, "BUY", plans=[plan()], pid="plan-1") for rid in buys}
    records |= {"fatal": record("fatal", plans=[plan()], forced="fatal_bear",
                                fatal_debate=True),
                "failed": record("failed", plans=[plan()], forced="analyst_failed",
                                 fatal_debate=True),  # a failed analyst comes first
                "noplans": record("noplans", forced="no_plans"),
                "chosen": record("chosen", plans=[plan()]),
                "lost": record("lost", "BUY", plans=[plan()], pid="plan-9")}
    cid = "ta-0001"
    entries = [entry("approved_not_sent", "sent", client_order_id=cid),
               {"status": "submitting", "client_order_id": cid, "at": ny("10:01").isoformat()},
               entry("no_order", "moved", reason="price moved: ask 100.3 is above entry",
                     stage="size"),
               entry("declined", "declined", reason="not approved"),
               # a timeout: declined "not approved", and run_day's note (at, no checked_at)
               entry("declined", "late", reason="not approved"),
               {"status": "run_day_approval_timeout", "symbol": "AAA", "run_id": "late",
                "at": ny("10:05").isoformat()},
               entry("refused_after_approval", "refused",
                     reason="re-check failed at risk: max_trades_per_day"),
               entry("changed_after_approval", "changed"),
               entry("approved_not_sent", "unsent", client_order_id="ta-3"),
               entry("pass", "fatal", forced_pass="fatal_bear"),
               entry("pass", "failed", forced_pass="analyst_failed"),
               entry("pass", "noplans", forced_pass="no_plans"),
               entry("pass", "chosen", forced_pass=None),
               entry("pass", "norecord", forced_pass="fatal_bear"),
               entry("no_order", "lost", stage="risk"), entry("skipped", "skip")]
    rows = {r["run_id"]: r for r in ps.decisions(entries, records)}
    assert set(rows) == set(records) | {"norecord"}
    assert {k: rows[k]["kind"] for k in buys} == {
        "sent": "sent", "moved": "no order: price moved", "declined": "declined",
        "late": "timed out", "refused": "refused at the re-check",
        "changed": "changed after approval", "unsent": "approved, not sent"}
    assert {k: rows[k]["group"] for k in ("fatal", "failed", "noplans", "chosen",
                                          "norecord")} == {
        "fatal": "PASS: fatal Bear", "failed": "PASS: forced (other)",
        "noplans": "PASS: no plan (tools)", "chosen": "PASS",
        "norecord": "PASS: fatal Bear"}  # the journal's code when there is no record
    assert rows["norecord"]["no_plan"] == "no record" and not rows["norecord"]["has_record"]
    assert rows["lost"]["no_plan"] == "the chosen plan is not in the record's ledger"


def test_the_plan_is_sent_at_the_decision_s_end_never_before_its_as_of():
    p = plan(as_of=ny("10:00", 10))
    assert ps.decision_end(record("r"), p) == ny("10:00", 30)  # 10 + 15 + 5 seconds
    assert ps.decision_end(record("r", timings=(1, 1, 1)), p) == ny("10:00", 10)
    assert ps.decision_end({"checked_at": None}, p) == ny("10:00", 10)
    # the approval's and the send's timings are after the decision: not counted
    rec = record("r")
    rec["timings_ms"] |= {"approval": 90_000, "send": 2_000}
    assert ps.decision_end(rec, p) == ny("10:00", 30)


def test_a_plan_choose_cannot_read_is_left_out():
    odd = {**plan("plan-2"), "setup": "vwap_reclaim"}
    bare = plan("plan-3")
    del bare["labels"]["suggested_multiple"]
    rows = ps.decisions([entry("pass", "p")], {"p": record("p", plans=[odd, bare, plan()])})
    assert rows[0]["plan"]["plan_id"] == "plan-1"
    assert ps.decisions([entry("pass", "p")], {"p": record("p", plans=[odd])})[0][
        "no_plan"] == "no valid plan"


def test_a_plan_off_its_suggested_multiple_is_counted():
    p = plan(multiple="2")
    p["reward_to_risk"] = "1.50"
    [r] = ps.decisions([entry("pass", "p")], {"p": record("p", plans=[p])})
    assert r["off_multiple"] is True


# ---- the replay ----------------------------------------------------------------------

def replay(cache, p: dict | None, sent_at: datetime | None = None, symbol="AAA") -> dict:
    return ps.replay(p, "no valid plan", sent_at or ny("10:00", 30), symbol, TUE, cache,
                     limits(), fees())


def test_a_replay_fills_at_the_limit_and_scores_like_b0(cache):
    target_day(cache)
    rp = replay(cache, plan())
    assert (rp["outcome"], rp["exit_reason"], rp["shares"]) == ("filled", "target", 29)
    assert (rp["net_pnl"], rp["r_net"]) == (D("26.02"), D("0.8972"))  # as B0's test


def test_stop_before_target_in_the_same_bar(cache):
    cache.save(MINUTE, "AAA", TUE, [bar("10:01", 100, 100.2, 100, 100.1),
                                    bar("10:02", 100.1, 101.5, 98.9, 100),
                                    flat("15:55", 100)])
    rp = replay(cache, plan())
    assert (rp["exit_reason"], rp["exit"]) == ("stop", D("99.00"))
    assert rp["r_net"] < D("-1")


def test_no_fill_no_plan_size_refused_and_missing_bars(cache):
    cache.save(MINUTE, "AAA", TUE, [flat("10:01", 101), flat("15:55", 101)])
    assert replay(cache, plan())["outcome"] == "no fill"
    assert replay(cache, None) == {"outcome": "no plan", "why": "no valid plan"}
    wide = plan(stop="40.00")  # max_loss 50.00 buys no share at a 60.00 risk
    assert replay(cache, wide)["outcome"] == "size refused"
    gone = replay(cache, plan(), symbol="ZZZ")
    assert gone == {"outcome": "bars missing", "missing": (MINUTE, "ZZZ", TUE)}


def test_an_entry_sent_after_the_next_bar_s_window_never_fills(cache):
    target_day(cache)  # the first bar after 10:00:30 starts 10:01; sent 10:01:30: 10:05
    rp = replay(cache, plan(), ny("10:01", 30))
    assert rp["outcome"] == "no fill"


# ---- the report ----------------------------------------------------------------------

def scan(when: datetime, *symbols: str) -> dict:
    return {"status": "run_day_scan", "ok": True, "at": when.isoformat(),
            "candidates": list(symbols)}


@pytest.fixture
def fixed_plan(monkeypatch):
    """B0's menu gives every candidate the same plan as the records' (entry 100.00, stop
    99.00, target 101.00)."""
    p = {**plan(), "ok": True, "structure": "or_low"}
    monkeypatch.setattr(b0, "menu", lambda symbol, bars, now, limits: ([dict(p)], None))


def test_buy_vs_pass_and_the_agents_vs_b0_both_ways(cache, fixed_plan):
    for s in ("AAA", "BBB", "CCC"):
        target_day(cache, s)
    records = {"a": {**record("a", "BUY", plans=[plan()], pid="plan-1"), "symbol": "AAA"},
               "b": {**record("b", plans=[plan()]), "symbol": "BBB"},
               "c": {**record("c", plans=[plan()], forced="fatal_bear"), "symbol": "CCC"}}
    entries = [scan(ny("10:00", 3), "AAA", "BBB"), scan(ny("10:05", 3), "CCC"),
               entry("no_order", "a", "AAA", stage="risk",
                     reason="already 1 open position(s) (max 1)"),
               entry("pass", "b", "BBB"), entry("pass", "c", "CCC", forced_pass="fatal_bear")]
    rep = ps.report(entries, records, cache, limits(), fees(), resamples=50)
    g = rep["groups"]
    assert (g["BUY"]["filled"], g["PASS"]["filled"], g["PASS: fatal Bear"]["filled"]) == \
        (1, 1, 1)
    assert g["BUY"]["mean_r"] == D("0.8972")
    assert rep["buy_vs_pass"]["difference"] == D("0.0000")  # the same plan both ways
    assert rep["buy_by_fate"]["no order (risk)"]["decisions"] == 1
    t = rep["as_traded"]
    # B0 trades AAA at 10:00 only: its position is open until the 10:05 bar ends, so BBB
    # (same cycle) and CCC (10:05:03) are refused. The agents' AAA BUY was refused by the
    # one-position limit: 0R as traded, like B0's refusals
    assert (t["candidates"], t["agent_trades"], t["b0_trades"]) == (3, 0, 1)
    assert (t["agent_mean_r"], t["b0_mean_r"]) == (D("0.0000"), D("0.2991"))
    assert t["mean_difference"] == D("-0.2991")
    s = rep["same_ledger"]
    # same ledgers, no limits: the rule takes plan-1 on all three, the agents on AAA only
    assert (s["candidates"], s["buys_matching_rule"]) == (3, 1)
    assert (s["agent_mean_r"], s["b0_mean_r"]) == (D("0.2991"), D("0.8972"))
    assert s["mean_difference"] == D("-0.5981")
    text = ps.render(rep)
    assert "PASS: fatal Bear" in text and "BUY - PASS mean R: 0.0000" in text
    assert "The agents vs B0 as traded" in text and "over the same ledgers" in text


def test_a_sent_buy_counts_its_replay_as_traded(cache, fixed_plan):
    target_day(cache, "AAA")
    cid = "ta-0009"
    records = {"a": record("a", "BUY", plans=[plan()], pid="plan-1")}
    entries = [scan(ny("10:00", 3), "AAA"),
               entry("approved_not_sent", "a", client_order_id=cid),
               {"status": "submitting", "client_order_id": cid, "at": ny("10:00", 40)
                .isoformat()}]
    t = ps.report(entries, records, cache, limits(), fees(), resamples=50)["as_traded"]
    assert (t["candidates"], t["agent_trades"], t["b0_trades"]) == (1, 1, 1)
    assert t["mean_difference"] == D("0.0000")


def test_a_price_moved_refusal_at_the_re_check_is_replayed_as_traded(cache, fixed_plan):
    target_day(cache, "AAA")
    target_day(cache, "BBB")
    records = {"a": record("a", "BUY", plans=[plan()], pid="plan-1"),
               "b": {**record("b", "BUY", plans=[plan()], pid="plan-1"), "symbol": "BBB"}}
    entries = [scan(ny("10:00", 3), "AAA"), scan(ny("10:20", 3), "BBB"),
               entry("refused_after_approval", "a",
                     reason="re-check failed at size: price moved: ask 100.4 is above"),
               entry("refused_after_approval", "b", "BBB",
                     reason="re-check failed at risk: daily loss")]
    rep = ps.report(entries, records, cache, limits(), fees(), resamples=50)
    rows = {r["run_id"]: r for r in rep["rows"]}
    assert rows["a"]["kind"] == "refused at the re-check: price moved"
    assert rows["b"]["kind"] == "refused at the re-check"
    t = rep["as_traded"]
    assert t["agent_trades"] == 1  # AAA's replay counts; BBB, refused by a limit, is 0R
    assert t["candidates"] == 2


def test_an_unknown_send_time_is_unknown_not_0r():
    assert ps._r({"outcome": "no plan", "why": ps.NO_TIME}) is None
    assert ps._r({"outcome": "no plan", "why": "no valid plan"}) == D(0)
    assert ps._r({"outcome": "bars missing"}) is None
    assert ps._r({"outcome": "no fill"}) == D(0)


def test_a_pass_on_b0_s_trade_counts_against_the_agents(cache, fixed_plan):
    target_day(cache, "AAA")
    target_day(cache, "BBB")
    records = {"a": {**record("a"), "symbol": "AAA"},  # PASS, no valid plan
               "b": {**record("b"), "symbol": "BBB"}}
    entries = [scan(ny("10:00", 3), "AAA", "BBB"), entry("pass", "a", "AAA"),
               entry("pass", "b", "BBB")]
    rep = ps.report(entries, records, cache, limits(), fees(), resamples=50)
    t = rep["as_traded"]
    assert (t["candidates"], t["agent_trades"], t["b0_trades"]) == (2, 0, 1)
    assert t["mean_difference"] == D("-0.4486")  # (0 - 0.8972 + 0 - 0) / 2
    assert len(t["intervals"]) == 2
    assert rep["same_ledger"]["candidates"] == 0  # no plan in either ledger: no pick


def test_unknown_sides_missing_bars_and_repeats_are_left_out(cache, fixed_plan):
    target_day(cache, "AAA")
    cid = "ta-0010"
    records = {"lost": record("lost", "BUY", plans=[plan()], pid="plan-9"),
               "again": record("again", plans=[plan()])}
    entries = [scan(ny("10:00", 3), "AAA", "ZZZ"),
               entry("approved_not_sent", "lost", client_order_id=cid),
               {"status": "submitting", "client_order_id": cid,
                "at": ny("10:00", 40).isoformat()},
               entry("pass", "again", when=ny("10:01")),  # the same day and symbol
               entry("pass", "zzz", "ZZZ")]
    rep = ps.report(entries, records, cache, limits(), fees(), resamples=50)
    t, s = rep["as_traded"], rep["same_ledger"]
    assert (t["candidates"], t["not_known"]) == (0, 1)  # ZZZ: B0's bars are missing
    assert t["missing"] == [(MINUTE, "ZZZ", TUE)]
    assert s["not_known"] == 1 and s["candidates"] == 1  # the repeat of AAA only
    assert rep["b0_missing"] == [(MINUTE, "ZZZ", TUE)] and rep["decisions_missing"] == []


def test_money_rounds_a_loss_down_to_the_cent():
    gross, net, r = b0.money(3, D("10.00"), D("9.00"), D("10.005"), D("9.50"), TUE, fees())
    assert gross == D("-1.52")  # -1.515 rounded down, as tools.realized
    assert net < gross and r == (net / 3).quantize(D("0.0001"))


def test_the_command_end_to_end(tmp_path, cache, fixed_plan, capsys):
    target_day(cache)
    path = write_copy(tmp_path / "copy", [scan(ny("10:00", 3), "AAA"), entry("pass", "p")],
                      [record("p", plans=[plan()])])
    out = tmp_path / "out" / "passes.json"
    code = ps.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
                    str(cache.root), "--json", str(out)])
    text = capsys.readouterr().out
    assert code == 0, text
    assert "PASS scoring: 1 decisions (0 without a record)" in text
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["groups"]["PASS"]["filled"] == 1
    assert data["rows"][0]["replay"]["r_net"] == "0.8972"


def test_the_command_exits_3_on_missing_bars(tmp_path, cache, capsys):
    path = write_copy(tmp_path / "copy", [entry("pass", "p")], [record("p", plans=[plan()])])
    assert ps.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
                    str(cache.root)]) == 3
    assert "evals.bars --journal <copy> --decisions" in capsys.readouterr().out


def test_the_command_never_writes_under_journal_or_runs_with_trading_off(tmp_path,
                                                                          monkeypatch,
                                                                          capsys):
    from evals.source import LIVE_JOURNAL_DIR
    path = write_copy(tmp_path / "copy", [])
    assert ps.main(["--journal", str(path), "--config", str(EXAMPLE), "--json",
                    str(LIVE_JOURNAL_DIR / "passes.json")]) == 2
    assert "never writes under" in capsys.readouterr().err
    off = dataclasses.replace(limits(), trading_enabled=False)
    monkeypatch.setattr(ps, "load_limits", lambda: off)
    assert ps.main(["--journal", str(path), "--config", str(EXAMPLE)]) == 2
    assert "trading_enabled is not true" in capsys.readouterr().err


# ---- evals.bars --decisions ----------------------------------------------------------

def test_bars_decisions_asks_for_every_decided_day(tmp_path, cache, capsys):
    import evals.bars as eb
    entries = [entry("pass", "p", "AAA"), entry("no_order", "b", "bbb"),
               entry("skipped", "s", "SKIP")]
    assert eb.decision_needs(entries) == [(MINUTE, "AAA", TUE), (MINUTE, "BBB", TUE)]
    path = write_copy(tmp_path / "copy", entries)
    args = ["--journal", str(path), "--config", str(EXAMPLE), "--cache", str(cache.root)]
    after = datetime(2026, 12, 30, 12, 0, tzinfo=NY)
    eb.main(args + ["--decisions"], now=after)
    out = capsys.readouterr().out
    assert "missing: 1Min AAA 2026-12-29" in out and "missing: 1Min BBB 2026-12-29" in out
    assert "SKIP" not in out


# ---- the flat-by exit at the bar's open: the sensitivity line (#363) -----------------

def test_the_report_rescores_every_flat_by_exit_at_the_open(cache, fixed_plan):
    for s in ("AAA", "BBB"):
        cache.save(MINUTE, s, TUE, [bar("10:01", 100, 100.5, 100, 100.4),
                                    bar("15:55", 100.3, 100.9, 100.2, 100.8)])
    records = {"a": {**record("a", "BUY", plans=[plan()], pid="plan-1"), "symbol": "AAA"},
               "b": {**record("b", plans=[plan()]), "symbol": "BBB"}}
    entries = [scan(ny("10:00", 3), "AAA", "BBB"),
               entry("no_order", "a", "AAA", stage="risk", reason="risk"),
               entry("pass", "b", "BBB")]
    rep = ps.report(entries, records, cache, limits(), fees(), resamples=50)
    f = fees()
    close = b0.money(29, D("100.00"), D("99.00"), D("100.10"), D("100.8"), TUE, f)[2]
    at_open = b0.money(29, D("100.00"), D("99.00"), D("100.10"), D("100.3"), TUE, f)[2]
    assert rep["groups"]["BUY"]["mean_r"] == close  # the pre-registered close still counts
    fo = rep["flat_by_open"]
    assert fo["flatten_exits"] == 2
    assert fo["groups"]["BUY"] == {"filled": 1, "mean_r": at_open}
    assert fo["groups"]["PASS"] == {"filled": 1, "mean_r": at_open}
    assert fo["buy_vs_pass"] == D("0.0000") and fo["as_traded"] is not None
    assert rep["rows"][0]["replay"]["exit"] == D("100.8")
    text = ps.render(rep)
    assert "Sensitivity (#363, not used by any decision)" in text
    assert f"BUY mean R {at_open}" in text
