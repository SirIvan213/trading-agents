"""#318: today_only (`pipeline.flatten --now`, `pipeline.reconcile --once/--check`) reads the
broker once more before holding and blocking, as #266 does for run_day's start-of-day check.

An entry of today's that fills between the lookup before the positions read and that read
makes the position look larger than today's orders explain. The second read sees the fill in
its first lookup: nothing is blocked, and --now flattens today's position. A real leftover is
found by every read and is always blocked; any finding a fill cannot cause is judged from the
first read with no re-read; a second read that fails blocks what the first found and acts on
nothing. Against the simulated Alpaca PAPER account of tests/test_reconcile.py. No network.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

import pipeline.flatten as fl
import pipeline.reconcile as rc
import tools.config as tc
from journal.log import Journal, JournalError
from tests.test_flatten_job import T0, Faulty
from tests.test_flatten_now_by_order import now, reconciler, spy_writes
from tests.test_reconcile import (
    LIMITS,
    Clock,
    Sim,
    blocks,
    keys,  # noqa: F401  (autouse: sentinel Alpaca keys)
    sent,
)
from tools.broker import AlpacaPaperBroker, BrokerError


@pytest.fixture
def acct(tmp_path, monkeypatch):
    """tests/test_flatten_now_by_order.py's account: Tuesday 11:00 ET, run_day not running."""
    monkeypatch.setattr(tc, "load_limits", lambda path=None: LIMITS)
    monkeypatch.setattr(fl, "CONFIRM_WAIT_S", 0.0)
    sim = Sim()
    faulty = Faulty(sim)
    broker = AlpacaPaperBroker(LIMITS, opener=faulty)
    broker.verify_paper_account()
    return sim, faulty, broker, Journal(tmp_path / "decisions.jsonl"), Clock(
        T0.replace(hour=11))


def todays_entry(acct, *, qty=1, symbol="SPY"):
    """An entry sent today, working, not filled yet."""
    sim, faulty, broker, j, clock = acct
    cid = sent(j, qty=qty, symbol=symbol, at=clock.t - timedelta(minutes=2))
    sim.add_entry(cid, qty=qty, symbol=symbol)
    return cid


def positions_read(acct, monkeypatch, before=None):
    """Count the positions reads; `before(k)` runs before read k (1-based)."""
    sim, faulty, broker, j, clock = acct
    real = broker.list_positions
    n = {"calls": 0}

    def counted():
        n["calls"] += 1
        if before is not None:
            before(n["calls"])
        return real()

    monkeypatch.setattr(broker, "list_positions", counted)
    return n


def rereads(j):
    return [e for e in j.entries() if e["status"] == rc.RECONCILE_REREAD]


def keys_of(j):
    return [b["key"] for b in blocks(j)]


# ================= the fill between the reads: no lasting block =================

def test_an_entry_fill_between_the_reads_writes_no_block_and_now_flattens_it(
        acct, tmp_path, monkeypatch, capsys):
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    n = positions_read(acct, monkeypatch, before=lambda k: k == 1 and sim.fill(cid))
    assert now(acct, tmp_path) == 0
    assert blocks(j) == [] and sim.positions == {}  # flattened: it was today's
    assert n["calls"] >= 2
    (note,) = rereads(j)  # the first pass only: later passes find nothing
    assert note["first_read"] == ["a long position in SPY (1 shares): the orders sent today "
                                  "in it hold none of them"]
    assert note["second_read"] == []
    out = capsys.readouterr().out
    assert "read the broker again before blocking: first read a long position in SPY" in out
    assert "second read nothing unexplained" in out
    assert "flat: no position and no open order" in out


def test_the_first_pass_neither_holds_nor_blocks_the_symbol(acct, monkeypatch):
    """The hold is the second read's too: with flat_now, a held symbol would be blocked again
    as an earlier day's (earlier-day-symbol:SPY) when the pass came to flatten it."""
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    positions_read(acct, monkeypatch, before=lambda k: k == 1 and sim.fill(cid))
    r = reconciler(acct, flat_now=True)
    report = r.pass_once()
    assert report["complete"] is True
    assert "SPY" not in r.earlier_day and "SPY" not in r.unjudged
    assert blocks(j) == []
    assert report["reread"]["second_read"] == []
    assert report["positions"][0]["qty"] == "1"  # the read the pass went on with


