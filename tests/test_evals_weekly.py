"""The weekly report (#334 section 4, Phase 6 PR 5). Small synthetic journal copies and
records; the network is blocked and nothing is fetched."""
from __future__ import annotations

import dataclasses
import json
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

import evals.weekly as wk
from evals.barcache import NY
from evals.costs import CONFIG_DIR, EXAMPLE_NAME, load_costs, parse_costs
from evals.source import EvalsError
from tests.evals_helpers import DAY, record, trade, write_copy
from tools.config import load_limits

D = Decimal
EXAMPLE = CONFIG_DIR / EXAMPLE_NAME
TUE = date(2026, 12, 29)
SONNET, HAIKU = "claude-sonnet-5-5", "claude-haiku-5-5"


def u(i: int, o: int, w: int = 0, r: int = 0) -> dict:
    return {"input_tokens": i, "output_tokens": o, "cache_creation_input_tokens": w,
            "cache_read_input_tokens": r}


def at(day: date, hhmm: str) -> str:
    return datetime.combine(day, datetime.strptime(hhmm, "%H:%M").time(),
                            tzinfo=NY).isoformat()


# ---- tokens and Claude cost ----------------------------------------------------------

def test_a_call_s_tokens_go_to_each_iteration_s_model_and_the_excess_to_the_server():
    call = {"requested_model": SONNET, "serving_model": SONNET, "usage": u(150, 30, 10, 5),
            "iterations": [{"type": "message", "model": SONNET, "usage": u(100, 20)},
                           {"type": "advisor_message", "model": HAIKU, "usage": u(30, 5)}]}
    assert wk.call_usage(call) == {
        SONNET: {"input_tokens": 120, "output_tokens": 25,
                 "cache_creation_input_tokens": 10, "cache_read_input_tokens": 5},
        HAIKU: {"input_tokens": 30, "output_tokens": 5}}
    # the iterations' sum is larger than the top level: the sum counts, nothing negative
    assert wk.call_usage({"serving_model": SONNET, "usage": u(10, 1),
                          "iterations": [{"model": SONNET, "usage": u(40, 4)}]}) == {
        SONNET: {"input_tokens": 40, "output_tokens": 4}}
    # no serving model: the requested one; neither: "unknown"
    assert wk.call_usage({"requested_model": HAIKU, "usage": u(1, 1)}) == {
        HAIKU: {"input_tokens": 1, "output_tokens": 1}}
    assert list(wk.call_usage({"usage": u(1, 0)})) == ["unknown"]


def test_a_record_s_tokens_add_up_every_calls_list():
    rec = record("r1", usage=(1000, 100, 50, 25))  # three runs, one call each, no model
    assert wk.record_usage(rec) == {"unknown": {
        "input_tokens": 3000, "output_tokens": 300, "cache_creation_input_tokens": 150,
        "cache_read_input_tokens": 75}}
    assert wk.record_usage(None) == {}


def test_the_cost_of_tokens_by_the_example_price_table():
    costs, _ = load_costs(EXAMPLE)
    usd, unknown = costs.tokens_cost({SONNET: {"input_tokens": 1_000_000,
                                               "output_tokens": 100_000,
                                               "cache_creation_input_tokens": 200_000,
                                               "cache_read_input_tokens": 1_000_000},
                                      "unknown": {"input_tokens": 5}})
    assert usd == D("2.00") + D("1.00") + D("0.50") + D("0.10")
    assert unknown == ["unknown"]
    assert costs.data_per_month == D("99.00") and costs.prices_as_of == "2026-11-03"


