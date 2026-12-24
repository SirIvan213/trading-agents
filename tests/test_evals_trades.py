"""The trade ledger, evals.trades (#334 section 1, Phase 6 PR 1). Synthetic journal copies;
the network is blocked (tests/conftest.py)."""
from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal

import pytest

import evals.costs as costs
import evals.source as source
import evals.trades as tr
from evals.costs import FeeSchedule, SecRate, TafRate, load_fees, parse_fees
from evals.source import EvalsError, load, read_entries
from tests.evals_helpers import DAY, approved, record, run_id, trade, write_copy

EXAMPLE = costs.CONFIG_DIR / costs.EXAMPLE_NAME
NO_FEES = FeeSchedule("test", (SecRate(date(2000, 1, 1), Decimal(0)),),
                      (TafRate(date(2000, 1, 1), Decimal(0), Decimal(0)),))


def fees() -> FeeSchedule:
    return load_fees(EXAMPLE)[0]


def ledger_of(tmp_path, entries, records=(), schedule=None):
    path = write_copy(tmp_path / "copy", entries, list(records))
    return tr.build(load(path), schedule or fees())


# ---- one closed trade ----------------------------------------------------------------

def test_a_target_trade_scores_r_slippage_and_fees(tmp_path):
    # entry 100.00, stop 98.00: 2.00 a share, 10 shares = 20.00 planned risk
    t = trade(DAY, fill="100.04", exits=[("10", "102.00", "target")], pnl="19.60")
    rid = t[0]["run_id"]
    (row,) = ledger_of(tmp_path, t, [record(rid)]).closed
    assert row["risk_per_share"] == Decimal("2.00") and row["planned_risk"] == Decimal("20.00")
    assert row["r_gross"] == Decimal("0.9800")
    # sells 10 x 102.00 = 1020.00: SEC 20.60/million -> 0.021 -> 0.03; TAF 0.00195 -> 0.01
    assert row["fees"] == Decimal("0.04") and row["net_pnl"] == Decimal("19.56")
    assert row["r_net"] == Decimal("0.9780")
    assert row["entry_slippage"] == Decimal("0.04")
    assert row["entry_slippage_vs_allowance"] == Decimal("0.4000")  # of the 0.10 allowance
    assert row["limit_price"] == Decimal("100.10")
    assert row["net_vs_max_loss"] == Decimal("0.9314") and row["beyond_max_loss"] is False
    assert row["stop_slippage"] is None and row["closed_by"] == "target"
    assert row["approved_by"] == "auto_paper" and row["day"] == date(2026, 12, 29)
    assert (row["setup"], row["chosen_multiple"], row["suggested_multiple"]) == \
        ("orb", Decimal("1.00"), Decimal("1.5"))
    assert row["extended"] is False and row["atr_5m_provisional"] is True
    assert row["minutes_after_open"] == 30
    # (1000 + 100 + 50 + 25) per call, three calls (analyst, debate turn, trader)
    assert row["tokens"] == 3 * 1175
    assert row["notes"] == ""


def test_a_stopped_trade_measures_stop_slippage_and_flags_a_loss_beyond_max_loss(tmp_path):
    # stopped at 97.50, half a dollar under the 98.00 stop: -25.00 against a 21.00 max_loss
    t = trade(DAY, fill="100.00", exits=[("10", "97.50", "stop")], pnl="-25.00",
              closed_by="stop", by="ivan")
    (row,) = ledger_of(tmp_path, t).closed
    assert row["stop_slippage"] == Decimal("0.5000")
    assert row["r_gross"] == Decimal("-1.2500")
    assert row["net_pnl"] < Decimal("-25.00") and row["beyond_max_loss"] is True
    assert row["approved_by"] == "ivan"
    assert row["notes"] == "no decision record" and row["setup"] is None


def test_split_exits_pay_fees_per_sell_and_the_stop_leg_alone_counts_for_stop_slippage(
        tmp_path):
    t = trade(DAY, fill="100.00", exits=[("4", "102.00", "target"), ("6", "97.90", "stop")],
              pnl="-4.60", closed_by="stop")
    (row,) = ledger_of(tmp_path, t).closed
    # each sell rounds its own fees up. SEC: 408.00 -> 0.0084 -> 0.01, 587.40 -> 0.0121 ->
    # 0.02; TAF: 0.01 + 0.01
    assert row["fees"] == Decimal("0.05")
    assert row["stop_slippage"] == Decimal("0.1000")