def test_check_reads_twice_writes_nothing_and_offers_to_flatten(acct, monkeypatch):
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    positions_read(acct, monkeypatch, before=lambda k: k == 1 and sim.fill(cid))
    lines = len(j.entries())
    r = reconciler(acct, flat_now=True, check_only=True)
    report = r.pass_once()
    assert report["reread"]["second_read"] == [] and len(j.entries()) == lines
    assert any(w.startswith("flatten SPY") for w in report["would"])
    assert not any("block new entries" in w for w in report["would"])
    assert sim.writes == []


# ================= a real leftover is always blocked =================

def test_a_real_leftover_is_read_twice_and_blocked_once(acct, tmp_path, monkeypatch):
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    sim.fill(cid)
    sim.positions["SPY"] += 5  # an earlier day's 5
    n = positions_read(acct, monkeypatch)
    r = reconciler(acct, flat_now=True)
    r.pass_once()
    assert n["calls"] == 2
    assert "not-today-position:SPY" in keys_of(j) and "SPY" in r.earlier_day
    assert rereads(j) == []  # both reads found the same
    assert spy_writes(sim) == [] and sim.positions == {"SPY": 6}


def test_a_fill_between_the_reads_beside_a_leftover_still_blocks(acct, tmp_path,
                                                                 monkeypatch):
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    sim.positions["SPY"] = 5  # an earlier day's 5
    positions_read(acct, monkeypatch, before=lambda k: k == 1 and sim.fill(cid))
    assert now(acct, tmp_path) == fl.NOT_FLAT
    b = {b["key"]: b for b in blocks(j)}["not-today-position:SPY"]
    assert "(6 shares)" in b["reason"]
    assert "explain only 1 of them" in b["reason"]
    (note,) = rereads(j)
    assert "hold none of them" in note["first_read"][0]
    assert "explain only 1 of them" in note["second_read"][0]
    assert spy_writes(sim) == [] and sim.positions == {"SPY": 6}


def test_fills_between_the_reads_of_both_reads_still_block(acct, monkeypatch):
    """An entry of 10 filling a share before each positions read: each read sees more than its
    first lookup explains. Blocked (fail closed), never guessed."""
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct, qty=10)
    n = positions_read(acct, monkeypatch, before=lambda k: sim.fill(cid, qty=k))
    r = reconciler(acct, flat_now=True)
    r.pass_once()
    assert n["calls"] == 2
    assert "not-today-position:SPY" in keys_of(j) and "SPY" in r.earlier_day
    assert sim.writes == []


# ================= no re-read when a fill cannot explain the finding =================

def test_an_unexplained_open_order_is_blocked_from_the_first_read(acct, monkeypatch):
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    old = sim.add_entry("yesterdays-spy", symbol="SPY")
    n = positions_read(acct, monkeypatch, before=lambda k: k == 1 and sim.fill(cid))
    r = reconciler(acct, flat_now=True)
    r.pass_once()
    assert n["calls"] == 1  # no re-read
    assert f"not-today-order:{old['id']}" in keys_of(j)
    assert "not-today-position:SPY" in keys_of(j)  # the first read's, as before #318
    assert spy_writes(sim) == []


def test_a_position_in_a_symbol_not_traded_today_gets_no_re_read(acct, monkeypatch):
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    sim.positions["AAPL"] = 3  # an earlier day's, in a symbol not traded today
    n = positions_read(acct, monkeypatch, before=lambda k: k == 1 and sim.fill(cid))
    r = reconciler(acct, flat_now=True)
    r.pass_once()
    assert n["calls"] == 1
    assert "not-today-position:SPY" in keys_of(j)  # held from the first read
    assert {"SPY", "AAPL"} <= r.earlier_day


def test_a_short_in_a_symbol_traded_today_gets_no_re_read(acct, monkeypatch):
    sim, faulty, broker, j, clock = acct
    todays_entry(acct)
    n = {"calls": 0}

    def short():
        n["calls"] += 1
        return [{"symbol": "SPY", "side": "short", "qty": "-1", "qty_available": "-1",
                 "avg_entry_price": "718.32"}]

    monkeypatch.setattr(broker, "list_positions", short)
    r = reconciler(acct, flat_now=True)
    r.pass_once()
    assert n["calls"] == 1 and "not-today-position:SPY" in keys_of(j)