@pytest.mark.parametrize("config", [
    {}, {"data": {"usd_per_month": "99"}},
    {"data": {"usd_per_month": "99"}, "claude_prices": {"usd_per_million": {}}},
    {"data": {"usd_per_month": "99"}, "claude_prices": {"usd_per_million": {
        SONNET: {"input": "2", "output": "10"}}}},
    {"data": {"usd_per_month": "-1"}, "claude_prices": {"usd_per_million": {
        SONNET: {"input": "2", "output": "10", "cache_write": "2.5", "cache_read": "0.1"}}}},
    {"data": {"usd_per_month": "99"}, "claude_prices": {"usd_per_million": {
        SONNET: {"input": "x", "output": "10", "cache_write": "2.5", "cache_read": "0.1"}}}},
])
def test_a_bad_cost_config_is_refused(config):
    with pytest.raises(EvalsError):
        parse_costs(config)


# ---- 1. activity ---------------------------------------------------------------------

def test_tools_settled_a_decision_without_a_plan_or_with_every_plan_extended_or_unknown():
    def rec(*extended):
        return {"exit_plans": [{"labels": {"extended": e}} for e in extended]}
    assert wk.tool_settled(None) is None
    assert wk.tool_settled({"exit_plans": []}) is True
    assert wk.tool_settled({}) is True
    assert wk.tool_settled(rec(True, None)) is True
    assert wk.tool_settled(rec(True, False)) is False


def test_trading_held_and_capped_days():
    mon, tue = date(2026, 12, 28), TUE
    entries = [{"status": "run_day_start", "day": "2026-12-28", "at": at(mon, "09:00")},
               {"status": "run_day_end", "reason": "held: the broker check failed",
                "at": at(mon, "09:01")},
               {"status": "run_day_start", "at": at(tue, "09:00")},
               {"status": "run_day_end", "reason": "decision cap reached (10)",
                "at": at(tue, "13:00")},
               {"status": "run_day_cap", "reason": "token cap reached (600000 today)",
                "at": at(mon, "11:00")},
               {"status": "run_day_start", "day": "not a day"}]
    assert wk.day_kinds(entries) == {"trading": {mon, tue}, "held": {mon},
                                     "capped": {mon, tue}}
    # a budget-file or lock failure also stops decisions, but no cap bound
    wed = date(2026, 12, 30)
    failures = [{"status": "run_day_cap", "reason": "daily budget lock timed out",
                 "at": at(wed, "10:00")},
                {"status": "run_day_cap", "reason": "daily budget file could not be written",
                 "at": at(wed, "10:05")}]
    assert wk.day_kinds(failures)["capped"] == set()


def week_copy(tmp_path, *, trades=(), extra=()):
    """Two decisions on Tuesday Dec 29 (a PASS with a record, a BUY that traded) and one
    from the week before (Dec 22, outside the week)."""
    t = trade(DAY, fill="100.02", exits=[("10", "102.00", "target")], pnl="19.80",
              entry="100.00", stop="98.00", target="102.00", max_loss="21.00", **dict(trades))
    rid = t[0]["run_id"]
    old = DAY - timedelta(days=7)
    entries = [{"status": "run_day_start", "day": "2026-12-22", "at": old.isoformat()},
               {"status": "run_day_start", "day": "2026-12-29", "at": DAY.isoformat()},
               {"status": "pass", "run_id": "p" * 16, "symbol": "AMD", "forced_pass": "fatal_bear",
                "checked_at": (DAY - timedelta(minutes=5)).isoformat()},
               {"status": "pass", "run_id": "o" * 16, "symbol": "OLD", "forced_pass": None,
                "checked_at": old.isoformat()}, *t, *extra]
    buy = {**record(rid, multiple="2", provisional=False), "checked_at": DAY.isoformat()}
    passed = {**record("p" * 16, extended=True, usage=(500, 50, 0, 0)),
              "checked_at": (DAY - timedelta(minutes=5)).isoformat()}
    return write_copy(tmp_path / "copy", entries, [buy, passed]), rid


def ledger_of(path):
    from evals.costs import load_fees
    from evals.source import load
    from evals.trades import build
    src = load(path)
    return src, build(src, load_fees(EXAMPLE)[0])