def test_without_exits_fees_are_estimated_from_the_realized_pnl(tmp_path):
    t = trade(DAY, fill="100.00", exits=None, pnl="20.00")
    (row,) = ledger_of(tmp_path, t).closed
    assert row["fees"] == Decimal("0.04")  # one sell of 10 at 102.00
    assert "estimated from the realized P&L" in row["notes"]


def test_without_fees_r_net_equals_r_gross(tmp_path):
    t = trade(DAY, exits=[("10", "102.00", "target")], pnl="19.80")
    (row,) = ledger_of(tmp_path, t, schedule=NO_FEES).closed
    assert row["fees"] == 0 and row["r_net"] == row["r_gross"] == Decimal("0.9900")


def test_a_zero_width_stop_gives_no_r(tmp_path):
    t = trade(DAY, exits=[("10", "100.00", "flatten")], pnl="0.00", stop="100.00")
    (row,) = ledger_of(tmp_path, t).closed
    assert row["r_gross"] is None and row["r_net"] is None and "R not computed" in row["notes"]


def test_trades_are_listed_in_close_order(tmp_path):
    first = trade(DAY, exits=[("10", "102", "target")], pnl="20.00", symbol="AAA")
    second = trade(DAY + timedelta(minutes=1), exits=[("10", "102", "target")], pnl="20.00",
                   symbol="BBB")
    first[-1]["at"] = (DAY + timedelta(hours=3)).isoformat()  # closes after BBB
    rows = ledger_of(tmp_path, first + second).closed
    assert [r["symbol"] for r in rows] == ["BBB", "AAA"]


# ---- the other orders and the tickets not taken ----------------------------------------

def test_open_unfilled_and_not_taken_are_listed_apart(tmp_path):
    sent = approved(DAY, symbol="OPEN")
    sent_ev = {"status": "submitting", "client_order_id": sent["client_order_id"],
               "at": (DAY + timedelta(seconds=1)).isoformat()}
    gone = approved(DAY, symbol="GONE")
    gone_ev = [{"status": "submitting", "client_order_id": gone["client_order_id"],
                "at": (DAY + timedelta(seconds=1)).isoformat()},
               {"status": "submitted", "client_order_id": gone["client_order_id"],
                "at": (DAY + timedelta(seconds=2)).isoformat()},
               {"status": "expired", "client_order_id": gone["client_order_id"],
                "at": (DAY + timedelta(hours=6)).isoformat(), "filled_qty": 0}]
    asked = approved(DAY, symbol="MSTR") | {"status": "declined", "reason": "not approved"}
    timeout = {"status": "run_day_approval_timeout", "run_id": asked["run_id"],
               "symbol": "MSTR", "at": DAY.isoformat()}
    said_no = approved(DAY, symbol="NO") | {"status": "declined", "reason": "not approved"}
    auto = approved(DAY, symbol="AUTO") | {"status": "declined",
                                           "reason": "auto approval refused: x",
                                           "approval_mode": "auto_paper"}
    led = ledger_of(tmp_path, [sent, sent_ev, gone, *gone_ev, asked, timeout, said_no, auto],
                    [record(asked["run_id"])])
    assert [r["symbol"] for r in led.open] == ["OPEN"]
    assert [r["symbol"] for r in led.unfilled] == ["GONE"]
    kinds = {r["symbol"]: r["kind"] for r in led.not_taken}
    assert kinds == {"MSTR": "timed_out", "NO": "declined", "AUTO": "auto_refused"}
    mstr = next(r for r in led.not_taken if r["symbol"] == "MSTR")
    assert mstr["plan_entry"] == Decimal("100.00") and mstr["risk_per_share"] == Decimal("2.00")
    assert mstr["setup"] == "orb" and mstr["tokens"] == 3525


def test_counts_split_by_approver(tmp_path):
    rows = (trade(DAY, exits=[("10", "102", "target")], pnl="20.00", by="ivan")
            + trade(DAY, exits=[("10", "97", "stop")], pnl="-30.00", closed_by="stop")
            + trade(DAY, exits=[("10", "101", "flatten")], pnl="10.00"))
    c = tr.counts(ledger_of(tmp_path, rows))
    assert c["all"]["closed"] == 3 and c["all"]["wins"] == 2
    assert c["ivan"]["closed"] == 1 and c["auto_paper"]["closed"] == 2
    assert c["auto_paper"]["beyond_max_loss"] == 1
    assert c["all"]["net_pnl"] == c["ivan"]["net_pnl"] + c["auto_paper"]["net_pnl"]


