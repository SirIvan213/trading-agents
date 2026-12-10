"""run_day without a console, and stopped by Ctrl+C or a stop signal (#298 PR 1).

On a server (systemd) stdin is not a terminal, so nobody can answer a ticket: run_day refuses
to start in approval_mode manual and alerts; a switch to manual during such a run declines
each ticket at once with an alert. Ctrl+C and SIGTERM (systemctl stop) end the run the same
way: the reconciler's last pass, alerts, a run_day_end entry, the heartbeat phase "stopped",
exit STOPPED. A restart after a crash mid-send goes through the start-of-day check and
follows the in-flight order by its client_order_id. All fakes, no network."""
from __future__ import annotations

import json
import signal
import subprocess
import sys
from datetime import timedelta

import pytest

import pipeline.order_flow as of
import pipeline.run_day as rd
from pipeline.filelock import exclusive_file_lock
from pipeline.notify import URGENT
from tests.test_auto_approve import AUTO, MANUAL, Limits
from tests.test_notify import Approving, Recording, YesTerminal, notifier
from tests.test_reconcile import (
    blocks,
    events,
    keys,  # noqa: F401  (autouse: sentinel Alpaca keys)
    sent,
)
from tests.test_run_day import LIMITS, entries, make_day
from tests.test_run_day_flatten import TUESDAY, alerts, holding, paper_day


def statuses(day):
    return [e["status"] for e in day.journal.entries()]


# ======================= no console =======================