def test_the_week_s_activity(tmp_path):
    path, rid = week_copy(tmp_path)
    src, led = ledger_of(path)
    decided = wk.decisions(src.entries, src.records)
    assert [(r["run_id"], r["action"], r["forced_pass"], r["tool_settled"]) for r in decided] \
        == [("o" * 16, "PASS", False, None), ("p" * 16, "PASS", True, True),
            (rid, "BUY", False, False)]
    a = wk.activity(src.entries, decided, led, wk.day_kinds(src.entries),
                    TUE - timedelta(days=6), TUE)
    assert (a["trading_days"], a["decisions"], a["buy"], a["pass"], a["forced_pass"]) == \
        (1, 2, 1, 1, 1)
    assert a["tool_settled"] == 1 and a["tool_settled_tokens"] == 3 * 550
    assert a["tokens"] == 3 * 1175 + 3 * 550 and a["tokens_max_day"] == a["tokens"]
    assert a["decisions_without_record"] == 0  # the old PASS is outside the week
    assert a["tickets"]["auto_paper"] == 1 and a["tickets"]["ivan"] == 0
    assert a["orders"] == {"closed": 1, "open": 0, "unfilled": 0}


def test_one_decision_however_many_entries_it_journaled():
    rid = "r" * 16
    entries = [{"status": s, "run_id": rid, "symbol": "NVDA",
                "checked_at": (DAY + timedelta(seconds=i)).isoformat()}
               for i, s in enumerate(("approved_not_sent", "refused_after_approval"))]
    entries.append({"status": "skipped", "run_id": "s" * 16, "symbol": "X",
                    "checked_at": DAY.isoformat()})
    [row] = wk.decisions(entries, {})
    assert (row["run_id"], row["action"], row["tokens"], row["tool_settled"]) == (
        rid, "BUY", None, None)


# ---- 6. blocks -----------------------------------------------------------------------

def test_a_block_is_explained_only_when_resolved_with_a_cause():
    days = [date(2026, 11, 2) + timedelta(days=i) for i in range(30)]
    first = days[-wk.BLOCK_DAYS]

    def block(bid: str, day: date) -> dict:
        return {"status": "reconcile_block", "block_id": bid, "kind": "unexpected_position",
                "reason": "x" * 300, "at": at(day, "10:00")}
    entries = [block("old", days[0]), block("open", first), block("bare", days[-1]),
               block("why", days[-2]),
               {"status": "reconcile_block_resolved", "block_id": "bare",
                "note": "checked the broker"},
               {"status": "reconcile_block_resolved", "block_id": "why",
                "cause": "a manual order in the broker's app"}]
    b = wk.blocks(entries, days)
    assert (b["days"], b["opened"], b["resolved"], b["unexplained"]) == (20, 3, 2, 3)
    assert b["older_unresolved"] == 1  # "old", before the window and still open: unexplained
    assert [r["block_id"] for r in b["rows"]] == ["open", "bare", "why"]
    assert len(b["rows"][0]["reason"]) == 160
    assert [r["note"] for r in b["rows"]] == [None, "checked the broker", None]
    assert wk.blocks(entries, []) == {"days": 0, "opened": 0, "older_unresolved": 2,
                                      "resolved": 0, "unexplained": 2, "rows": []}


# ---- 7. the checklist ----------------------------------------------------------------

def stats(n: int, mean_r="0.30", low="0.05", dd="120.00", scored: int | None = None,
          unknown_pnl=()) -> dict:
    return {"trades": n, "n": n if scored is None else scored,
            "mean_r": D(mean_r) if mean_r else None,
            "intervals": [{"level": "0.95", "low": low, "high": "0.6"}] if low else [],
            "max_drawdown": D(dd) if dd else None, "unknown_pnl": list(unknown_pnl)}


def vs(diff="0.25", n=100) -> dict:
    return {"mean_r_difference": D(diff), "agent_n": n}


def bench(agent="900", spy="400", **kw) -> dict:
    return {"agent_total": D(agent), "h1_total": D(spy), "missing": [],
            "outside_days": {"trades": 0}, **kw}