def test_an_invalid_order_history_is_refused(tmp_path):
    t = trade(DAY, exits=[("10", "102", "target")], pnl="not a number")
    with pytest.raises(EvalsError, match="order history is invalid"):
        ledger_of(tmp_path, t)


# ---- reading the copy ----------------------------------------------------------------

def test_a_cut_off_last_line_is_left_out_with_a_note(tmp_path):
    path = write_copy(tmp_path, trade(DAY, exits=[("10", "102", "target")], pnl="20.00"))
    path.write_text(path.read_text(encoding="utf-8") + '{"status": "pa', encoding="utf-8")
    entries, notes = read_entries(path)
    assert len(entries) == 5 and "cut off" in notes[0]


def test_a_malformed_line_in_the_middle_is_an_error(tmp_path):
    path = tmp_path / "decisions.jsonl"
    path.write_text('{"status": "pass"}\nnot json\n{"status": "pass"}\n', encoding="utf-8")
    with pytest.raises(EvalsError, match="line 2"):
        read_entries(path)


@pytest.fixture
def live(tmp_path, monkeypatch):
    """A stand-in for the repo's journal/ and config/ (never the real ones)."""
    j, c = tmp_path / "live" / "journal", tmp_path / "live" / "config"
    j.mkdir(parents=True)
    c.mkdir()
    monkeypatch.setattr(source, "LIVE_JOURNAL_DIR", j)
    monkeypatch.setattr(source, "CONFIG_DIR", c)
    return j, c


def test_the_live_journal_is_refused_and_nothing_is_written_under_it(tmp_path, live):
    journal_dir, config_dir = live
    write_copy(journal_dir, [])
    with pytest.raises(EvalsError, match="live journal"):
        read_entries(journal_dir / "decisions.jsonl")
    path = write_copy(tmp_path / "copy", [])
    with pytest.raises(EvalsError, match="live journal"):
        load(path, journal_dir / "records")
    for target in (journal_dir / "evals-out.json", config_dir / "evals-out.json"):
        code = tr.main(["--journal", str(path), "--config", str(EXAMPLE),
                        "--json", str(target)])
        assert code == 2 and not target.exists()


def test_a_journal_with_its_lock_file_beside_it_is_refused(tmp_path):
    path = write_copy(tmp_path, [])
    (tmp_path / "decisions.jsonl.lock").write_text("", encoding="utf-8")
    with pytest.raises(EvalsError, match="lock file"):
        read_entries(path)


def test_a_report_never_overwrites_its_input(tmp_path, capsys):
    path = write_copy(tmp_path, [])
    before = path.read_text(encoding="utf-8")
    for target in (path, tmp_path / "records" / "x.csv"):
        assert tr.main(["--journal", str(path), "--config", str(EXAMPLE),
                        "--csv", str(target)]) == 2
    assert path.read_text(encoding="utf-8") == before
    assert "overwrite an input" in capsys.readouterr().err


def test_a_missing_records_folder_is_a_note(tmp_path):
    path = write_copy(tmp_path, trade(DAY, exits=[("10", "102", "target")], pnl="20.00"))
    src = load(path)
    assert src.records == {} and "no records folder" in src.notes[0]


def test_an_unreadable_record_is_a_note_not_an_error(tmp_path):
    t = trade(DAY, exits=[("10", "102", "target")], pnl="20.00")
    path = write_copy(tmp_path, t)
    (tmp_path / "records" / "2026-12-29").mkdir(parents=True)
    (tmp_path / "records" / "2026-12-29" / "x.json").write_text("{", encoding="utf-8")
    src = load(path)
    assert src.records == {} and "cannot be read" in src.notes[0]


# ---- the fee schedule ----------------------------------------------------------------

def test_the_example_config_holds_dated_sourced_rates():
    raw = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    for row in raw["fees"]["sec_section31"] + raw["fees"]["finra_taf"]:
        assert row["from"] and row["source"]
    f = fees()
    assert f.sell_fees(date(2026, 3, 1), Decimal(100), Decimal(50)) == Decimal("0.02")  # TAF
    assert f.sell_fees(date(2026, 12, 29), Decimal(100), Decimal(50)) == Decimal("0.13")