def test_an_unreadable_order_gets_no_re_read(acct, monkeypatch):
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    real = broker.list_open_orders_checked

    def with_unreadable():
        listing = real()
        return {**listing, "unreadable": [{"id": "x-1", "symbol": "SPY", "why": "bad"}]}

    monkeypatch.setattr(broker, "list_open_orders_checked", with_unreadable)
    n = positions_read(acct, monkeypatch, before=lambda k: k == 1 and sim.fill(cid))
    r = reconciler(acct, flat_now=True)
    r.pass_once()
    assert n["calls"] == 1
    assert "not-today-position:SPY" in keys_of(j) and "unreadable:x-1" in keys_of(j)


def test_a_clean_pass_reads_once(acct, monkeypatch):
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    sim.fill(cid)
    n = positions_read(acct, monkeypatch)
    reconciler(acct).pass_once()
    assert n["calls"] == 1 and blocks(j) == [] and rereads(j) == []


# ================= a second read that fails =================

def _fail_second(acct, monkeypatch, name, fill_cid=None):
    sim, faulty, broker, j, clock = acct
    real = getattr(broker, name)
    calls = {"n": 0}

    def f(*a, **k):
        calls["n"] += 1
        if name == "list_positions" and calls["n"] == 1 and fill_cid:
            sim.fill(fill_cid)
        if calls["n"] == 2:
            raise BrokerError("simulated read failure")
        return real(*a, **k)

    monkeypatch.setattr(broker, name, f)
    return calls


def test_a_failed_second_positions_read_blocks_the_first_finding_and_acts_on_nothing(
        acct, monkeypatch):
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    _fail_second(acct, monkeypatch, "list_positions", fill_cid=cid)
    r = reconciler(acct, flat_now=True)
    report = r.pass_once()
    assert report["complete"] is False
    assert keys_of(j) == ["not-today-position:SPY"]  # fail closed: the first read's block
    assert "SPY" in r.unjudged and "SPY" in r.earlier_day
    assert sim.writes == []  # nothing closed or cancelled this pass


def test_a_failed_second_lookup_blocks_the_first_finding(acct, monkeypatch):
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    real_lookup = broker.get_order_by_client_id
    calls = {"n": 0}

    def lookup(c):
        calls["n"] += 1
        if calls["n"] == 3:  # the second read's lookup before its positions read
            raise BrokerError("simulated read failure")
        return real_lookup(c)

    monkeypatch.setattr(broker, "get_order_by_client_id", lookup)
    positions_read(acct, monkeypatch, before=lambda k: k == 1 and sim.fill(cid))
    r = reconciler(acct, flat_now=True)
    assert r.pass_once()["complete"] is False
    assert keys_of(j) == ["not-today-position:SPY"] and sim.writes == []
    assert "SPY" in r.unjudged


def test_a_failed_second_open_orders_read_blocks_the_first_finding(acct, monkeypatch):
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    _fail_second(acct, monkeypatch, "list_open_orders_checked")
    positions_read(acct, monkeypatch, before=lambda k: k == 1 and sim.fill(cid))
    r = reconciler(acct, flat_now=True)
    assert r.pass_once()["complete"] is False
    assert keys_of(j) == ["not-today-position:SPY"] and sim.writes == []
    assert "SPY" in r.unjudged


# ================= run_day's own reconciler is not today_only =================

def test_run_days_reconciler_never_re_reads(acct, monkeypatch):
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    n = positions_read(acct, monkeypatch, before=lambda k: k == 1 and sim.fill(cid))
    rc.Reconciler(j, broker, clock=clock, alert=lambda m: None, sleep=lambda s: None,
                  monotonic=iter(range(10 ** 6)).__next__).pass_once()
    assert n["calls"] == 1 and rereads(j) == []


# ================= --now says what a failed read left alone =================

def test_now_prints_why_a_symbol_was_skipped_after_a_failed_read(acct, tmp_path, monkeypatch,
                                                                 capsys):
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    sim.fill(cid)
    calls = {"n": 0}
    real = broker.list_open_orders_checked

    def first_fails():
        calls["n"] += 1
        if calls["n"] == 1:
            raise BrokerError("simulated read failure")
        return real()

    monkeypatch.setattr(broker, "list_open_orders_checked", first_fails)
    assert now(acct, tmp_path) == 0 and sim.positions == {}  # the next pass flattened it
    out = capsys.readouterr().out
    assert "  not flatten SPY this pass" in out and "a broker read failed" in out


# ================= review: more of the re-read =================

