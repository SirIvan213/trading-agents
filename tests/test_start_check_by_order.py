"""#257: run_day's start-of-day broker check matches the broker to today's journal BY ORDER
(client_order_id and bracket leg ids; for a position, the shares today's filled entries still
hold by the broker's own record), never by symbol. An earlier day's leftover in a symbol also
traded today holds the day, blocks and alerts like any other, on a mid-day restart too, and
nothing is cancelled or closed. Against the simulated Alpaca PAPER account
(tests/test_reconcile.py). No network."""
from __future__ import annotations

import copy
import threading
from datetime import timedelta
from decimal import Decimal

import pytest

import pipeline.run_day as rd
from journal.orders import CLOSED, FILLED, SUBMITTED, OrderState
from tests.test_reconcile import blocks, keys, sent, stray  # noqa: F401  (keys: autouse)
from tests.test_run_day import LIMITS, entries
from tests.test_run_day_flatten import TUESDAY, alerts, paper_day

RESTART = TUESDAY.replace(hour=11, minute=0)  # mid-day: run_day started again
SENT_AT = RESTART - timedelta(hours=1)  # today's order, sent before the restart


def today_trade(sim, day, *, qty=1, filled=None):
    """An order sent today and filled at the broker (all of it unless `filled`). The journal
    still says "submitted": the fill was never recorded before run_day stopped."""
    cid = sent(day.journal, qty=qty, at=SENT_AT)
    sim.add_entry(cid, qty=qty)
    sim.fill(cid, qty=filled)
    return cid


def snapshot(sim):
    return (dict(sim.positions),
            {cid: (e["status"], [g["status"] for g in e["legs"]])
             for cid, e in sim.entries.items()})


def assert_held_untouched(sim, day, dec, before):
    """Held: no decision, no reconciler, and nothing cancelled or closed at the broker."""
    assert sim.writes == []
    assert snapshot(sim) == before
    assert dec.calls == [] and day.reconcile_thread is None


def check(day):
    return rd.broker_start_check(day, RESTART.date())


# ================= an earlier day's leftover in a symbol traded today =================

def _leftover_shares(sim):
    sim.positions["SPY"] += 5  # an earlier day's 5 SPY shares, unknown to the journal


def _leftover_bracket(sim):
    sim.add_entry("yesterdays-spy", symbol="SPY")  # an earlier day's filled bracket: a
    sim.fill("yesterdays-spy")  # share, and its take-profit leg listed


def _leftover_entry(sim):
    sim.add_entry("yesterdays-spy", symbol="SPY")  # an earlier day's entry, still working


@pytest.mark.parametrize("leave, keys_", [
    (_leftover_shares, ["start-of-day:SPY"]),
    (_leftover_bracket, ["start-of-day-order:{leg}", "start-of-day:SPY"]),
    (_leftover_entry, ["start-of-day-order:{entry}"]),
], ids=["shares", "filled-bracket", "working-entry"])
def test_a_restart_with_an_earlier_days_leftover_in_a_symbol_traded_today_holds(
        tmp_path, monkeypatch, leave, keys_):
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)  # today's SPY: 1 share, its take-profit leg listed
    leave(sim)
    before = snapshot(sim)
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    assert_held_untouched(sim, day, dec, before)
    left = sim.entries.get("yesterdays-spy")
    want = sorted(k.format(entry=left and left["id"],
                           leg=left and sim.leg("yesterdays-spy", "limit")["id"])
                  for k in keys_)
    got = blocks(day.journal)
    assert sorted(b["key"] for b in got) == want
    assert all(b["kind"] == "orphan" and "not closed automatically" in b["reason"]
               for b in got)
    msgs = alerts(day)
    assert any("at the broker, not from an order sent today" in m for m in msgs)
    # SPY holds today's share AND an earlier day's: flatten --now leaves it alone (#265)
    (unwatched,) = [m for m in msgs if "will not watch or flatten" in m]
    assert "SPY position" in unwatched and "close today's shares in the Alpaca" in unwatched
    assert "--now leaves alone" in unwatched and unwatched.endswith("SPY")


def test_the_hold_holds_again_on_the_next_restart_with_the_same_block(tmp_path, monkeypatch):
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    _leftover_shares(sim)
    before = snapshot(sim)
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    assert_held_untouched(sim, day, dec, before)
    assert [b["key"] for b in blocks(day.journal)] == ["start-of-day:SPY"]  # never twice


# ================= partial explanations count as unexplained =================

