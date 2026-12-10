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
from tests.test_run_day import LIMITS
from tests.test_run_day_flatten import alerts, paper_day
from tests.test_start_check_by_order import RESTART, assert_held_untouched, snapshot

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
    assert out.found == ["a position that cannot be read (symbol SPY): it cannot be judged"]
    assert out.reread_may_clear is False


@pytest.mark.parametrize("odd", [
    None, "SPY", 5, ["SPY"], {"side": "long", "qty": "5"}, pos(symbol=None), pos(symbol=""),
    pos(symbol="   "), pos(symbol=5), pos(symbol="S" * 33), pos(symbol="SP\nY"),
    pos(symbol="SPŸ"),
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
    out = judge([pos(side="short", qty="-1"), pos(side="short", qty="2")])
    assert out.found == ["a short position in SPY (-1 shares): not from an order sent today",
                         "a short position in SPY (2 shares): not from an order sent today"]


def test_an_odd_but_present_symbol_is_kept_in_its_block():
    """The broker's own text names it (an option, a lower-case symbol): never explained by
    today's orders, always blocked."""
    out = judge([pos("AAPL240119C00150000", qty="1")])
    assert out.blocks[0][1] == "start-of-day:AAPL240119C00150000"


def test_a_readable_explained_position_is_still_explained(monkeypatch):
    """Unchanged: a long no larger than today's orders hold is not blocked (held_by_today is
    replaced here by what it would return)."""
    monkeypatch.setattr(rd, "held_by_today", lambda *a: ({"SPY": Decimal(5)}, set()))
    out = judge([pos("SPY", qty="5"), pos("SPY", qty=5)])
    assert out.blocks == [] and out.found == []
    assert out.todays == ["SPY position (5 shares)", "SPY position (5 shares)"]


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
    assert "a position that cannot be read (symbol IWM)" in held
    assert not any("start-of-day broker check failed" in a for a in alerts(day))