def test_the_taf_is_capped_per_trade():
    f = fees()
    huge = f.sell_fees(date(2026, 12, 29), Decimal(1_000_000), Decimal("0.01"))
    assert huge == Decimal("0.21") + Decimal("9.79")


def test_a_day_before_every_rate_is_an_error():
    with pytest.raises(EvalsError, match="no SEC"):
        fees().sell_fees(date(2020, 1, 1), Decimal(1), Decimal(1))


@pytest.mark.parametrize("bad", [{}, {"fees": {}}, {"fees": {"sec_section31": [],
                                                              "finra_taf": []}},
                                 {"fees": {"sec_section31": [{"from": "x", "per_million": 1}],
                                           "finra_taf": [{"from": "2026-01-01",
                                                          "per_share": 1,
                                                          "max_per_trade": 1}]}},
                                 {"fees": {"sec_section31": [{"from": "2026-01-01",
                                                              "per_million": -1}],
                                           "finra_taf": [{"from": "2026-01-01",
                                                          "per_share": 1,
                                                          "max_per_trade": 1}]}}])
def test_an_incomplete_fee_config_is_refused(bad):
    with pytest.raises(EvalsError):
        parse_fees(bad)


def test_without_a_local_config_the_example_is_used_and_said(tmp_path, monkeypatch):
    # tests/config_guard.py points CONFIG_DIR at a folder with the examples only
    assert costs.config_path()[0].name == costs.EXAMPLE_NAME
    monkeypatch.setattr(costs, "CONFIG_DIR", tmp_path)
    (tmp_path / costs.EXAMPLE_NAME).write_text(EXAMPLE.read_text(encoding="utf-8"),
                                               encoding="utf-8")
    _, note = load_fees()
    assert "evals.example.json" in note and "as of 2026-12-23" in note


# ---- the command ---------------------------------------------------------------------

def test_the_command_prints_and_writes_json_and_csv(tmp_path, capsys):
    t = trade(DAY, exits=[("10", "102.00", "target")], pnl="19.60")
    path = write_copy(tmp_path / "copy", t, [record(t[0]["run_id"])])
    out = tmp_path / "out"
    code = tr.main(["--journal", str(path), "--config", str(EXAMPLE),
                    "--json", str(out / "t.json"), "--csv", str(out / "t.csv")])
    assert code == 0
    text = capsys.readouterr().out
    assert "NVDA" in text and "auto_paper: 1 closed, 1 won" in text
    data = json.loads((out / "t.json").read_text(encoding="utf-8"))
    assert data["closed"][0]["r_net"] == "0.9780" and data["counts"]["all"]["closed"] == 1
    csv_text = (out / "t.csv").read_text(encoding="utf-8").splitlines()
    assert csv_text[0].split(",") == tr.COLUMNS and len(csv_text) == 2


def test_the_command_refuses_a_missing_copy(tmp_path, capsys):
    assert tr.main(["--journal", str(tmp_path / "none.jsonl"),
                    "--config", str(EXAMPLE)]) == 2
    assert "no journal copy" in capsys.readouterr().err


def test_an_empty_journal_reports_nothing_closed(tmp_path, capsys):
    path = write_copy(tmp_path, [])
    assert tr.main(["--journal", str(path), "--config", str(EXAMPLE)]) == 0
    out = capsys.readouterr().out
    assert "(none)" in out and "all: 0 closed" in out


def test_a_local_config_wins_over_the_example(tmp_path, monkeypatch):
    monkeypatch.setattr(costs, "CONFIG_DIR", tmp_path)
    (tmp_path / costs.CONFIG_NAME).write_text(EXAMPLE.read_text(encoding="utf-8"),
                                              encoding="utf-8")
    assert load_fees()[1] is None


# ---- the reviewer's cases -------------------------------------------------------------

def test_tokens_count_each_call_once_by_the_cap_rule():
    # iterations summing to the top-level usage: counted once, not twice
    rec = record("r", usage=(1000, 100, 0, 0), iterations=[(600, 60, 0, 0), (400, 40, 0, 0)])
    assert tr.record_tokens(rec) == 3 * 1100
    # a declined fallback hop: the iterations carry more than the top-level usage
    rec = record("r", usage=(1000, 100, 0, 0),
                 iterations=[(900, 10, 0, 0), (1000, 100, 0, 0)])
    assert tr.record_tokens(rec) == 3 * (1900 + 110)
    # iterations under-reporting a kind: the top-level value wins for that kind
    rec = record("r", usage=(1000, 100, 0, 0), iterations=[(500, 200, 0, 0)])
    assert tr.record_tokens(rec) == 3 * (1000 + 200)
    assert tr.record_tokens(None) is None