def test_a_position_larger_than_todays_fills_holds(tmp_path, monkeypatch):
    """Today's entry of 10 filled only 4 (still working): 4 shares are explained, not 10.
    A position of 6 is blocked in full."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day, qty=10, filled=4)
    sim.positions["SPY"] += 2
    before = snapshot(sim)
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    assert_held_untouched(sim, day, dec, before)
    (b,) = blocks(day.journal)
    assert b["key"] == "start-of-day:SPY"
    assert "(6 shares)" in b["reason"] and "explain only 4 of them" in b["reason"]


def test_what_todays_legs_sold_is_not_explained_again(tmp_path, monkeypatch):
    """10 filled, the take-profit sold 4: today's order holds 6. An earlier day's 3 make 9,
    fewer than the 10 the entry filled, and still hold the day."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    cid = today_trade(sim, day, qty=10)
    sim.leg(cid, "limit").update(status="partially_filled", filled_qty="4",
                                 filled_avg_price="721.72")
    sim.positions["SPY"] = 6 + 3
    found, todays, mixed = check(day)
    assert len(found) == 1 and "explain only 6 of them" in found[0]
    assert mixed == ["SPY"]
    assert sim.writes == []


def test_a_trade_the_journal_closed_explains_no_shares(tmp_path, monkeypatch):
    """Today's trade was flattened and journaled closed (its legs cancelled, nothing sold by
    them): a SPY position at the broker now is not today's."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    cid = today_trade(sim, day)
    for g in sim.entries[cid]["legs"]:
        g["status"] = "canceled"
    j = day.journal
    j.record_order_event(cid, "filled", SENT_AT + timedelta(seconds=5), filled_qty=1,
                         avg_price="718.32")
    j.record_order_event(cid, "closed", SENT_AT + timedelta(minutes=30), closed_by="flatten",
                         realized_pnl="0.47")
    before = snapshot(sim)  # SPY 1 still there: an earlier day's
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    assert_held_untouched(sim, day, dec, before)
    (b,) = blocks(day.journal)
    assert b["key"] == "start-of-day:SPY" and "not from an order sent today" in b["reason"]


def test_an_order_sent_today_the_broker_does_not_know_explains_nothing(tmp_path, monkeypatch):
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    sent(day.journal, at=SENT_AT)  # journaled as sent; the broker has no such order
    sim.positions["SPY"] = 1
    before = snapshot(sim)
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    assert_held_untouched(sim, day, dec, before)
    assert [b["key"] for b in blocks(day.journal)] == ["start-of-day:SPY"]


# ================= everything explained: no hold =================

def test_a_restart_where_everything_is_explained_is_not_held(tmp_path, monkeypatch):
    """Today's filled SPY (journal lagging: it still says submitted), with its take-profit
    leg listed; today's QQQ entry still working, legs nested. Nothing blocked; the day runs
    and its reconciler starts."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch)
    today_trade(sim, day)
    qqq = sent(day.journal, symbol="QQQ", at=TUESDAY - timedelta(hours=1))
    sim.add_entry(qqq, symbol="QQQ")
    found, todays, mixed = check(day)
    assert found == [] and mixed == []
    assert todays == ["SPY position (1 shares)", "QQQ entry order (new)"]
    assert sim.writes == []
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    assert not any(b["key"].startswith("start-of-day") for b in blocks(day.journal))


def test_a_position_smaller_than_todays_fills_is_explained(tmp_path, monkeypatch):
    """Exits only shrink a position: 10 filled, the take-profit sold 4, 6 left."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    cid = today_trade(sim, day, qty=10)
    sim.leg(cid, "limit").update(status="partially_filled", filled_qty="4",
                                 filled_avg_price="721.72")
    sim.positions["SPY"] = 6
    assert check(day) == ([], ["SPY position (6 shares)"], [])
    assert blocks(day.journal) == []


# ================= reads, and their order =================

def test_todays_orders_are_looked_up_before_and_after_the_positions_read(tmp_path,
                                                                         monkeypatch):
    """The entry's fill from before, the legs' sales from after: a fill landing between the
    reads can then only make a position look larger (a hold), never hide a leftover."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    calls = []
    for name in ("get_order_by_client_id", "list_positions", "list_open_orders_checked"):
        real = getattr(day.broker, name)
        monkeypatch.setattr(day.broker, name,
                            lambda *a, _n=name, _r=real: calls.append(_n) or _r(*a))
    check(day)
    assert calls == ["get_order_by_client_id", "list_positions", "get_order_by_client_id",
                     "list_open_orders_checked"]