BLOCKS_OK = {"unexplained": 0, "days": 20}


def statuses(checks) -> list[str]:
    return [c["status"] for c in checks]


def test_nothing_that_depends_on_trades_is_met_below_100_trades():
    checks = wk.checklist(stats(99), vs(n=99), False, bench(), BLOCKS_OK)
    assert statuses(checks) == ["not met"] + ["not met (n 99 < 100)"] * 4 + ["met"]
    assert statuses(wk.checklist(stats(100), vs(), False, bench(), BLOCKS_OK)) == ["met"] * 6


def test_each_test_counts_the_trades_its_number_uses():
    # 120 closed, but mean R over 97 scored, and B0 compared on 60 of the agent's trades
    checks = wk.checklist(stats(120, scored=97), vs(n=60), False, bench(), BLOCKS_OK)
    assert statuses(checks) == ["met", "not met (n 97 < 100)", "not met (n 60 < 100)",
                                "met", "met", "met"]


def test_the_blocks_test_needs_20_trading_days():
    checks = wk.checklist(stats(150), vs(), False, bench(), {"unexplained": 0, "days": 12})
    assert checks[-1]["status"] == "not met (trading days 12 < 20)"


def test_each_test_can_fail_or_be_unknown():
    checks = wk.checklist(stats(150, low="-0.01", dd="500.00"), vs("0.09"), False,
                          bench("100"), {"unexplained": 1, "days": 20})
    assert statuses(checks) == ["met"] + ["not met"] * 5
    unknown = wk.checklist(stats(150, mean_r=None, low=None, dd=None), None, False,
                           bench(missing=[("1Day", "SPY", TUE)]), BLOCKS_OK)
    assert statuses(unknown) == ["met"] + ["unknown"] * 4 + ["met"]


def test_a_partial_number_is_unknown_never_met():
    b0_missing = wk.checklist(stats(150), vs(), True, bench(), BLOCKS_OK)
    assert b0_missing[2]["status"] == "unknown"  # B0 could not decide some candidates
    unknown_pnl = wk.checklist(stats(150, unknown_pnl=["NVDA 2026-12-29"]), vs(), False,
                               bench(), BLOCKS_OK)
    assert unknown_pnl[3]["status"] == "unknown"
    outside = wk.checklist(stats(150), vs(), False, bench(outside_days={"trades": 2}),
                           BLOCKS_OK)
    assert outside[3]["status"] == "unknown"


# ---- 5. the open questions -----------------------------------------------------------

def b0_trade(multiple: str, r: str, hhmm: str = "10:05", provisional: bool = False) -> dict:
    return {"multiple": D(multiple), "r_net": D(r), "atr_5m_provisional": provisional,
            "cycle_at": datetime.fromisoformat(at(TUE, hhmm))}


def test_the_314_and_315_rules_need_40_b0_samples_at_or_below_zero():
    lim = load_limits()
    losing = [b0_trade("1.00", "-0.10", "09:50", True)] * 40
    oq = wk.open_questions(losing, [], [], [TUE], [], lim, 3)
    assert oq["314"]["rule_condition"] is True and oq["315"]["rule_condition"] is True
    assert oq["314"]["b0"] == {"1R": {"n": 40, "mean_r": D("-0.1000")}}
    assert oq["315"]["b0_by_time"] == {"09:45-10:00": {"n": 40, "mean_r": D("-0.1000")}}
    oq = wk.open_questions(losing[:39] + [b0_trade("2", "1.0", "10:20")], [], [], [TUE], [],
                           lim, 3)
    assert oq["314"]["rule_condition"] is False and oq["315"]["rule_condition"] is False
    assert set(oq["315"]["b0_by_time"]) == {"09:45-10:00", "later"}