def test_a_partial_fill_then_cancel_then_close(tmp_path):
    a = approved(DAY, qty=10)
    cid = a["client_order_id"]

    def ev(status, seconds, **f):
        return {"status": status, "client_order_id": cid,
                "at": (DAY + timedelta(seconds=seconds)).isoformat(), **f}
    entries = [a, ev("submitting", 1), ev("submitted", 2),
               ev("partially_filled", 3, filled_qty=4, avg_price="100.00"),
               ev("cancelled", 60, filled_qty=4),
               ev("closed", 600, closed_by="stop", realized_pnl="-12.00",
                  exits=[{"qty": "4", "avg": "97.00", "by": "stop",
                          "at": "2026-12-29T15:10:00Z"}])]
    (row,) = ledger_of(tmp_path, entries).closed
    assert row["filled_qty"] == 4 and row["planned_risk"] == Decimal("8.00")
    assert row["r_gross"] == Decimal("-1.5000")
    assert row["max_loss"] == Decimal("21.00") and row["max_loss_filled"] == Decimal("8.40")
    assert "partial fill: 4 of 10" in row["notes"]
    assert row["beyond_max_loss"] is False  # 12.00 against the order's 21.00 budget


def test_a_phase_4_entry_without_client_order_id_or_approved_by(tmp_path):
    t = trade(DAY, exits=[("10", "102", "target")], pnl="20.00")
    del t[0]["client_order_id"], t[0]["approved_by"]
    (row,) = ledger_of(tmp_path, t).closed
    assert row["approved_by"] == "ivan" and row["r_gross"] == Decimal("1.0000")


def test_a_malformed_exit_falls_back_to_the_estimate_and_says_so(tmp_path):
    t = trade(DAY, exits=[("10", "not a price", "stop")], pnl="-20.00", closed_by="stop")
    (row,) = ledger_of(tmp_path, t).closed
    assert "an exit fill is malformed" in row["notes"]
    assert "stop slippage unknown" in row["notes"] and row["stop_slippage"] is None
    assert row["fees"] is not None


def test_each_sell_pays_the_rate_of_its_own_fill_day(tmp_path):
    # the stop filled on 2026-04-03 (SEC rate 0.00), the close was recorded the next morning
    when = DAY.replace(year=2026, month=4, day=3)
    t = trade(when, exits=[("10", "102.00", "target")], pnl="20.00")
    t[-1]["exits"][0]["at"] = "2026-04-03T19:59:00Z"
    t[-1]["at"] = when.replace(day=6, hour=9).isoformat()
    (row,) = ledger_of(tmp_path, t).closed
    assert row["day"] == date(2026, 4, 3) and row["fees"] == Decimal("0.01")  # TAF only


def test_a_timeout_without_a_run_id_marks_nothing(tmp_path):
    said_no = approved(DAY, symbol="NO") | {"status": "declined", "reason": "not approved",
                                            "run_id": None}
    orphan = {"status": "run_day_approval_timeout", "run_id": None, "at": DAY.isoformat()}
    led = ledger_of(tmp_path, [said_no, orphan])
    assert [r["kind"] for r in led.not_taken] == ["declined"]


def test_an_unsent_approval_is_open_until_its_plan_expires(tmp_path):
    a = approved(DAY, symbol="WAIT")  # expires 5 minutes after DAY
    later = {"status": "pass", "run_id": run_id(), "symbol": "X",
             "checked_at": (DAY + timedelta(minutes=1)).isoformat()}
    led = ledger_of(tmp_path / "a", [a, later])
    assert [r["symbol"] for r in led.open] == ["WAIT"] and led.unfilled == []
    later["checked_at"] = (DAY + timedelta(minutes=10)).isoformat()
    led = ledger_of(tmp_path / "b", [a, later])
    assert [r["symbol"] for r in led.unfilled] == ["WAIT"] and led.open == []


def test_the_report_says_why_a_total_is_unknown(tmp_path, capsys):
    t = trade(DAY, exits=None, pnl="20.00")
    t[3]["avg_price"] = "100.00"
    path = write_copy(tmp_path, t)
    led = tr.build(load(path), fees())
    led.closed[0]["net_pnl"] = None  # as when fees are unknown
    assert "unknown (a trade's fees are unknown" in tr.render(led)