def test_an_exit_between_the_reads_does_not_hide_a_leftover(tmp_path, monkeypatch):
    """Review B2: today's 10 SPY and an earlier day's 3. The take-profit sells today's 10
    right after the first lookup: the positions read shows 3, the first lookup still says
    nothing sold. The legs' sales come from the lookup after the read: 10 - 10 = 0 explained,
    so the 3 hold the day."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    cid = today_trade(sim, day, qty=10)
    sim.positions["SPY"] += 3
    real = day.broker.list_positions

    def exit_then_read():
        sim.fill_leg(cid, "limit", "721.72")  # today's 10 sold (the sim drops the position)
        sim.positions["SPY"] = 3  # the earlier day's 3 remain
        return real()

    monkeypatch.setattr(day.broker, "list_positions", exit_then_read)
    found, todays, mixed = check(day)
    assert found == ["a long position in SPY (3 shares): not from an order sent today"]
    assert mixed == ["SPY"] and sim.writes == []


def test_an_entry_fill_between_the_reads_no_longer_holds(tmp_path, monkeypatch):
    """#266: today's entry fills after the first read's first lookup, so that read sees a
    position larger than explained. The second read sees the fill in its first lookup:
    nothing is blocked and the day is not held. The re-read is journaled."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    cid = sent(day.journal, at=SENT_AT)
    sim.add_entry(cid)
    real = day.broker.list_positions

    def fill_then_read():
        sim.fill(cid)  # the first time only: a second fill of the same qty changes nothing
        return real()

    monkeypatch.setattr(day.broker, "list_positions", fill_then_read)
    found, todays, mixed = check(day)
    assert found == [] and mixed == [] and todays == ["SPY position (1 shares)"]
    assert blocks(day.journal) == [] and sim.writes == []
    (note,) = entries(day, "run_day_start_reread")
    assert note["first_read"][0].startswith("a long position in SPY (1 shares)")
    assert note["second_read"] == []


def test_a_short_position_in_a_symbol_traded_today_holds(tmp_path, monkeypatch):
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    monkeypatch.setattr(day.broker, "list_positions", lambda: [
        {"symbol": "SPY", "side": "short", "qty": "-1", "avg_entry_price": "718.32"}])
    found, todays, mixed = check(day)
    assert found == ["a short position in SPY (-1 shares): orders sent today explain only 1 "
                     "of them"]
    assert [b["key"] for b in blocks(day.journal)] == ["start-of-day:SPY"]


def test_a_position_the_check_cannot_read_is_blocked_and_holds_the_day(tmp_path,
                                                                      monkeypatch):
    """#322: a position with a bad number is unexplained: blocked and alerted, the day held,
    never an unexplained crash and never a check that leaves no block."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    monkeypatch.setattr(day.broker, "list_positions", lambda: [
        {"symbol": "SPY", "side": "long", "qty": "lots"}])
    before = snapshot(sim)
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    assert_held_untouched(sim, day, dec, before)
    assert [b["key"] for b in blocks(day.journal)] == ["start-of-day:SPY"]
    assert any("a position that cannot be read (symbol SPY, side 'long', qty 'lots')" in m
               for m in alerts(day))


def test_a_reply_the_check_cannot_read_holds_the_day(tmp_path, monkeypatch):
    """A broker object answering something unexpected (not a list of positions) is a failed
    check: held and alerted, never an unexplained crash."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    monkeypatch.setattr(day.broker, "list_positions", lambda: None)
    before = snapshot(sim)
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    assert_held_untouched(sim, day, dec, before)
    assert any("start-of-day broker check failed (TypeError" in m for m in alerts(day))


def test_a_lookup_that_fails_holds_the_day(tmp_path, monkeypatch):
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    faulty.add("GET", "/v2/orders:by_client_order_id", "500")
    before = snapshot(sim)
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    assert_held_untouched(sim, day, dec, before)
    msgs = alerts(day)
    assert any("start-of-day broker check failed" in m for m in msgs)
    assert any("any position of today's (the broker could not be read)" in m for m in msgs)


