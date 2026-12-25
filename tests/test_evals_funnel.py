"""The funnel (#334's addition, Phase 6 PR 8). Small synthetic journal copies and records,
shaped like run_day's entries; no bars, no network."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import evals.funnel as fn
from evals.barcache import NY
from evals.costs import CONFIG_DIR, EXAMPLE_NAME, load_fees
from evals.source import load
from evals.trades import build
from tests.evals_helpers import DAY, trade, write_copy
from tools.config import load_limits

D = Decimal
EXAMPLE = CONFIG_DIR / EXAMPLE_NAME
LIMITS = load_limits(CONFIG_DIR / "limits.example.json")  # never the local config
TUE = date(2026, 12, 29)


def ny(hhmm: str, second: int = 0, day: date = TUE) -> datetime:
    return datetime.combine(day, datetime.strptime(hhmm, "%H:%M").time(),
                            tzinfo=NY).replace(second=second)


def scan(when: datetime, cands=(), rejected=0, by_reason=None, only=None, ok=True) -> dict:
    e = {"status": "run_day_scan", "ok": ok, "at": when.isoformat(),
         "candidates": list(cands), "rejected": rejected}
    if by_reason is not None:
        e |= {"rejected_by_reason": by_reason, "only_failure": only or {}}
    return e


def entry(status, rid, symbol="AAA", when: datetime | None = None, **kw) -> dict:
    return {"status": status, "run_id": rid, "symbol": symbol,
            "checked_at": (when or ny("10:01")).isoformat(), **kw}


def plan(pid="plan-1", extended=False, risk="1.40", as_of: datetime | None = None) -> dict:
    stop = D("100.00") - D(risk)
    return {"plan_id": pid, "setup": "orb", "structure_level": "or_low", "entry": "100.00",
            "stop": str(stop), "target": str(D("100.00") + D(risk)), "risk_per_share": risk,
            "as_of": (as_of or ny("10:00")).isoformat(),
            "labels": {"extended": extended, "suggested_multiple": "1"}}


FINISHED = {"technical": {"run": {"ok": True}}}  # the technical run finished


def record(rid, action="PASS", plans=(), pid=None, forced=None) -> dict:
    return {"run_id": rid, "exit_plans": list(plans), "analysts": FINISHED,
            "trader": {"action": action, "plan_id": pid, "forced_pass": forced}}


def test_scans_count_the_entry_window_only():
    entries = [scan(ny("09:40"), ["PRE"], 50, {"gap": 50}),  # before 09:45: a pre-scan
               scan(ny("10:00"), ["AAA", "bbb"], 48, {"gap": 47, "price": 3},
                    {"gap": 45, "price": 1}),
               scan(ny("10:05"), ["AAA"], 49, {"gap": 49}, {"gap": 49}),
               scan(ny("10:10"), ok=False),
               scan(ny("10:15"), ["CCC"], 20),  # before #212: no rejected_by_reason
               scan(ny("15:40"), ["LATE"], 10)]  # after the 15:30 window end
    s = fn.scans(entries, LIMITS)
    assert (s["scans"], s["failed_scans"], s["symbols_checked"], s["rejected"]) == \
        (3, 1, 121, 117)
    assert s["rejected_without_reasons"] == 20
    assert s["rejected_by_reason"] == {"gap": 96, "price": 3}
    assert s["only_failure"] == {"gap": 94, "price": 1}
    assert s["candidates"] == {(TUE, "AAA"), (TUE, "BBB"), (TUE, "CCC")}
    assert s["candidate_mentions"] == 4


def test_the_reasons_a_pass_and_an_unsent_buy_are_lost():
    failed = {"technical": {"run": {"ok": False}}}  # its ledger says nothing about the tools
    records = {"f": record("f", plans=[plan()], forced="fatal_bear"),
               "a": {**record("a", forced="analyst_failed"), "analysts": failed},
               "x": record("x", plans=[plan(extended=True)]),
               "c": record("c", plans=[plan()]),
               # #387: an empty ledger is the tools' verdict, whatever the code
               "nf": record("nf", forced="fatal_bear"), "nn": record("nn", forced="no_plans")}
    buys = ("pm", "pos", "rpm", "rpos", "risk", "late", "dec", "chg", "unsent", "spos",
            "sexp", "jexp", "lock", "auto", "both")
    records |= {b: record(b, "BUY", plans=[plan()], pid="plan-1") for b in buys}
    entries = [entry("pass", r) for r in ("f", "a", "x", "c", "gone", "nf", "nn")]
    # decide.py writes checked_at None when the clock fails (no `at`): the record's time
    # counts, and a journal_locked's proposal_checked_at
    records["norec"] = {"run_id": "norec", "checked_at": ny("10:01").isoformat()}
    entries += [{"status": "pass", "run_id": "norec", "symbol": "AAA", "checked_at": None}]
    entries += [
        entry("no_order", "pm", stage="size",
              reason="price moved: ask 100.5 is above entry 100.00 + slippage allowance 0.10"),
        entry("no_order", "pos", stage="risk", reason="already 1 open position(s) (max 1)"),
        entry("refused_after_approval", "rpm", reason="re-check failed at size: price moved: "
              "ask 100.3 is above entry 100.00 + slippage allowance 0.10"),
        entry("refused_after_approval", "rpos",
              reason="re-check failed at risk: already 1 open position(s) (max 1)"),
        entry("no_order", "risk", stage="risk", reason="daily loss limit reached"),
        entry("declined", "late", reason="not approved"),
        {"status": "run_day_approval_timeout", "run_id": "late", "at": ny("10:06").isoformat()},
        entry("declined", "dec", reason="not approved"),
        entry("changed_after_approval", "chg"),
        entry("approved_not_sent", "unsent", client_order_id="ta-x"),
        # pipeline.send's refusal and the journal's expiry: an order event, no run_id
        entry("approved_not_sent", "spos", client_order_id="ta-spos"),
        {"status": "expired", "client_order_id": "ta-spos", "at": ny("10:03").isoformat(),
         "filled_qty": 0, "reason": "not sent: the risk re-check at sending blocked it: "
                                    "already 1 open position(s) (max 1)"},
        entry("approved_not_sent", "sexp", client_order_id="ta-sexp"),
        {"status": "expired", "client_order_id": "ta-sexp", "at": ny("10:03").isoformat(),
         "filled_qty": 0, "reason": "not sent: its plan expired before it was sent"},
        entry("approved_not_sent", "jexp", client_order_id="ta-jexp"),
        {"status": "expired", "client_order_id": "ta-jexp", "at": ny("10:09").isoformat(),
         "filled_qty": 0, "reason": "plan expired before the order was sent"},
        {"status": "journal_locked", "run_id": "lock", "symbol": "AAA", "checked_at": None,
         "proposal_checked_at": ny("10:01").isoformat(),
         "reason": "journal unavailable after a yes, ..."},
        entry("declined", "auto", reason="not approved", approval_mode="auto_paper"),
        entry("no_order", "both", stage="risk",
              reason="already 1 open position(s) (max 1); max trades per day"),
        entry("skipped", "s")]
    rows = {r["run_id"]: r for r in fn.decisions(entries, records)}
    assert {k: rows[k]["why"] for k in ("f", "a", "x", "c", "norec", "gone", "nf",
                                        "nn")} == {
        "f": "forced: fatal_bear", "a": "forced: analyst_failed",
        "x": "every plan extended (tools)", "c": "chosen PASS with a plan to buy",
        # no technical run in the record: its empty ledger is not the tools' verdict
        "norec": "chosen PASS (no finished technical run recorded)",
        "gone": "chosen PASS (no record)",
        "nf": "no plan (tools)", "nn": "no plan (tools)"}
    assert {k: rows[k]["why"] for k in buys} == {
        "pm": "no order: price moved", "pos": "no order: the one-position limit",
        "rpm": "refused at the re-check: price moved",
        "rpos": "refused at the re-check: the one-position limit",
        "risk": "no order (risk): daily loss limit reached", "late": "timed out",
        "dec": "declined", "chg": "changed after approval",
        "unsent": "approved, never sent",
        "spos": "refused at send: the one-position limit",
        "sexp": "refused at send: its plan expired before it was sent",
        "jexp": "expired unsent: plan expired before the order was sent",
        "lock": "the journal unavailable at the approval (journal_locked)",
        "auto": "refused by auto_paper",
        "both": "no order: the one-position limit (and other reasons)"}
    assert rows["norec"]["day"] == TUE and rows["lock"]["day"] == TUE
    assert "s" not in rows


def test_price_moved_in_dollars_r_and_seconds():
    records = {r: record(r, "BUY", plans=[plan(as_of=ny("10:00"))], pid="plan-1")
               for r in ("a", "b", "c")}
    entries = [
        entry("no_order", "a", when=ny("10:00", 40), stage="size",
              reason="price moved: ask 100.70 is above entry 100.00 + slippage allowance 0.10"),
        # the proposal's checked_at (10:00:20); the re-check's own time is recheck_at
        entry("refused_after_approval", "b", when=ny("10:00", 20),
              recheck_at=ny("10:01", 30).isoformat(),
              reason="re-check failed at size: price moved: ask 100.14 is above entry 100.00 "
                     "+ slippage allowance 0.10"),
        entry("no_order", "c", when=ny("10:00", 50), stage="size", reason="price moved")]
    pm = fn.price_moved(fn.decisions(entries, records))
    assert (pm["count"], pm["buys"], pm["share_of_buys"], pm["unparsed"]) == \
        (3, 3, D("1.0000"), 1)
    a, b, _c = pm["events"]
    assert (a["move"], a["past_allowance"], a["move_r"], a["decision_s"]) == \
        (D("0.70"), D("0.60"), D("0.5000"), 40)  # 0.70 / 1.40
    assert (b["move"], b["move_r"], b["decision_s"]) == (D("0.14"), D("0.1000"), 90)
    assert pm["move_median"] == D("0.4200") and pm["decision_s_median"] == D("50.0")
    assert fn.moved("price moved: ask 22.5 is above entry 22.41 + slippage allowance 0.03") \
        == {"ask": D("22.5"), "entry": D("22.41"), "allowance": D("0.03")}
    assert fn.moved("daily loss") is None


def test_the_one_position_limit_and_its_days():
    records = {r: record(r, "BUY", plans=[plan()], pid="plan-1") for r in "abcd"}
    entries = [entry("no_order", "a", stage="risk", reason="already 1 open position(s)"),
               entry("approved_not_sent", "d", "DDD", client_order_id="ta-d"),
               {"status": "expired", "client_order_id": "ta-d", "filled_qty": 0,
                "at": ny("10:03").isoformat(), "reason": "not sent: the risk re-check at "
                "sending blocked it: already 1 open position(s) (max 1)"},
               # the reconciler's block text is not the one-position limit
               entry("no_order", "e", "EEE", stage="risk",
                     reason="reconcile block: an open position the journal cannot explain"),
               entry("refused_after_approval", "b", "BBB",
                     reason="re-check failed at risk: already 1 open position(s) (max 1)"),
               entry("no_order", "c", "CCC", when=ny("10:00", day=date(2026, 12, 30)),
                     stage="risk", reason="max trades per day")]
    cands = {(TUE, "AAA"), (TUE, "BBB"), (TUE, "DDD"), (date(2026, 12, 30), "CCC")}
    op = fn.one_position(fn.decisions(entries, records), cands)
    assert (op["count"], op["buys"], op["days"], op["candidates_those_days"]) == \
        (3, 5, [TUE], 3)


def copy_with_a_trade(tmp_path):
    t = trade(DAY, fill="100.02", exits=[("10", "102.00", "target")], pnl="19.80",
              entry="100.00", stop="98.00", target="102.00")
    rid = t[0]["run_id"]
    entries = [scan(ny("09:55"), ["NVDA", "AMD", "TSLA"], 47, {"gap": 47}, {"gap": 47}),
               {"status": "run_day_cap", "reason": "decision cap reached (10 today)",
                "at": ny("11:00", day=date(2026, 12, 30)).isoformat()},
               scan(ny("10:00", day=date(2026, 12, 30)), ["CAP"], 1),
               {"status": "skipped", "run_id": "s", "symbol": "TSLA",
                "checked_at": ny("09:56").isoformat(), "reason": "listing"},
               entry("pass", "p", "AMD", forced_pass="fatal_bear"), *t]
    records = [{"run_id": rid, "exit_plans": [plan()],
                "trader": {"action": "BUY", "plan_id": "plan-1", "forced_pass": None}},
               {"run_id": "p", "exit_plans": [], "analysts": FINISHED,
                "trader": {"action": "PASS",
                                                            "forced_pass": "fatal_bear"}}]
    return write_copy(tmp_path / "copy", entries, records)


def test_the_steps_from_scan_to_close(tmp_path):
    src = load(copy_with_a_trade(tmp_path))
    rep = fn.report(src.entries, src.records, build(src, load_fees(EXAMPLE)[0]), LIMITS)
    steps = {s["step"]: s for s in rep["steps"]}
    assert [s["n"] for s in rep["steps"]] == [52, 4, 2, 1, 1, 1, 1]  # 47 + 3, 1 + 1
    assert steps["candidates (day, symbol)"]["lost"] == {
        "skipped: SEC reporting check (#170)": 1,
        "the decision or token cap bound that day": 1}
    assert steps["decisions"]["lost"] == {"no plan (tools)": 1}  # fatal_bear, empty ledger
    assert steps["BUY"]["lost"] == {} and steps["closed"]["lost"] == {}
    assert rep["decided_not_scanned"] == 0


def test_the_command_end_to_end(tmp_path, capsys):
    path = copy_with_a_trade(tmp_path)
    out = tmp_path / "out" / "funnel.json"
    assert fn.main(["--journal", str(path), "--config", str(EXAMPLE), "--json",
                    str(out)]) == 0
    text = capsys.readouterr().out
    assert "The funnel over 2 cycle scans" in text and "closed" in text
    assert "\"Price moved\" refusals: 0 of 1 BUYs" in text
    assert out.is_file()


def test_the_command_never_writes_under_journal(tmp_path, capsys):
    from evals.source import LIVE_JOURNAL_DIR
    path = write_copy(tmp_path / "copy", [])
    assert fn.main(["--journal", str(path), "--config", str(EXAMPLE), "--json",
                    str(LIVE_JOURNAL_DIR / "funnel.json")]) == 2
    assert "never writes under" in capsys.readouterr().err
    assert not (LIVE_JOURNAL_DIR / "funnel.json").exists()


def test_a_token_capped_day_is_a_capped_day():
    wed, thu, fri = date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 4)
    entries = [
        {"status": "run_day_end", "at": ny("12:00").isoformat(),
         "reason": "token cap: 1200 tokens left, fewer than one call needs"},
        {"status": "run_day_cap", "at": ny("12:00", day=wed).isoformat(),
         "reason": "token cap: 9000 more would pass 600000 today"},
        {"status": "run_day_end", "at": ny("11:00", day=thu).isoformat(),
         "reason": "decision cap reached (10 today)"},
        {"status": "run_day_end", "at": ny("11:00", day=fri).isoformat(),
         "reason": "daily budget lock timed out"}]  # not a cap
    capped, _ = fn.day_reasons(entries)
    assert capped == {TUE, wed, thu}


def test_sent_orders_that_never_filled_or_are_still_pending():
    from evals.trades import Ledger
    records = {r: record(r, "BUY", plans=[plan()], pid="plan-1") for r in ("n", "p", "o")}
    entries = []
    for r in ("n", "p", "o"):
        entries += [entry("approved_not_sent", r, client_order_id=f"ta-{r}"),
                    {"status": "submitting", "client_order_id": f"ta-{r}",
                     "at": ny("10:02").isoformat()}]
    ledger = Ledger()
    ledger.unfilled.append({"run_id": "n", "filled_qty": 0})  # released, a zero fill
    ledger.open += [{"run_id": "p", "filled_qty": 0},  # sent, no fill yet as of the copy
                    {"run_id": "o", "filled_qty": 5}]  # filled, not closed
    steps = {s["step"]: s for s in fn.report(entries, records, ledger, LIMITS)["steps"]}
    assert (steps["sent"]["n"], steps["filled"]["n"], steps["closed"]["n"]) == (3, 1, 0)
    assert steps["sent"]["lost"] == {"no fill (released or expired)": 1,
                                     "pending as of the copy": 1}
    assert steps["filled"]["lost"] == {"still open": 1}


def test_a_price_moved_buy_without_a_record_still_counts():
    entries = [entry("no_order", "a", stage="size",
                     reason="price moved: ask 100.70 is above entry 100.00 + slippage "
                            "allowance 0.10")]
    pm = fn.price_moved(fn.decisions(entries, {}))
    (ev,) = pm["events"]
    assert pm["count"] == 1 and ev["move"] == D("0.70")
    assert ev["move_r"] is None and ev["decision_s"] is None