def test_what_only_the_second_read_finds_is_held_and_blocked(acct, monkeypatch):
    """The first read finds only today's late fill; an earlier day's working order in SPY shows
    in the second read: the second read is judged, so it is blocked and SPY is held."""
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    real = broker.list_open_orders_checked
    calls = {"n": 0}

    def second_has_more():
        calls["n"] += 1
        if calls["n"] == 2:
            sim.add_entry("yesterdays-spy", symbol="SPY")
        return real()

    monkeypatch.setattr(broker, "list_open_orders_checked", second_has_more)
    positions_read(acct, monkeypatch, before=lambda k: k == 1 and sim.fill(cid))
    r = reconciler(acct, flat_now=True)
    report = r.pass_once()
    old = sim.entries["yesterdays-spy"]
    assert f"not-today-order:{old['id']}" in keys_of(j) and "SPY" in r.earlier_day
    assert spy_writes(sim) == [] and old["status"] == "new"
    assert any("not an order sent today" in f for f in report["reread"]["second_read"])


def test_a_failed_second_read_holds_a_symbol_only_it_saw(acct, monkeypatch):
    """The second read's open orders show AAPL, then its positions read fails: AAPL is
    unjudged too, and nothing is acted on."""
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    real = broker.list_open_orders_checked
    calls = {"n": 0}

    def second_has_aapl():
        calls["n"] += 1
        if calls["n"] == 2:
            sim.add_entry("yesterdays-aapl", symbol="AAPL")
        return real()

    monkeypatch.setattr(broker, "list_open_orders_checked", second_has_aapl)
    _fail_second(acct, monkeypatch, "list_positions", fill_cid=cid)
    r = reconciler(acct, flat_now=True)
    report = r.pass_once()
    assert report["complete"] is False and {"SPY", "AAPL"} <= r.unjudged
    assert sim.writes == [] and keys_of(j) == ["not-today-position:SPY"]
    assert [(p["symbol"], p["qty"]) for p in report["positions"]] == [("SPY", "1")]  # first


@pytest.mark.parametrize("qty", ["abc", "NaN", "Infinity"])  # 0 and below: #327
def test_a_long_whose_qty_cannot_be_read_gets_no_re_read(acct, monkeypatch, qty):
    sim, faulty, broker, j, clock = acct
    todays_entry(acct)
    n = {"calls": 0}

    def odd():
        n["calls"] += 1
        return [{"symbol": "SPY", "side": "long", "qty": qty, "qty_available": qty,
                 "avg_entry_price": "718.32"}]

    monkeypatch.setattr(broker, "list_positions", odd)
    r = reconciler(acct, flat_now=True, check_only=True)
    r.pass_once()
    assert n["calls"] == 1  # never re-read: a fill cannot explain it
    assert "SPY" in r.earlier_day  # held, from the first read


def test_a_journaled_earlier_day_order_stays_held_when_the_re_read_clears(acct, monkeypatch):
    """The re-read clears today's late fill, never what the journal says an earlier day's
    order may hold: SPY stays held and nothing in it is closed."""
    sim, faulty, broker, j, clock = acct
    sent(j, at=clock.t - timedelta(days=1))  # an earlier day's order, still open in the journal
    cid = todays_entry(acct)
    positions_read(acct, monkeypatch, before=lambda k: k == 1 and sim.fill(cid))
    r = reconciler(acct, flat_now=True)
    report = r.pass_once()
    assert report["reread"]["second_read"] == []
    assert "SPY" in r.earlier_day
    assert spy_writes(sim) == [] and sim.positions == {"SPY": 1}
    assert "not-today-position:SPY" not in keys_of(j)


def test_a_re_read_note_that_cannot_be_journaled_never_stops_the_pass(acct, monkeypatch):
    sim, faulty, broker, j, clock = acct
    cid = todays_entry(acct)
    positions_read(acct, monkeypatch, before=lambda k: k == 1 and sim.fill(cid))
    real_append = j.append

    def append(entry):
        if entry.get("status") == rc.RECONCILE_REREAD:
            raise JournalError("disk full")
        return real_append(entry)

    monkeypatch.setattr(j, "append", append)
    printed: list[str] = []
    r = reconciler(acct, flat_now=True)
    r._print_alert = printed.append
    report = r.pass_once()
    assert report["complete"] is True and blocks(j) == [] and sim.positions == {}
    assert any("the re-read could not be journaled" in p for p in printed)