def test_manual_without_a_console_refuses_to_start_and_alerts(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA"])
    day.console = False
    rec = Recording()
    day.notifier = notifier(rec, close_wait_s=5)
    assert LIMITS.approval_mode == "manual"
    assert rd.run_day(day, limits=LIMITS) == rd.REFUSED
    assert dec.calls == []  # no decision, no billed call
    assert "run_day_start" not in statuses(day)
    (alert,) = alerts(day)
    assert "no console" in alert and "MANUAL ACTION NEEDED" in alert
    assert "auto_paper" in alert
    (m,) = rec.got
    assert m.priority == URGENT and "no console" in m.body


def _lock_free(tmp_path) -> bool:
    with exclusive_file_lock(tmp_path / "state" / "run_day.lock", timeout_s=0):
        return True


def test_auto_paper_without_a_console_starts(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA"])
    day.console = False
    assert rd.run_day(day, limits=AUTO) == rd.OK
    assert [s for s, _ in dec.calls] == ["SA"]
    assert not any("no console" in a for a in alerts(day))


def test_manual_with_a_console_is_unchanged(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA"])
    assert day.console is True  # the default: Windows Task Scheduler's console
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    assert [s for s, _ in dec.calls] == ["SA"]


def test_a_switch_to_manual_without_a_console_declines_each_ticket_at_once(tmp_path,
                                                                           monkeypatch):
    """The run started in auto_paper; limits.json now says manual, so the real approve()
    calls run_day's `ask`, which declines at once without a console (no "yes" can come)."""
    switch = Limits(AUTO)
    monkeypatch.setattr(of, "load_checked_limits", switch)
    approving = Approving()
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA"], decisions=approving)
    day.console = False
    day.terminal = YesTerminal()  # a console that would say yes: never reached
    rec = Recording()
    day.notifier = notifier(rec, close_wait_s=5)
    switch.now = MANUAL  # the edit to limits.json, before the ticket
    assert rd.run_day(day, limits=AUTO) == rd.OK
    (outcome,) = approving.outcomes
    assert outcome.status == "declined"
    assert day.terminal.asked == []
    assert entries(day, "approved_not_sent") == []
    (msg,) = [a for a in alerts(day) if "no console" in a]
    assert "SA ticket is declined" in msg
    assert not any("BUY ticket" in m.title for m in rec.got)  # no "answer in the console"


def test_has_console_is_false_without_a_terminal(monkeypatch):
    monkeypatch.setattr(sys, "stdin", None)
    assert rd.has_console() is False

    class Closed:
        def isatty(self):
            raise ValueError("I/O operation on closed file")

    monkeypatch.setattr(sys, "stdin", Closed())
    assert rd.has_console() is False

    class Pipe:
        def isatty(self):
            return False

    monkeypatch.setattr(sys, "stdin", Pipe())
    assert rd.has_console() is False


# ======================= Ctrl+C and stop signals =======================

class Interrupted:
    """A stand-in run_decision interrupted (Ctrl+C or SIGTERM) on its first decision."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, symbol, *, before_analysts, **kw):
        before_analysts()
        self.calls += 1
        raise KeyboardInterrupt


def test_a_stop_ends_the_day_record_and_marks_the_heartbeat(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA", "SB"],
                                    decisions=Interrupted())
    rec = Recording()
    day.notifier = notifier(rec, close_wait_s=5)
    assert rd.run_day(day, limits=LIMITS) == rd.STOPPED
    (end,) = entries(day, "run_day_end")
    assert end["reason"] == "stopped (Ctrl+C or a stop signal)" and end["decisions"] == 1
    beat = json.loads(day.heartbeat_path.read_text(encoding="utf-8"))
    assert beat["phase"] == "stopped"
    assert any("run_day was stopped" in a for a in alerts(day))
    assert _lock_free(tmp_path)  # the single-instance lock is released
    assert any(m.title.startswith("run_day summary") for m in rec.got)


def test_a_stop_before_the_day_started_writes_no_day_end(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA"])

    def interrupted(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(rd, "load_checked_limits", interrupted)
    assert rd.run_day(day) == rd.STOPPED
    assert entries(day, "run_day_end") == []
    assert alerts(day) == [] and "run_day was stopped before its day started" in out


def test_a_stop_before_the_lock_never_touches_the_running_days_heartbeat(tmp_path,
                                                                         monkeypatch):
    """A second instance interrupted during start-up: it never owned the day, so it neither
    marks the heartbeat "stopped" nor alerts that run_day stopped."""
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA"])

    def interrupted(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(rd, "exclusive_file_lock", interrupted)
    assert rd.run_day(day, limits=LIMITS) == rd.STOPPED
    assert not day.heartbeat_path.exists()
    assert alerts(day) == []
    assert "run_day was stopped before its day started" in out


def test_a_stop_after_the_day_ended_writes_one_day_end(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA"])
    real = rd.Day.beat
    interrupted = []

    def beat(self, phase=None, **kw):
        if phase == "ended" and not interrupted:  # the stop lands on _end's last beat
            interrupted.append(1)
            raise KeyboardInterrupt
        return real(self, phase, **kw)

    monkeypatch.setattr(rd.Day, "beat", beat)
    assert rd.run_day(day, limits=LIMITS) == rd.STOPPED
    assert len(entries(day, "run_day_end")) == 1
    beat_file = json.loads(day.heartbeat_path.read_text(encoding="utf-8"))
    assert beat_file["phase"] == "ended"  # a day that is over never reads as stopped


def test_an_interrupted_last_pass_is_tried_again(tmp_path, monkeypatch):
    """The stop lands in close_out's final pass at the normal end: _locked_day's finally
    tries it once more, and the stop alert does not claim it was missed."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch)
    holding(sim, day, TUESDAY - timedelta(minutes=20))
    real = rd.reconcile_pass
    finals = []

    def once(d, **kw):
        if kw.get("final"):
            finals.append(1)
            if len(finals) == 1:
                raise KeyboardInterrupt
        return real(d, **kw)

    monkeypatch.setattr(rd, "reconcile_pass", once)
    assert rd.run_day(day, limits=LIMITS) == rd.STOPPED
    assert len(finals) == 2 and day.closed_out
    (msg,) = [a for a in alerts(day) if "run_day was stopped" in a]
    assert "may not have completed" not in msg


def test_a_stop_with_a_position_open_makes_the_last_pass_and_says_so(tmp_path, monkeypatch):
    start = TUESDAY.replace(hour=15, minute=20)  # inside the entry window
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch, start=start)
    holding(sim, day, start - timedelta(minutes=5))
    monkeypatch.setattr(rd, "run_decision", Interrupted())
    assert rd.run_day(day, limits=LIMITS) == rd.STOPPED
    assert day.closed_out  # the reconciler's last pass ran
    msgs = alerts(day)
    assert any("run_day exits with this still open" in m and "SPY position" in m
               for m in msgs)
    assert any("run_day was stopped" in m for m in msgs)
    assert sim.positions  # a stop never flattens: that is pipeline.flatten --now's job


def test_the_stop_signal_handler_raises_once_then_ignores(monkeypatch):
    calls = []
    monkeypatch.setattr(rd.signal, "signal", lambda sig, handler: calls.append((sig, handler)))
    with pytest.raises(KeyboardInterrupt):
        rd._stop_on_signal(signal.SIGTERM, None)
    assert calls == [(signal.SIGTERM, signal.SIG_IGN)]
    rd.install_stop_signal()
    assert calls[-1] == (signal.SIGTERM, rd._stop_on_signal)


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM to self is POSIX only")
def test_a_real_sigterm_takes_the_ctrl_c_path():
    code = ("import os, signal, time\n"
            "import pipeline.run_day as rd\n"
            "rd.install_stop_signal()\n"
            "try:\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "    time.sleep(5)\n"
            "    print('not stopped')\n"
            "except KeyboardInterrupt:\n"
            "    print('stopped')\n")
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          timeout=60, cwd=str(rd.Path(rd.__file__).resolve().parents[1]))
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "stopped"


# ======================= a restart after a crash =======================

def test_a_restart_after_a_crash_mid_send_follows_the_order_not_holds(tmp_path, monkeypatch):
    """The process died after the POST reached the broker but before `submitted` was
    journaled: the journal says `submitting`. The restart goes through the start-of-day check,
    which matches the broker's order to today's journaled send by client_order_id, so it is
    not held; the reconciler then follows the order and flattens it at the flat-by."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch)
    cid = sent(day.journal, at=TUESDAY - timedelta(hours=2), status="submitting")
    sim.add_entry(cid)
    sim.fill(cid)
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    assert not any(b["key"].startswith("start-of-day") for b in blocks(day.journal))
    got = [e["status"] for e in events(day.journal, cid)]
    assert "submitted" in got and got[-1] == "closed"
    assert sim.positions == {}


def test_a_restart_holds_for_an_order_the_journal_does_not_know(tmp_path, monkeypatch):
    """The other side: an order at the broker that no journaled send explains holds the day
    (#209, #257); nothing is closed and no decision starts."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch,
                                                  start=TUESDAY.replace(hour=10, minute=0))
    sim.add_entry("ta-" + "0" * 32)  # a ta- order this journal never sent
    assert rd.run_day(day, limits=LIMITS) == rd.HELD
    assert dec.calls == [] and sim.writes == []


def test_a_last_pass_interrupted_twice_is_reported(tmp_path, monkeypatch):
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch)
    holding(sim, day, TUESDAY - timedelta(minutes=20))
    real = rd.reconcile_pass

    def never(d, **kw):
        if kw.get("final"):
            raise KeyboardInterrupt
        return real(d, **kw)

    monkeypatch.setattr(rd, "reconcile_pass", never)
    assert rd.run_day(day, limits=LIMITS) == rd.STOPPED
    assert not day.closed_out
    (msg,) = [a for a in alerts(day) if "run_day was stopped" in a]
    assert "may not have completed" in msg
