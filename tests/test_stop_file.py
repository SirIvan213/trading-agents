"""The emergency STOP file (#298 PR 2): while config/STOP exists, the real limits say
trading_enabled false, so risk_check refuses every new order (the kill switch, #32), and
run_day starts no decision (no tokens spent). It only turns trading off; deleting it is the
undo. The reconciler and the flat-by are unaffected. tests/config_guard.py points STOP_FILE at
a fresh temporary path per test. No network."""
from __future__ import annotations

import json
import sys
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

import pipeline.run_day as rd
import tools.config as tc
from agents.orchestrator import load_checked_limits
from journal.log import APPROVED, Journal
from tests.test_auto_approve import (
    AUTO,
    EXAMPLE_LIMITS,
    T0,
    Console,
    at,
    auto_approve,
    events_clear,
    plan,
    propose,
    proposed,
    quotes_at,
    sealed_ledger,
)
from tests.test_notify import Recording, notifier
from tests.test_reconcile import keys  # noqa: F401  (autouse: sentinel Alpaca keys)
from tests.test_run_day import LIMITS, NY, entries, make_day
from tests.test_run_day_flatten import TUESDAY, alerts, holding, paper_day

SYMS = ["SA", "SB", "SC", "SD"]


def set_stop(text: str = "") -> None:
    tc.STOP_FILE.write_text(text, encoding="utf-8")


def real_config(tmp_path, monkeypatch, **over) -> None:
    monkeypatch.setattr(tc, "CONFIG_DIR", tmp_path)
    (tmp_path / "limits.json").write_text(json.dumps({**EXAMPLE_LIMITS, **over}),
                                          encoding="utf-8")


# ======================= the loader =======================

def test_no_stop_file_leaves_the_limits_alone(tmp_path, monkeypatch):
    real_config(tmp_path, monkeypatch)
    assert tc.stop_file_set() is False
    assert tc.load_limits().trading_enabled is True


@pytest.mark.parametrize("text", ["", "STOP", "trading_enabled true", "{not json"])
def test_a_stop_file_turns_trading_off_whatever_it_says(tmp_path, monkeypatch, text):
    real_config(tmp_path, monkeypatch)
    before = tc.load_limits()
    set_stop(text)
    after = tc.load_limits()
    assert after.trading_enabled is False
    assert replace(after, trading_enabled=True) == before  # nothing else changes


def test_a_stop_directory_also_counts(tmp_path, monkeypatch):
    real_config(tmp_path, monkeypatch)
    tc.STOP_FILE.mkdir()
    assert tc.load_limits().trading_enabled is False


def test_an_unreadable_stop_path_counts_as_set(monkeypatch):
    def denied(path, *a, **k):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(tc, "os", SimpleNamespace(lstat=denied))  # tools.config's os only
    assert tc.stop_file_set() is True


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_a_link_to_nothing_counts_as_set():
    tc.STOP_FILE.symlink_to(tc.STOP_FILE.parent / "missing")
    assert tc.stop_file_set() is True


def test_the_stop_file_never_turns_trading_on(tmp_path, monkeypatch):
    real_config(tmp_path, monkeypatch, trading_enabled=False)
    assert tc.load_limits().trading_enabled is False
    set_stop()
    assert tc.load_limits().trading_enabled is False


def test_an_explicit_path_reads_only_that_file(tmp_path, monkeypatch):
    set_stop()
    assert tc.load_limits(tc.CONFIG_DIR / "limits.example.json").trading_enabled is True


def test_deleting_it_is_the_undo_on_the_next_read(tmp_path, monkeypatch):
    real_config(tmp_path, monkeypatch)
    set_stop()
    assert load_checked_limits().trading_enabled is False  # each ticket reads it fresh
    tc.STOP_FILE.unlink()
    assert load_checked_limits().trading_enabled is True


# ======================= the kill switch, through the real loaders =======================

def test_stop_refuses_a_new_entry_before_any_answer(tmp_path, monkeypatch):
    real_config(tmp_path, monkeypatch, approval_mode="auto_paper")
    journal = Journal(tmp_path / "j.jsonl")
    set_stop()
    led = sealed_ledger()
    console = Console()
    p = propose(led, "plan-1", journal=journal, clock=at(T0), quotes=quotes_at(T0),
                events=events_clear())
    out, approver = auto_approve(p, led, journal, console=console)
    assert out.status == "no_order" and "kill switch" in (out.reason or "")
    assert console.lines == [] and approver.last_answer is None


def test_stop_set_after_the_ticket_refuses_it_at_the_re_check(tmp_path, monkeypatch):
    real_config(tmp_path, monkeypatch, approval_mode="auto_paper")
    journal = Journal(tmp_path / "j.jsonl")
    led = sealed_ledger()
    p = proposed(led, journal)
    set_stop()
    out, approver = auto_approve(p, led, journal)
    assert approver.last_answer == "yes"  # answered; the re-check still refuses
    assert out.status == "refused_after_approval" and "kill switch" in out.reason
    assert APPROVED not in [e["status"] for e in journal.entries()]