def test_a_symbol_with_a_closed_trade_today_is_not_advised_for_flatten_now(tmp_path,
                                                                            monkeypatch):
    """Review B1: today's SPY trade is closed (it explains no shares), an earlier day's SPY
    share is still there, today's QQQ is open. --now counts SPY as today's (an order was sent
    in it today) and would close that share: the alert must not advise it."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    spy = today_trade(sim, day)
    sim.fill_leg(spy, "limit", "721.72")
    j = day.journal
    j.record_order_event(spy, "filled", SENT_AT + timedelta(seconds=5), filled_qty=1,
                         avg_price="718.32")
    j.record_order_event(spy, "closed", SENT_AT + timedelta(minutes=30), closed_by="target",
                         realized_pnl="3.40")
    sim.positions["SPY"] = 1  # an earlier day's
    qqq = sent(j, symbol="QQQ", at=SENT_AT)
    sim.add_entry(qqq, symbol="QQQ")
    sim.fill(qqq)
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    (unwatched,) = [m for m in alerts(day) if "will not watch or flatten" in m]
    assert "QQQ position" in unwatched
    assert "--now leaves alone" in unwatched
    assert unwatched.endswith("SPY")
    assert sim.writes == []


def test_an_unmixed_hold_still_advises_flatten_now(tmp_path, monkeypatch):
    """The leftover is in another symbol: --now would close only today's SPY."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    sim.positions["MSFT"] = 5
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    (unwatched,) = [m for m in alerts(day) if "will not watch or flatten" in m]
    assert "or run python -m pipeline.flatten --now" in unwatched
    assert "Do NOT" not in unwatched


# ================= held_by_today (pure) =================

def _state(cid, symbol="SPY", status=SUBMITTED, filled=0):
    return OrderState(client_order_id=cid, symbol=symbol, run_id="r", plan_id="p",
                      approved_at=RESTART, qty=10, max_loss=Decimal("1"), status=status,
                      filled_qty=filled, sent=True)


def _found(cid, symbol="SPY", filled="10", legs=("0", "0")):
    return {"id": f"ord-{cid}", "client_order_id": cid, "symbol": symbol,
            "filled_qty": filled,
            "legs": [{"id": f"leg-{cid}-{n}", "filled_qty": q} for n, q in enumerate(legs)]}


def test_held_by_today():
    sent_today = {
        "a": _state("a"),  # the broker's fill counts, whatever the journal says
        "b": _state("b", status=CLOSED, filled=10),  # closed: holds none, legs still known
        "c": _state("c", symbol="QQQ"),  # the broker shows it in another symbol: nothing
        "d": _state("d", symbol="IWM"),  # the broker does not know it: nothing
        "e": _state("e", symbol="DIA", status=FILLED, filled=10),  # legs sold all 10
        "f": _state("f", symbol="IWM"),  # known before the read only: nothing
    }
    looked = {"a": _found("a", legs=("4", "0")), "b": _found("b"),
              "c": _found("c", symbol="SPY"), "d": None,
              "e": _found("e", symbol="DIA", legs=("10", "0")), "f": _found("f", "IWM")}
    after = copy.deepcopy(looked)
    after["f"] = None
    held, legs = rd.held_by_today(sent_today, copy.deepcopy(looked), after)
    assert held == {"SPY": Decimal("6")}
    assert legs == {"leg-a-0", "leg-a-1", "leg-b-0", "leg-b-1", "leg-e-0", "leg-e-1",
                    "leg-f-0", "leg-f-1"}


def test_held_by_today_takes_the_fill_from_before_and_the_sales_from_after():
    sent_today = {"a": _state("a")}
    before = {"a": _found("a", filled="6", legs=("0", "0"))}
    after = {"a": _found("a", filled="10", legs=("4", "0"))}  # 4 more filled, 4 sold
    held, _ = rd.held_by_today(sent_today, before, after)
    assert held == {"SPY": Decimal("2")}  # 6 - 4: the lower bound


# ================= #266: one re-read before blocking =================

def counted(day, monkeypatch, name, before=None):
    """Count calls to the broker's `name`, running `before(n)` ahead of the n-th one."""
    real = getattr(day.broker, name)
    n = {"calls": 0}

    def wrapped(*a):
        n["calls"] += 1
        if before is not None:
            before(n["calls"])
        return real(*a)

    monkeypatch.setattr(day.broker, name, wrapped)
    return n


def test_a_clean_start_reads_the_broker_once(tmp_path, monkeypatch):
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    n = counted(day, monkeypatch, "list_positions")
    assert check(day)[0] == []
    assert n["calls"] == 1 and entries(day, "run_day_start_reread") == []


def test_a_real_leftover_still_holds_after_the_re_read(tmp_path, monkeypatch):
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    _leftover_shares(sim)
    n = counted(day, monkeypatch, "list_positions")
    before = snapshot(sim)
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    assert n["calls"] == 2  # read twice, blocked once
    assert_held_untouched(sim, day, dec, before)
    assert [b["key"] for b in blocks(day.journal)] == ["start-of-day:SPY"]
    assert entries(day, "run_day_start_reread") == []