def test_the_269_share_counts_cycles_over_the_per_cycle_limit_in_the_last_20_days():
    days = [d for d in (date(2026, 10, 5) + timedelta(days=i) for i in range(26))
            if d.weekday() < 5]  # Oct 5-30, 2026: 20 sessions, no holiday
    assert len(days) == 20
    lim = load_limits()

    def scan(day, n):
        return {"status": "run_day_scan", "ok": True, "at": at(day, "10:00"),
                "candidates": [f"S{i}" for i in range(n)]}
    entries = [scan(d, 4 if i < 1 else 2) for i, d in enumerate(days)]
    oq = wk.open_questions([], [], entries, days, [], lim, 3)
    assert oq["269"] == {"days": 20, "cycles": 20, "over_per_cycle": 1,
                         "share": D("0.0500"), "close_269": True}
    assert wk.open_questions([], [], entries[:5], days[:5], [], lim, 3)["269"][
        "close_269"] is False  # fewer than 20 trading days


# ---- 8. cost coverage ----------------------------------------------------------------

def test_cost_coverage_by_month_with_and_without_a_live_size():
    costs, _ = load_costs(EXAMPLE)
    closed = [{"day": TUE, "r_net": D("2.0")}, {"day": TUE, "r_net": D("1.5")},
              {"day": date(2027, 1, 4), "r_net": D("-1")}, {"day": TUE, "r_net": None}]
    sonnet = {"checked_at": at(TUE, "10:00"),
              "trader": {"run": {"calls": [{"serving_model": SONNET,
                                            "usage": u(1_000_000, 0)}]}}}
    odd = {"checked_at": at(TUE, "11:00"),
           "trader": {"run": {"calls": [{"serving_model": "claude-x", "usage": u(9, 9)}]}}}
    cc = wk.cost_coverage(closed, {"a": sonnet, "b": odd, "c": {}}, [], costs, D("30.00"))
    dec, jan = cc["months"]
    assert (dec["month"], dec["trades"], dec["live_pnl"], dec["claude"]) == \
        ("2026-12", 2, D("105.00"), D("2.00"))
    assert dec["claude_unpriced_models"] == ["claude-x"]
    assert dec["partial"] == ["1 trades without R", "unpriced models: claude-x"]
    assert dec["covered"] is None  # 105.00 covers 101.00, but both sides are partial
    assert (jan["live_pnl"], jan["claude"], jan["covered"]) == (D("-30.00"), D("0.00"), False)
    none = wk.cost_coverage(closed, {}, [], costs, None)
    assert [m["live_pnl"] for m in none["months"]] == [None, None]
    assert all(m["covered"] is None for m in none["months"])


def test_cost_coverage_is_known_only_with_every_record_and_every_r():
    costs, _ = load_costs(EXAMPLE)
    sonnet = {"checked_at": at(TUE, "10:00"),
              "trader": {"run": {"calls": [{"serving_model": SONNET,
                                            "usage": u(1_000_000, 0)}]}}}
    closed = [{"day": TUE, "r_net": D("4")}]
    cc = wk.cost_coverage(closed, {"a": sonnet}, [], costs, D("30.00"))
    assert cc["months"][0]["covered"] is True and cc["months"][0]["partial"] == []
    lost = [{"day": TUE, "tokens": None}]
    cc = wk.cost_coverage(closed, {"a": sonnet}, lost, costs, D("30.00"))
    assert cc["months"][0]["partial"] == ["1 decisions without a record"]
    assert cc["months"][0]["covered"] is None


# ---- the command ---------------------------------------------------------------------

