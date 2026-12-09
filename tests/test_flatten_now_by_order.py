"""#265: `python -m pipeline.flatten --now` (the reconciler's today_only mode) matches the broker
to today's journal BY ORDER, as run_day's start-of-day check does (#257), never by symbol. An
earlier day's leftover in a symbol also traded today is blocked and alerted, and nothing in
that symbol is closed or cancelled. Against the simulated Alpaca PAPER account of
tests/test_reconcile.py. No network."""
from __future__ import annotations

import itertools
from datetime import timedelta

import pytest

import pipeline.flatten as fl
import pipeline.reconcile as rc
import tools.config as tc
from journal.log import Journal
from tests.test_flatten_job import T0, Faulty, holding
from tests.test_reconcile import (
    LIMITS,
    Clock,
    Sim,
    blocks,
    keys,  # noqa: F401  (autouse: sentinel Alpaca keys)
    sent,
    stray,
)
from tools.broker import AlpacaPaperBroker

CLOSE_SPY = ("DELETE", "/v2/positions/SPY")


@pytest.fixture
def acct(tmp_path, monkeypatch):
    """Tuesday 11:00 ET, run_day not running: the simulated account, its faults, the journal
    and the clock."""
    monkeypatch.setattr(tc, "load_limits", lambda path=None: LIMITS)
    monkeypatch.setattr(fl, "CONFIRM_WAIT_S", 0.0)
    sim = Sim()
    faulty = Faulty(sim)
    broker = AlpacaPaperBroker(LIMITS, opener=faulty)
    broker.verify_paper_account()
    return sim, faulty, broker, Journal(tmp_path / "decisions.jsonl"), Clock(
        T0.replace(hour=11))


def now(acct, tmp_path):
    sim, faulty, broker, j, clock = acct
    return fl.main(["--now"], broker=broker, journal=j, clock=clock,
                   state_dir=tmp_path / "state", sleep=clock.step)


def spy_writes(sim):
    """Every cancel or close sent at the broker that touches SPY."""
    spy_ids = {o["id"] for o in sim._all_orders() if o["symbol"] == "SPY"}
    return [w for w in sim.writes if w == CLOSE_SPY or w[1].rsplit("/", 1)[-1] in spy_ids]


# ================= an earlier day's leftover beside today's trade =================

def test_now_never_closes_a_symbol_holding_an_earlier_days_shares_beside_todays(
        acct, tmp_path, capsys):
    sim, faulty, broker, j, clock = acct
    holding(sim, j, clock)  # today's SPY: 1 share, its legs working
    sim.positions["SPY"] += 5  # an earlier day's 5 SPY shares, unknown to the journal
    assert now(acct, tmp_path) == fl.NOT_FLAT
    assert spy_writes(sim) == [] and sim.positions == {"SPY": 6}
    got = {b["key"]: b for b in blocks(j)}
    b = got["not-today-position:SPY"]
    assert b["kind"] == "orphan" and "(6 shares)" in b["reason"]
    assert "explain only 1 of them" in b["reason"] and "not closed automatically" in b["reason"]
    out = capsys.readouterr().out
    assert "left alone" in out and "SPY position (6 shares)" in out


def test_now_never_cancels_an_earlier_days_working_entry_in_a_symbol_traded_today(
        acct, tmp_path):
    sim, faulty, broker, j, clock = acct
    holding(sim, j, clock)
    old = sim.add_entry("yesterdays-spy", symbol="SPY")  # working, not from today's journal
    assert now(acct, tmp_path) == fl.NOT_FLAT
    assert spy_writes(sim) == [] and old["status"] == "new"
    assert f"not-today-order:{old['id']}" in {b["key"] for b in blocks(j)}


def test_now_never_touches_an_earlier_days_filled_bracket_in_a_symbol_traded_today(
        acct, tmp_path):
    sim, faulty, broker, j, clock = acct
    holding(sim, j, clock)
    sim.add_entry("yesterdays-spy", symbol="SPY")
    sim.fill("yesterdays-spy")  # its share, and its take-profit leg listed
    leg = sim.leg("yesterdays-spy", "limit")
    assert now(acct, tmp_path) == fl.NOT_FLAT
    assert spy_writes(sim) == [] and sim.positions == {"SPY": 2}
    assert {f"not-today-order:{leg['id']}", "not-today-position:SPY"} <= {
        b["key"] for b in blocks(j)}


def test_a_position_larger_than_todays_fills_is_left_alone_in_full(acct, tmp_path):
    """Today's entry of 10 filled 4 (still working): 4 shares are explained, not 6."""
    sim, faulty, broker, j, clock = acct
    holding(sim, j, clock, qty=10, filled=4)
    sim.positions["SPY"] += 2
    assert now(acct, tmp_path) == fl.NOT_FLAT
    assert spy_writes(sim) == []
    (b,) = [b for b in blocks(j) if b["key"] == "not-today-position:SPY"]
    assert "explain only 4 of them" in b["reason"]