def test_a_fill_between_the_reads_beside_a_leftover_still_holds(tmp_path, monkeypatch):
    """Today's entry fills between the first read's lookups AND an earlier day's 5 SPY are
    there: the second read explains today's share, never the 5."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    cid = sent(day.journal, at=SENT_AT)
    sim.add_entry(cid)
    sim.positions["SPY"] = 5
    counted(day, monkeypatch, "list_positions", before=lambda k: k == 1 and sim.fill(cid))
    found, todays, mixed = check(day)
    assert found == ["a long position in SPY (6 shares): orders sent today explain only 1 of "
                     "them"]
    (b,) = blocks(day.journal)
    assert b["key"] == "start-of-day:SPY" and "(6 shares)" in b["reason"]
    (note,) = entries(day, "run_day_start_reread")  # the 5 SPY first, then 1 of 6 explained
    assert note["second_read"] == found


def test_fills_between_the_reads_of_both_passes_still_hold(tmp_path, monkeypatch):
    """An entry of 10 filling a share at a time, between the lookups of both reads: each read
    sees more shares than its first lookup explains. Held (fail closed), never guessed."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    cid = sent(day.journal, qty=10, at=SENT_AT)
    sim.add_entry(cid, qty=10)
    n = counted(day, monkeypatch, "list_positions", before=lambda k: sim.fill(cid, qty=k))
    found, todays, mixed = check(day)
    assert n["calls"] == 2
    assert found == ["a long position in SPY (2 shares): orders sent today explain only 1 of "
                     "them"]
    assert [b["key"] for b in blocks(day.journal)] == ["start-of-day:SPY"]


def test_an_open_order_is_blocked_from_the_first_read_without_a_re_read(tmp_path,
                                                                         monkeypatch):
    """Review: an unexplained open order is evidence no fill between the reads can cause. It
    is blocked from the first read, even if it is gone a moment later; nothing is re-read."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    old = sim.add_entry("yesterdays-spy", symbol="SPY")
    n = counted(day, monkeypatch, "list_open_orders_checked",
                before=lambda k: k == 2 and old.update(status="canceled"))
    found, todays, mixed = check(day)
    assert found == [f"an open limit buy order in SPY ({old['id']})"] and n["calls"] == 1
    assert [b["key"] for b in blocks(day.journal)] == [f"start-of-day-order:{old['id']}"]


@pytest.mark.parametrize("leave", ["other-symbol", "short", "unreadable"])
def test_findings_a_fill_cannot_cause_are_never_re_read(tmp_path, monkeypatch, leave):
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    if leave == "other-symbol":
        sim.positions["MSFT"] = 5
    elif leave == "short":
        monkeypatch.setattr(day.broker, "list_positions", lambda: [
            {"symbol": "SPY", "side": "short", "qty": "-1", "avg_entry_price": "718.32"}])
    else:
        sim.extra_open.append(stray(symbol="MSFT"))
    n = counted(day, monkeypatch, "list_open_orders_checked")
    found, todays, mixed = check(day)
    assert found and n["calls"] == 1 and blocks(day.journal)
    assert entries(day, "run_day_start_reread") == []


def test_a_second_judgement_that_raises_holds_and_keeps_the_first_blocks(tmp_path,
                                                                         monkeypatch):
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    _leftover_shares(sim)
    real = day.broker.list_positions
    k = {"n": 0}

    def odd_second():
        k["n"] += 1
        return real() if k["n"] == 1 else None  # not a list: the judgement raises

    monkeypatch.setattr(day.broker, "list_positions", odd_second)
    assert check(day) is None
    assert [b["key"] for b in blocks(day.journal)] == ["start-of-day:SPY"]
    assert any("start-of-day broker check failed (TypeError" in m for m in alerts(day))


def test_an_unexpected_error_in_the_second_read_keeps_the_first_blocks(tmp_path, monkeypatch):
    """An exception the check does not expect still propagates (run_day's catch-all ends the
    day), but never before the first read's blocks are written."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    _leftover_shares(sim)

    def odd(k):
        if k == 2:
            raise AttributeError("a reply this code never expected")

    counted(day, monkeypatch, "list_positions", before=odd)
    with pytest.raises(AttributeError):
        check(day)
    assert [b["key"] for b in blocks(day.journal)] == ["start-of-day:SPY"]


