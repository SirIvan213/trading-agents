"""The daily summary's drawdown line and the $300 alert (#334, decision 3; Phase 6 PR 6).

Synthetic journal entries only; the network is blocked (tests/conftest.py). The drawdown is
display only: nothing on the trading path reads it."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pipeline.notify as nt
from journal.log import Journal
from journal.orders import replay
from pipeline.notify import (
    DEFAULT,
    DRAWDOWN_ALERT,
    DRAWDOWN_LIMIT,
    HIGH,
    drawdown,
    summary_job,
    summary_message,
)
from tests.order_helpers import NY, approved_entry, closed_trade

DAY = datetime(2026, 12, 29, 10, 0, tzinfo=NY)


def trade(at: datetime, pnl: str, *, by: str = "auto_paper", symbol: str = "TSLA") -> list[dict]:
    """A whole closed trade approved at `at` by `by`; it closes 60 s later."""
    entries = closed_trade(at, pnl=pnl, symbol=symbol)
    entries[0]["approved_by"] = by
    return entries


def day_of(*pnls: str, by: str = "auto_paper") -> list[dict]:
    """Closed trades one hour apart, in this order."""
    out: list[dict] = []
    for n, pnl in enumerate(pnls):
        out += trade(DAY + timedelta(hours=n), pnl, by=by, symbol=f"S{n}")
    return out


def summary(entries: list[dict]):
    return summary_message(entries, replay(entries), DAY.date(), {"decisions": 1}, "done")


def dd_line(entries: list[dict]) -> str:
    (line,) = [x for x in summary(entries).body.splitlines() if x.startswith("Drawdown")]
    return line


def job(tmp_path, entries: list[dict], name: str = "j.jsonl"):
    j = Journal(tmp_path / name)
    for e in entries:
        j.append(e)
    return summary_job(j, DAY.date(), {"decisions": 1}, "done")()


def test_the_named_values_and_approver():
    assert DRAWDOWN_LIMIT == Decimal("500") and DRAWDOWN_ALERT == Decimal("300")
    from pipeline.order_flow import AUTO_PAPER_APPROVAL  # the value order_flow journals
    assert nt.AUTO_PAPER_APPROVAL == AUTO_PAPER_APPROVAL == "auto_paper"


def test_no_auto_paper_approval_yet(tmp_path):
    entries = day_of("-200.00", "-200.00", by="ivan")
    assert drawdown(entries, replay(entries)).since is None
    assert dd_line(entries) == ("Drawdown since auto_paper began: auto_paper has not "
                                "approved an order yet.")
    messages = job(tmp_path, entries)
    assert len(messages) == 1 and messages[0].priority == DEFAULT  # no alert


def test_gains_only(tmp_path):
    entries = day_of("10.00", "25.50", "4.00")
    d = drawdown(entries, replay(entries))
    assert (d.peak, d.now, d.amount, d.trades) == (Decimal("39.50"), Decimal("39.50"),
                                                   Decimal("0"), 3)
    assert dd_line(entries) == ("Drawdown since auto_paper began (2026-12-29): 0.00 of the "
                                "500 limit (peak +39.50, now +39.50, 3 closed trades).")
    assert len(job(tmp_path, entries)) == 1


def test_a_dip_below_300_is_shown_without_an_alert(tmp_path):
    entries = day_of("50.00", "-120.00", "-60.00", "30.00")
    d = drawdown(entries, replay(entries))
    assert (d.peak, d.now, d.amount) == (Decimal("50.00"), Decimal("-100.00"),
                                         Decimal("150.00"))
    assert "150.00 of the 500 limit (peak +50.00, now -100.00, 4 closed trades)" in \
        dd_line(entries)
    (m,) = job(tmp_path, entries)
    assert m.priority == DEFAULT


def test_a_drawdown_from_zero_counts_the_start_as_the_peak():
    entries = day_of("-40.00", "-35.00")
    d = drawdown(entries, replay(entries))
    assert (d.peak, d.now, d.amount) == (Decimal("0"), Decimal("-75.00"), Decimal("75.00"))


def test_exactly_300_sends_the_high_priority_alert(tmp_path):
    entries = day_of("100.00", "-150.00", "-150.00")
    assert drawdown(entries, replay(entries)).amount == Decimal("300.00")
    summary_msg, alert = job(tmp_path, entries)
    assert summary_msg.title.startswith("run_day summary")
    assert alert.priority == HIGH
    assert "300.00" in alert.body and "Consider ta-stop" in alert.body
    assert "300.00" in alert.title


def test_above_300_alerts_and_at_500_says_the_limit_is_reached(tmp_path):
    entries = day_of("-150.00", "-150.00", "-50.00")
    _, alert = job(tmp_path, entries)
    assert "350.00" in alert.body and "limit is 500" in alert.body and alert.priority == HIGH
    entries = day_of("-150.00", "-150.00", "-150.00", "-50.00")
    _, alert = job(tmp_path, entries, "j2.jsonl")
    assert "500.00" in alert.body and "reached the 500 limit" in alert.body
    assert "manual" in alert.body and "Consider ta-stop" in alert.body and alert.priority == HIGH


def test_the_alert_repeats_in_each_summary_while_at_or_above_300(tmp_path):
    entries = day_of("-150.00", "-160.00")
    j = Journal(tmp_path / "j.jsonl")
    for e in entries:
        j.append(e)
    for _ in range(2):  # two days' summaries: no dedupe across them
        messages = summary_job(j, DAY.date(), {}, "done")()
        assert len(messages) == 2 and messages[1].priority == HIGH


def test_recovery_below_300_stops_the_alert(tmp_path):
    entries = day_of("-150.00", "-160.00", "20.00")
    d = drawdown(entries, replay(entries))
    assert d.amount == Decimal("290.00")
    (m,) = job(tmp_path, entries)
    assert "290.00 of the 500 limit" in m.body


def test_trades_closed_before_auto_paper_began_are_excluded():
    before = trade(DAY - timedelta(days=3), "-400.00", by="ivan", symbol="OLD")
    after = day_of("-20.00")
    entries = before + after
    d = drawdown(entries, replay(entries))
    assert d.since == DAY and d.trades == 1 and d.amount == Decimal("20.00")


def test_ivan_approved_trades_after_the_start_count():
    entries = (day_of("-100.00")
               + trade(DAY + timedelta(hours=2), "-250.00", by="ivan", symbol="MINE"))
    d = drawdown(entries, replay(entries))
    assert d.trades == 2 and d.amount == Decimal("350.00")


def test_trades_count_in_the_order_they_closed_not_approved():
    first = trade(DAY, "-300.00", symbol="A")  # approved first, closes last
    first[-1]["at"] = (DAY + timedelta(hours=3)).isoformat()
    second = trade(DAY + timedelta(minutes=5), "200.00", symbol="B")
    entries = first + second
    d = drawdown(entries, replay(entries))
    # in close order: +200 (peak 200), then -300 (now -100): 300 down, not 100
    assert (d.peak, d.now, d.amount) == (Decimal("200.00"), Decimal("-100.00"),
                                         Decimal("300.00"))


def test_an_auto_paper_approval_still_open_starts_the_count():
    entries = approved_entry(DAY, symbol="OPEN") | {"approved_by": "auto_paper"}
    later = trade(DAY + timedelta(hours=1), "-30.00", by="ivan")
    rows = [entries] + later
    d = drawdown(rows, replay(rows))
    assert d.since == DAY and d.trades == 1 and d.amount == Decimal("30.00")


def test_an_unreadable_realized_pnl_is_unknown_never_zero(tmp_path):
    entries = day_of("-100.00", "-250.00")
    orders = replay(entries)
    cid = entries[5]["client_order_id"]  # the second trade
    orders[cid] = replace(orders[cid], realized_pnl=None)
    d = drawdown(entries, orders)
    assert d.amount is None and d.peak is None and d.now is None
    assert d.unknown == "S1 closed 2026-12-29"
    m = summary_message(entries, orders, DAY.date(), {}, "done")
    (line,) = [x for x in m.body.splitlines() if x.startswith("Drawdown")]
    assert "UNKNOWN" in line and "S1 closed 2026-12-29" in line and "Not counted as 0" in line
    assert " 0.00 " not in line and m.priority == HIGH
    assert nt.drawdown_alert(d, DAY.date()) is None  # the summary itself is high priority


def test_a_non_finite_realized_pnl_is_unknown():
    entries = day_of("-100.00")
    orders = replay(entries)
    (cid,) = orders
    orders[cid] = replace(orders[cid], realized_pnl=Decimal("NaN"))
    assert drawdown(entries, orders).unknown == "S0 closed 2026-12-29"


def test_a_journal_with_a_bad_realized_pnl_falls_back_to_the_high_priority_summary(tmp_path):
    entries = day_of("-100.00")
    entries[-1]["realized_pnl"] = "not a number"
    (m,) = job(tmp_path, entries)
    assert "could not be read" in m.body and m.priority == HIGH
    assert "Drawdown" not in m.body  # never shown as 0


def test_a_failure_costs_only_the_line(monkeypatch):
    def broken(*a, **k):
        raise TypeError("boom")
    monkeypatch.setattr(nt, "drawdown", broken)
    entries = day_of("-10.00")
    m = summary(entries)
    assert "Drawdown since auto_paper began: could not be computed (TypeError)." in m.body
    assert "Realized P&L" in m.body and m.priority == HIGH


def test_the_alert_text_survives_scrubbing():
    entries = day_of("-150.00", "-160.00")
    alert = nt.drawdown_alert(drawdown(entries, replay(entries)), DAY.date())
    assert alert is not None
    assert nt.scrub(alert.body, {}) == alert.body and nt.scrub(alert.title, {}) == alert.title
    line = nt.drawdown_line(drawdown(entries, replay(entries)))
    assert nt.scrub(line, {}) == line


def test_a_trade_approved_before_the_start_and_closed_after_it_counts():
    early = trade(DAY - timedelta(hours=1), "-80.00", by="ivan", symbol="EARLY")
    early[-1]["at"] = (DAY + timedelta(hours=2)).isoformat()  # closes after the start
    entries = early + day_of("-20.00")
    d = drawdown(entries, replay(entries))
    assert d.trades == 2 and d.amount == Decimal("100.00")


def test_a_trade_closed_exactly_at_the_start_counts():
    early = trade(DAY - timedelta(minutes=10), "-45.00", by="ivan", symbol="EDGE")
    early[-1]["at"] = DAY.isoformat()  # closed at the first auto_paper approval's time
    entries = early + day_of("5.00")
    d = drawdown(entries, replay(entries))
    assert d.trades == 2 and (d.peak, d.now, d.amount) == (Decimal("0"), Decimal("-40.00"),
                                                           Decimal("40.00"))


def test_no_trade_closed_yet_shows_zeros_with_cents():
    entries = [approved_entry(DAY, symbol="OPEN") | {"approved_by": "auto_paper"}]
    assert dd_line(entries) == ("Drawdown since auto_paper began (2026-12-29): 0.00 of the "
                                "500 limit (peak 0.00, now 0.00, 0 closed trades).")


def test_the_line_comes_before_the_variable_length_lines():
    lines = summary(day_of("-10.00")).body.splitlines()
    at = next(n for n, x in enumerate(lines) if x.startswith("Drawdown"))
    assert lines[at - 1].startswith("Realized P&L") and lines[at + 1].startswith("Tokens")