def test_a_stray_close_type_order_in_a_symbol_traded_today_is_blocked_not_cancelled(
        acct, tmp_path):
    """Before #265, a market sell in a symbol with an open trade of today's passed for our own
    close and was skipped without a word."""
    sim, faulty, broker, j, clock = acct
    holding(sim, j, clock)
    sim.extra_open.append(stray(symbol="SPY", side="sell", type="market",
                                order_class="simple", id="by-hand-1"))
    assert now(acct, tmp_path) == fl.NOT_FLAT
    assert spy_writes(sim) == [] and ("DELETE", "/v2/orders/by-hand-1") not in sim.writes
    assert "not-today-order:by-hand-1" in {b["key"] for b in blocks(j)}


def test_a_close_another_process_placed_holds_its_symbol(acct, tmp_path):
    """A close still working from an earlier run (run_day's flat-by, say) has an Alpaca-made
    id nothing records: --now cannot tell it is today's, so it holds the symbol (fail
    closed). Nothing is sent again."""
    sim, faulty, broker, j, clock = acct
    holding(sim, j, clock)
    sim.close_fills = False
    status, reply = sim._close("SPY")  # another process cancelled the legs and closed
    assert status == 403  # the legs still hold the shares: cancel them first, as flatten does
    for g in sim.entries[next(iter(sim.entries))]["legs"]:
        g["status"] = "canceled"
    status, reply = sim._close("SPY")
    assert status == 200
    writes = len(sim.writes)
    assert now(acct, tmp_path) == fl.NOT_FLAT
    assert sim.writes[writes:] == []
    assert f"not-today-order:{reply['id']}" in {b["key"] for b in blocks(j)}


def test_check_does_not_offer_to_flatten_a_mixed_symbol(acct, capsys):
    sim, faulty, broker, j, clock = acct
    holding(sim, j, clock)
    sim.positions["SPY"] += 5
    before = j.path.read_bytes()
    assert fl.main(["--check"], broker=broker, journal=j, clock=clock) == 0
    out = capsys.readouterr().out
    assert "flatten SPY" not in out and "block new entries" in out
    assert sim.writes == [] and j.path.read_bytes() == before


# ================= what is still flattened =================

def test_now_flattens_todays_symbol_and_leaves_only_the_mixed_one(acct, tmp_path):
    sim, faulty, broker, j, clock = acct
    holding(sim, j, clock)  # SPY: today's only
    cid = sent(j, symbol="AAPL", at=clock.t - timedelta(minutes=20))
    sim.add_entry(cid, symbol="AAPL")
    sim.fill(cid)
    sim.positions["AAPL"] += 3  # an earlier day's 3 AAPL beside today's 1
    assert now(acct, tmp_path) == fl.NOT_FLAT
    assert "SPY" not in sim.positions  # today's alone: flattened as before
    assert sim.positions == {"AAPL": 4}
    assert ("DELETE", "/v2/positions/AAPL") not in sim.writes


def test_todays_own_close_that_has_not_filled_is_still_today_s(acct, tmp_path, capsys):
    """The close --now placed itself is known by its id on the next pass: SPY stays today's,
    so it keeps trying and says MANUAL ACTION NEEDED, never "left alone"."""
    sim, faulty, broker, j, clock = acct
    clock.t = T0.replace(hour=15, minute=59)
    holding(sim, j, clock)
    sim.close_fills = False
    assert now(acct, tmp_path) == fl.NOT_FLAT
    assert sim.writes.count(CLOSE_SPY) == 1
    assert not any(b["key"].startswith("not-today") for b in blocks(j))
    assert "MANUAL ACTION NEEDED" in capsys.readouterr().out


# ================= fail closed =================

def test_a_failed_lookup_of_todays_order_acts_on_nothing(acct):
    sim, faulty, broker, j, clock = acct
    holding(sim, j, clock)
    faulty.add("GET", "/v2/orders:by_client_order_id", "500")
    r = rc.Reconciler(j, broker, clock=clock, limits=LIMITS, flat_now=True, today_only=True,
                      alert=lambda m: None, sleep=lambda s: None,
                      monotonic=itertools.count().__next__)
    report = r.pass_once()
    assert report["complete"] is False
    assert "SPY" in r.earlier_day and sim.writes == []


def test_reconcile_once_never_flattens_a_mixed_symbol_outside_the_flat_by(acct):
    """pipeline.reconcile --once (today_only, not the flat-by): today's 1 share and an
    earlier day's 5 read as an unprotected position, and are blocked, never flattened."""
    sim, faulty, broker, j, clock = acct
    holding(sim, j, clock)
    sim.positions["SPY"] += 5
    r = rc.Reconciler(j, broker, clock=clock, limits=LIMITS, today_only=True,
                      alert=lambda m: None, sleep=lambda s: None,
                      monotonic=itertools.count().__next__)
    r.pass_once()
    assert spy_writes(sim) == [] and "SPY" in r.earlier_day
    assert "not-today-position:SPY" in {b["key"] for b in blocks(j)}


def test_run_day_itself_still_acts_by_its_own_start_check(acct):
    """Without today_only (run_day's reconciler, after its start-of-day check) nothing
    changes: today's position is flattened at the flat-by as before."""
    sim, faulty, broker, j, clock = acct
    clock.t = T0.replace(hour=15, minute=55)
    holding(sim, j, clock)
    r = rc.Reconciler(j, broker, clock=clock, limits=LIMITS, alert=lambda m: None,
                      sleep=lambda s: None, monotonic=itertools.count().__next__)
    r.pass_once()
    assert sim.positions == {}
