"""#322: in the start-of-day broker check, a position that cannot be read is unexplained. It is
blocked (start-of-day:SYM, no re-read) and holds the day, and judging goes on: the positions
before and after it are judged and blocked as usual. Before, one unreadable position aborted
the judgement, held the day and left no block in the journal for risk_check. Against the
simulated Alpaca PAPER account; no network."""
from __future__ import annotations

from decimal import Decimal

import pytest

import pipeline.run_day as rd
from tests.test_reconcile import blocks, keys  # noqa: F401  (keys: autouse)
from tests.test_run_day import LIMITS, entries
from tests.test_run_day_flatten import alerts, paper_day
from tests.test_start_check_by_order import (
    RESTART,
    assert_held_untouched,
    check,
    snapshot,
    today_trade,
)

LISTING = {"orders": [], "unreadable": []}


def judge(positions, sent_today=None):
    return rd._start_findings(sent_today or {}, {}, positions, {}, LISTING)


def pos(symbol="SPY", side="long", qty="5"):
    return {"symbol": symbol, "side": side, "qty": qty}


# ======================= the judgement (pure) =======================

@pytest.mark.parametrize("odd", [
    pos(qty=None), pos(qty="five"), pos(qty="NaN"), pos(qty="sNaN"), pos(qty="Infinity"),
    pos(qty="0"), pos(qty="-5"), pos(side="short", qty="0"), pos(qty=True), pos(qty=[5]),
    pos(qty={"q": 5}),
    pos(side=None), pos(side="sideways"),
    {"symbol": "SPY", "side": "long"},  # no qty
])
def test_an_unreadable_position_is_blocked_by_symbol_without_a_re_read(odd):
    out = judge([odd])
    (b,) = out.blocks
    kind, key, reason, fields = b
    assert (kind, key, fields) == ("orphan", "start-of-day:SPY", {"symbol": "SPY"})
    assert "cannot be read" in reason and "python -m journal.resolve" in reason
    (found,) = out.found
    assert found.startswith("a position that cannot be read (symbol SPY, side ")
    assert found.endswith(": it cannot be judged") and "\n" not in found
    assert out.reread_may_clear is False


@pytest.mark.parametrize("odd", [
    None, "SPY", 5, ["SPY"], {"side": "long", "qty": "5"}, pos(symbol=None), pos(symbol=""),
    pos(symbol="   "), pos(symbol=5), pos(symbol="S" * 33), pos(symbol="SP\nY"),
    pos(symbol="SPŸ"), pos(symbol="SPY "), pos(symbol=" SPY"), pos(symbol="\tSPY"),
])
def test_a_position_with_no_usable_symbol_is_still_blocked(odd):
    out = judge([odd])
    (b,) = out.blocks
    assert b[1] == "start-of-day:unreadable-position" and b[3] == {"symbol": None}
    assert "symbol unreadable" in b[2]
    assert out.reread_may_clear is False and out.mixed == []


def test_the_positions_around_an_unreadable_one_are_judged_too():
    out = judge([pos("QQQ", qty="3"), pos("SPY", qty="oops"), pos("IWM", side="short")])
    assert [b[1] for b in out.blocks] == ["start-of-day:QQQ", "start-of-day:SPY",
                                         "start-of-day:IWM"]
    assert "a long position in QQQ (3 shares)" in out.found[0]
    assert "a short position in IWM" in out.found[2]


def test_a_short_is_readable_with_alpacas_negative_quantity():
    out = judge([pos(side="short", qty="-1"), pos("QQQ", side="short", qty="2")])
    assert out.found == ["a short position in SPY (-1 shares): not from an order sent today",
                         "a short position in QQQ (2 shares): not from an order sent today"]


def test_an_odd_but_present_symbol_is_kept_in_its_block():
    """The broker's own text names it (an option, a lower-case symbol): never explained by
    today's orders, always blocked."""
    out = judge([pos("AAPL240119C00150000", qty="1")])
    assert out.blocks[0][1] == "start-of-day:AAPL240119C00150000"


def todays_spy(monkeypatch, shares=5):
    """Today's orders hold `shares` of SPY (held_by_today replaced by what it would
    return)."""
    monkeypatch.setattr(rd, "held_by_today", lambda *a: ({"SPY": Decimal(shares)}, set()))


def test_a_readable_explained_position_is_still_explained(monkeypatch):
    todays_spy(monkeypatch)
    for qty in ("5", 5, "4.0"):
        out = judge([pos("SPY", qty=qty)])
        assert out.blocks == [] and out.found == []
        assert out.todays == [f"SPY position ({Decimal(str(qty))} shares)"]