def test_the_command_writes_both_files_and_exits_3_while_bars_are_missing(tmp_path, capsys):
    path, _ = week_copy(tmp_path)
    out = tmp_path / "out"
    code = wk.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
                    str(tmp_path / "cache"), "--live-max-loss", "25", "--out", str(out)])
    printed = capsys.readouterr().out
    assert code == 3, printed
    assert printed.startswith("Week ending 2026-12-29: closed trades 1, net ")
    text = (out / "report.md").read_text(encoding="utf-8")
    for heading in ("## 1. Activity", "## 2. The week's closed trades", "## 3. Since the start",
                    "## 4. The agent vs B0, H1 and H2", "## 5. The open questions",
                    "## 6. Blocks", "## 7. Go-live checklist", "## 8. Cost coverage"):
        assert heading in text
    assert "bar files are missing" in text and "None |" not in text
    assert "| all |" in text and "| ivan |" in text
    assert "not met (n 1 < 100)" in text
    assert "Sensitivity (#363)" in text and "section 7 tests the close" in text
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert set(data["subsets"]["all"]["b0"]["flat_by_open"]) >= {"allowance", "median_fill"}
    assert set(data["subsets"]["all"]["benchmarks"]["flat_by_open"]) == {
        "h1_intraday_total", "h2_total"}
    assert data["week"] == {"start": "2026-12-23", "end": "2026-12-29"}
    assert data["subsets"]["all"]["since_start"]["trades"] == 1
    assert data["subsets"]["ivan"]["since_start"]["trades"] == 0
    assert data["drawdown"]["limit"] == "500" and data["drawdown"]["reached"] is False
    assert data["costs"]["months"][0]["live_pnl"] is not None


def test_a_pre_ai_pass_is_not_a_decision_and_has_its_own_line(tmp_path, capsys):
    pre = {"status": "pass", "run_id": "q" * 16, "symbol": "CCC", "forced_pass": "no_plans",
           "pre_ai": True, "checked_at": (DAY - timedelta(minutes=3)).isoformat()}
    path, _ = week_copy(tmp_path, extra=[pre])
    out = tmp_path / "out"
    wk.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
             str(tmp_path / "cache"), "--out", str(out)])
    capsys.readouterr()
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert data["activity"]["pre_ai"] == 1 and data["activity"]["decisions"] == 2
    text = (out / "report.md").read_text(encoding="utf-8")
    assert "| no plan before the AI (#297, not decisions) | 1 |" in text


def test_a_failed_technical_run_is_not_settled_by_the_tools():
    assert wk.tool_settled({"exit_plans": [],
                            "analysts": {"technical": {"run": {"ok": False}}}}) is False


def test_a_drawdown_of_500_is_flagged(tmp_path, capsys):
    losers = []
    for i in range(3):
        losers += trade(DAY + timedelta(minutes=10 * (i + 1)), fill="100.00",
                        exits=[("100", "98.00", "stop")], pnl="-200.00", closed_by="stop",
                        qty=100, entry="100.00", stop="98.00", target="102.00",
                        max_loss="210.00", symbol=f"L{i}")
    path, _ = week_copy(tmp_path, extra=losers)
    out = tmp_path / "out"
    wk.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
             str(tmp_path / "cache"), "--out", str(out)])
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert data["drawdown"]["reached"] is True
    text = (out / "report.md").read_text(encoding="utf-8")
    assert "**Reached: pause auto_paper" in text
    assert "Not computed: the live max_loss_per_trade is not set yet" in text
    capsys.readouterr()


def test_the_command_never_writes_under_journal(tmp_path, capsys):
    from evals.source import LIVE_JOURNAL_DIR
    path, _ = week_copy(tmp_path)
    code = wk.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
                    str(tmp_path / "cache"), "--out", str(LIVE_JOURNAL_DIR / "weekly")])
    assert code == 2 and "never writes under" in capsys.readouterr().err
    assert not (LIVE_JOURNAL_DIR / "weekly").exists()


def test_the_command_refuses_bad_input(tmp_path, monkeypatch, capsys):
    path = write_copy(tmp_path / "copy", [])
    with pytest.raises(SystemExit):
        wk.main(["--journal", str(path), "--live-max-loss", "-5"])
    assert wk.main(["--journal", str(path), "--config", str(EXAMPLE), "--out",
                    str(tmp_path / "o")]) == 2
    assert "no dated entry" in capsys.readouterr().err
    off = dataclasses.replace(load_limits(), trading_enabled=False)
    monkeypatch.setattr(wk, "load_limits", lambda: off)
    assert wk.main(["--journal", str(path), "--config", str(EXAMPLE)]) == 2
    assert "trading_enabled is not true" in capsys.readouterr().err