def test_stop_set_after_the_approval_blocks_the_send(tmp_path, monkeypatch):
    from pipeline.order_flow import check_before_send
    real_config(tmp_path, monkeypatch, approval_mode="auto_paper")
    journal = Journal(tmp_path / "j.jsonl")
    led = sealed_ledger()
    out, _ = auto_approve(proposed(led, journal), led, journal)
    assert out.status == APPROVED
    now = T0 + timedelta(seconds=25)
    assert check_before_send(out.recheck, journal=journal, now=now)["verdict"] == "PASS"
    set_stop()  # after the approval, before the send
    verdict = check_before_send(out.recheck, journal=journal, now=now)
    assert verdict["verdict"] == "BLOCK"
    assert any("kill switch" in r for r in verdict["reasons"])


def test_after_deleting_it_auto_paper_approves_again(tmp_path, monkeypatch):
    real_config(tmp_path, monkeypatch, approval_mode="auto_paper")
    journal = Journal(tmp_path / "j.jsonl")
    set_stop()
    tc.STOP_FILE.unlink()
    led = sealed_ledger(symbol="AAPL", plans=[plan(symbol="AAPL")])
    out, _ = auto_approve(proposed(led, journal), led, journal)
    assert out.status == APPROVED


# ======================= run_day =======================

def test_stop_before_the_day_starts_no_decision_and_alerts_once(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=SYMS)
    set_stop()
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    assert dec.calls == []
    stops = [a for a in alerts(day) if "new entries are stopped" in a]
    assert len(stops) == 1 and "config/STOP" in stops[0]
    assert entries(day, "run_day_end")[-1]["reason"] == "entry window closed"


def test_stop_mid_day_stops_decisions_and_deleting_it_resumes_them(tmp_path, monkeypatch):
    many = [f"S{c}" for c in "ABCDEFGHIJKL"]  # more than fit before 10:00
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=many, minutes=1)
    rec = Recording()
    day.notifier = notifier(rec, close_wait_s=5)
    on, off = (clock().replace(hour=10, minute=0), clock().replace(hour=11, minute=0))
    real_sleep = clock.sleep

    def sleep(s):
        real_sleep(s)
        if on <= clock() < off and not tc.STOP_FILE.exists():
            set_stop()
        elif clock() >= off and tc.STOP_FILE.exists():
            tc.STOP_FILE.unlink()

    day.sleep = sleep
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    times = [t for _, t in dec.calls]
    assert times and not any(on + timedelta(minutes=5) <= t < off for t in times)
    assert any(t < on for t in times) and any(t >= off for t in times)
    assert len([a for a in alerts(day) if "new entries are stopped" in a]) == 1
    assert out.count("new entries are allowed again: decisions resume") == 1
    assert sum(m.title == "run_day: entries resume" for m in rec.got) == 1


class StopsAfterFirst:
    """A stand-in run_decision: the first decision creates STOP while it runs."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, symbol, *, before_analysts, **kw):
        before_analysts()
        self.calls.append(symbol)
        set_stop()
        return SimpleNamespace(outcome=SimpleNamespace(status="pass", reason=None),
                               record_error=None, ledger_run_id=f"run-{symbol}")


def test_stop_set_during_a_decision_stops_the_next_one_in_the_same_cycle(tmp_path,
                                                                         monkeypatch):
    dec = StopsAfterFirst()
    day, clock, _, out = make_day(tmp_path, monkeypatch, universe=SYMS, decisions=dec)
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    assert dec.calls == ["SA"]  # SB, the cycle's second candidate, never starts
    assert len([a for a in alerts(day) if "new entries are stopped" in a]) == 1


def test_trading_enabled_false_in_a_fresh_read_also_stops_decisions(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=SYMS)
    day.limits_now = lambda: replace(AUTO, trading_enabled=False)
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    assert dec.calls == []
    (msg,) = [a for a in alerts(day) if "new entries are stopped" in a]
    assert "trading_enabled is not true" in msg


def test_an_unreadable_limits_config_stops_decisions(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=SYMS)

    def broken():
        raise ValueError("limits config is invalid")

    day.limits_now = broken
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    assert dec.calls == []
    assert any("the limits config cannot be read" in a for a in alerts(day))


def test_a_fresh_read_that_allows_trading_changes_nothing(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA"])
    day.limits_now = lambda: LIMITS
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    assert [s for s, _ in dec.calls] == ["SA"]
    assert not any("new entries" in a for a in alerts(day))


def test_stop_never_keeps_the_reconciler_from_flattening_at_the_flat_by(tmp_path,
                                                                        monkeypatch):
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch)
    holding(sim, day, TUESDAY - timedelta(minutes=20))
    set_stop()
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    assert sim.positions == {}  # flattened at the flat-by, STOP or not
    assert clock().astimezone(NY) >= TUESDAY.replace(minute=55)