@pytest.mark.parametrize("symbol", ["SPY ", " SPY", "\tSPY", "spy", "Spy"])
def test_a_symbol_that_is_not_exactly_todays_is_never_explained_by_it(monkeypatch, symbol):
    """Never stripped or upper-cased: only the exact symbol of today's orders matches."""
    todays_spy(monkeypatch)
    out = judge([pos(symbol, qty="5")])
    assert len(out.blocks) == 1 and out.reread_may_clear is False


@pytest.mark.parametrize("second", [pos("SPY", qty="5"), pos("SPY", qty="1"),
                                    pos("SPY", side="short", qty="-1")])
def test_two_positions_in_one_symbol_are_both_unexplained(monkeypatch, second):
    """Alpaca lists one position per symbol. Judged one by one, 5 + 5 would each pass
    against today's 5: a symbol listed twice is unexplained, with no re-read."""
    todays_spy(monkeypatch)
    out = judge([pos("SPY", qty="5"), second])
    assert len(out.found) == 2
    assert all("the broker lists more than one position in it" in f for f in out.found)
    assert [b[1] for b in out.blocks] == ["start-of-day:SPY", "start-of-day:SPY"]
    assert out.reread_may_clear is False


# ======================= the day: held, blocked, nothing touched =======================

def test_an_unreadable_position_at_the_broker_blocks_and_holds_the_day(tmp_path, monkeypatch):
    sim, _faulty, day, _clock, dec, _out = paper_day(tmp_path, monkeypatch, start=RESTART)
    sim.positions["QQQ"] = 2  # an earlier day's leftover, readable
    broker = day.broker
    real = broker.list_positions

    def with_an_odd_one():  # a broker reply this check cannot read, between readable ones
        listed = real()
        return listed[:1] + [{"symbol": "IWM", "side": "long", "qty": "n/a"}] + listed[1:]

    monkeypatch.setattr(broker, "list_positions", with_an_odd_one)
    before = snapshot(sim)
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    assert_held_untouched(sim, day, dec, before)
    got = sorted(b["key"] for b in blocks(day.journal))
    assert got == ["start-of-day:IWM", "start-of-day:QQQ"]
    (held,) = [a for a in alerts(day) if a.startswith("at the broker")]
    assert "a position that cannot be read (symbol IWM, side 'long', qty 'n/a')" in held
    assert not any("start-of-day broker check failed" in a for a in alerts(day))


def test_a_second_read_with_an_unreadable_position_blocks_from_it(tmp_path, monkeypatch):
    """#266: the first read finds only what a fill between the reads can cause (SPY larger
    than today's fill), so it reads again; the second read has a SPY position it cannot read.
    That is blocked, from the second read, and both reads are journaled."""
    sim, _faulty, day, _clock, dec, _out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)  # 1 SPY, today's
    sim.positions["SPY"] += 1
    real, calls = day.broker.list_positions, []

    def second_unreadable():
        calls.append(1)
        return real() if len(calls) == 1 else [{"symbol": "SPY", "side": "long", "qty": None}]

    monkeypatch.setattr(day.broker, "list_positions", second_unreadable)
    found, _todays, mixed = check(day)
    assert len(calls) == 2 and mixed == ["SPY"]
    assert found == ["a position that cannot be read (symbol SPY, side 'long', qty None): it "
                     "cannot be judged"]
    (b,) = blocks(day.journal)
    assert b["key"] == "start-of-day:SPY" and "cannot be read" in b["reason"]
    (reread,) = entries(day, "run_day_start_reread")
    assert "explain only 1 of them" in reread["first_read"][0]
    assert reread["second_read"] == found


def test_the_real_broker_refuses_the_whole_reply_and_holds_with_no_block(tmp_path,
                                                                         monkeypatch):
    """What #322 does not reach: the real client's parse_position refuses a position it
    cannot read, so list_positions raises and the check fails as a whole. The day is held and
    alerted (fail closed), with no block (a follow-up issue)."""
    sim, _faulty, day, _clock, dec, _out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    sim.positions["SPY"] = "lots"  # the simulated Alpaca replies qty "lots"
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    assert dec.calls == [] and day.reconcile_thread is None and sim.writes == []
    assert any("start-of-day broker check failed (BrokerError" in a for a in alerts(day))
    assert blocks(day.journal) == []