def test_a_partly_cleared_re_read_is_journaled_with_both_reads(tmp_path, monkeypatch):
    """Two positions of today's symbols: one entry fills between the first read's lookups,
    the other holds an earlier day's share too. The second read clears only the first."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    late = sent(day.journal, at=SENT_AT)
    sim.add_entry(late)  # SPY: fills between the reads
    qqq = sent(day.journal, symbol="QQQ", at=SENT_AT)
    sim.add_entry(qqq, symbol="QQQ")
    sim.fill(qqq)
    sim.positions["QQQ"] += 1  # an earlier day's QQQ share
    counted(day, monkeypatch, "list_positions", before=lambda k: k == 1 and sim.fill(late))
    found, todays, mixed = check(day)
    assert found == ["a long position in QQQ (2 shares): orders sent today explain only 1 of "
                     "them"]
    (note,) = entries(day, "run_day_start_reread")
    assert len(note["first_read"]) == 2 and note["second_read"] == found
    assert [b["key"] for b in blocks(day.journal)] == ["start-of-day:QQQ"]


def test_a_failed_re_read_holds_and_blocks_what_the_first_read_found(tmp_path, monkeypatch):
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    _leftover_shares(sim)

    def fail_second(k):
        if k == 2:
            raise rd.BrokerError("GET /v2/positions failed: HTTP 500")

    counted(day, monkeypatch, "list_positions", before=fail_second)
    before = snapshot(sim)
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    assert_held_untouched(sim, day, dec, before)
    assert [b["key"] for b in blocks(day.journal)] == ["start-of-day:SPY"]
    assert any("start-of-day broker check failed" in m for m in alerts(day))


def test_the_re_read_happens_inside_the_action_lock(tmp_path, monkeypatch):
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    _leftover_shares(sim)
    held: list[bool] = []

    def try_lock(got):
        if rd.ACTION_LOCK.acquire(blocking=False):
            rd.ACTION_LOCK.release()
            got.append(True)
        else:
            got.append(False)

    def probe(k):  # from another thread: the lock is re-entrant for this one
        got: list[bool] = []
        t = threading.Thread(target=try_lock, args=(got,))
        t.start()
        t.join()
        held.append(not got[0])

    counted(day, monkeypatch, "list_positions", before=probe)
    check(day)
    assert held == [True, True]


def _outside_the_lock() -> bool:
    """True when another thread can take ACTION_LOCK (this one's hold is re-entrant)."""
    got: list[bool] = []

    def try_lock():
        if rd.ACTION_LOCK.acquire(blocking=False):
            rd.ACTION_LOCK.release()
            got.append(True)
        else:
            got.append(False)

    t = threading.Thread(target=try_lock)
    t.start()
    t.join()
    return got[0]


def test_a_failed_re_read_writes_the_first_blocks_outside_the_lock(tmp_path, monkeypatch):
    """The journal's lock is never waited for under the broker lock."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    today_trade(sim, day)
    _leftover_shares(sim)

    def fail_second(k):
        if k == 2:
            raise rd.BrokerError("GET /v2/positions failed: HTTP 500")

    counted(day, monkeypatch, "list_positions", before=fail_second)
    real_block = rd.block
    free: list[bool] = []

    def probed(*a, **kw):
        free.append(_outside_the_lock())
        return real_block(*a, **kw)

    monkeypatch.setattr(rd, "block", probed)
    assert check(day) is None
    assert free == [True]
    assert [b["key"] for b in blocks(day.journal)] == ["start-of-day:SPY"]


def test_the_same_findings_in_another_order_are_not_journaled_as_a_change(tmp_path,
                                                                          monkeypatch):
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=RESTART)
    for symbol in ("SPY", "QQQ"):
        cid = sent(day.journal, symbol=symbol, at=SENT_AT)
        sim.add_entry(cid, symbol=symbol)
        sim.fill(cid)
        sim.positions[symbol] += 1  # an earlier day's share beside today's
    real = day.broker.list_positions
    k = {"n": 0}

    def reversed_second():
        k["n"] += 1
        got = real()
        return got if k["n"] == 1 else list(reversed(got))

    monkeypatch.setattr(day.broker, "list_positions", reversed_second)
    found, todays, mixed = check(day)
    assert k["n"] == 2 and len(found) == 2
    assert entries(day, "run_day_start_reread") == []
    assert sorted(b["key"] for b in blocks(day.journal)) == ["start-of-day:QQQ",
                                                             "start-of-day:SPY"]