def test_ivan_approved_trades_are_their_own_subset(tmp_path, capsys):
    mine = trade(DAY + timedelta(minutes=30), fill="100.00", exits=[("10", "99.00", "stop")],
                 pnl="-10.00", closed_by="stop", by="ivan", symbol="AMD", entry="100.00",
                 stop="99.00", target="102.00", max_loss="11.00")
    path, _ = week_copy(tmp_path, extra=mine)
    out = tmp_path / "out"
    wk.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
             str(tmp_path / "cache"), "--out", str(out)])
    capsys.readouterr()
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert data["subsets"]["all"]["since_start"]["trades"] == 2
    ivan = data["subsets"]["ivan"]["since_start"]
    assert ivan["trades"] == 1 and ivan["mean_r"].startswith("-")
    assert data["activity"]["tickets"]["ivan"] == 1


def test_the_week_s_end_cuts_the_copy(tmp_path, capsys):
    path, _ = week_copy(tmp_path)
    out = tmp_path / "out"
    wk.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
             str(tmp_path / "cache"), "--week-ending", "2026-12-22", "--out", str(out)])
    assert capsys.readouterr().out.startswith("Week ending 2026-12-22: closed trades 0, net 0.00")
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert data["subsets"]["all"]["since_start"]["trades"] == 0  # Dec 29's trade is later
    assert data["activity"]["decisions"] == 1
    [month] = data["costs"]["months"]  # the Dec 22 PASS, which has no record
    assert month["partial"] == ["1 decisions without a record"] and month["covered"] is None


def test_in_short_never_shows_a_partial_net():
    rep = {"week": {"end": TUE}, "week_trades": [{"net_pnl": D("5.00")}, {"net_pnl": None}],
           "drawdown": {"current": None, "max": None, "limit": D("500")},
           "subsets": {"all": {"since_start": {"trades": 2, "mean_r": None},
                               "checklist": []}}}
    assert "closed trades 2, net unknown." in wk.in_short(rep)
    assert "drawdown unknown now (max unknown)" in wk.in_short(rep)


def test_a_cell_keeps_to_one_line():
    assert wk._table(["a"], [["two\nlines | here"]])[-1] == "| two lines / here |"


def test_a_note_is_listed_once(tmp_path, capsys):
    path, _ = week_copy(tmp_path)
    with path.open("a", encoding="utf-8") as f:
        f.write('{"status": "pass", "run_id"')  # a cut-off last line
    out = tmp_path / "out"
    wk.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
             str(tmp_path / "cache"), "--out", str(out)])
    capsys.readouterr()
    notes = json.loads((out / "report.json").read_text(encoding="utf-8"))["notes"]
    cut = [n for n in notes if "cut off" in n]
    assert len(cut) == 1, notes


def test_the_b0_counts_reach_the_report(tmp_path, monkeypatch, capsys):
    seen = []

    def fake(entries, rows, cache, limits, fees, **kw):
        seen.append((kw["per_cycle"], kw["max_decisions"]))
        return real(entries, rows, cache, limits, fees, **kw)
    real = wk.b0_report
    monkeypatch.setattr(wk, "b0_report", fake)
    path, _ = week_copy(tmp_path)
    args = ["--journal", str(path), "--config", str(EXAMPLE), "--cache",
            str(tmp_path / "cache"), "--out", str(tmp_path / "out")]
    wk.main(args + ["--per-cycle", "3", "--max-decisions", "7"])
    assert seen == [(3, 7), (3, 7)]  # all, then ivan
    for bad in (["--per-cycle", "0"], ["--max-decisions", "0"]):
        with pytest.raises(SystemExit):
            wk.main(args + bad)
    capsys.readouterr()
