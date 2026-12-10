"""#332: one bad beat never ends run_day's heartbeat thread, nor pages "stale heartbeat".

Day.beat never raises (it says why a beat was not written); the heartbeat thread (_Pulse) logs
a failed beat once, keeps beating, and alerts once after PULSE_ALERT_AFTER failures in a row.
The thread is driven beat by beat on the fake clock, and the watchdog's own assess() looks at
the heartbeat file just before each beat, when it is oldest. Tmp state folder; no network, no
billed call, no broker.
"""
from __future__ import annotations

import time as real_time
from types import SimpleNamespace

import pytest

import pipeline.run_day as rd
import pipeline.watchdog as wd
from tests.test_run_day import LIMITS, make_day
from tests.test_watchdog import TUE, assess

PERIOD = 30.0  # the real HEARTBEAT_S


def alerts(day) -> list[dict]:
    return [e for e in day.journal.entries() if e["status"] == "run_day_alert"]


class FlakyClock:
    """The day's clock, raising on the calls it is armed for."""

    def __init__(self, clock) -> None:
        self.clock = clock
        self.armed = 0

    def __call__(self):
        if self.armed:
            self.armed -= 1
            raise RuntimeError("clock read failed")
        return self.clock()


class FlakyWriter:
    """atomic_write_text, raising `exc` while armed."""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc
        self.armed = 0
        self.real = rd.atomic_write_text

    def __call__(self, path, text):
        if self.armed:
            self.armed -= 1
            raise self.exc
        return self.real(path, text)


class Ticks:
    """_Pulse's stop event, one beat at a time on the fake clock. Before each beat the clock
    moves one period and the watchdog assesses the file (it is then at its oldest); `fail`
    arms the fault for the beats it names (1-based)."""

    def __init__(self, day, clock, beats: int, fault, fail: set[int]) -> None:
        self.day, self.clock, self.beats, self.fault, self.fail = day, clock, beats, fault, fail
        self.n = 0
        self.findings: list[object] = []
        self.alerted: list[int] = []  # the alerts journaled so far, at each look

    def wait(self, period: float) -> bool:
        if self.n == self.beats:
            return True  # stopped
        self.n += 1
        assert period == PERIOD
        self.clock.advance(period)
        self.findings.append(assess(self.clock(), wd.read_heartbeat(self.day.heartbeat_path)))
        self.alerted.append(len(alerts(self.day)))
        if self.n in self.fail:
            self.fault.armed = 1
        return False


def drive(day, clock, beats: int, fault, fail: set[int]) -> Ticks:
    """Run the real _Pulse loop synchronously for `beats` beats."""
    pulse = rd._Pulse(day)
    ticks = Ticks(day, clock, beats, fault, fail)
    pulse._stop_event = ticks
    pulse.run()
    return ticks


def a_day(tmp_path, monkeypatch, fault_kind: str):
    day, clock, _dec, out = make_day(tmp_path, monkeypatch, start=TUE)
    monkeypatch.setattr(rd, "HEARTBEAT_S", PERIOD)
    day.pulse_s = PERIOD
    if fault_kind == "clock":
        fault = FlakyClock(clock)
        day.clock = fault
    else:
        exc = {"type": TypeError("not serializable"), "value": ValueError("bad text"),
               "os": OSError("disk full")}[fault_kind]
        fault = FlakyWriter(exc)
        monkeypatch.setattr(rd, "atomic_write_text", fault)
    assert day.beat("cycle scan") is None  # the file the pulse keeps fresh
    return day, clock, out, fault


# ======================= Day.beat =======================

@pytest.mark.parametrize("fault_kind", ["clock", "type", "value", "os"])
def test_beat_never_raises_says_why_and_leaves_the_last_file(tmp_path, monkeypatch, fault_kind):
    day, clock, _out, fault = a_day(tmp_path, monkeypatch, fault_kind)
    before = wd.read_heartbeat(day.heartbeat_path)
    clock.advance(PERIOD)
    fault.armed = 1
    why = day.beat()
    assert why is not None and why.split(":")[0] in {"RuntimeError", "TypeError",
                                                     "ValueError", "OSError"}
    assert wd.read_heartbeat(day.heartbeat_path) == before  # not rewritten, not damaged
    assert list(day.state_dir.glob("*.tmp")) == []  # no temp file left behind
    assert day.beat() is None  # the next beat writes
    assert wd.read_heartbeat(day.heartbeat_path)["at"] == clock().isoformat()


def test_a_beat_on_the_main_thread_that_fails_never_stops_the_caller(tmp_path, monkeypatch):
    """Before #332 a non-OSError from the write raised into whichever thread beat: on the main
    thread that ended the day as an unexpected error."""
    day, clock, _out, fault = a_day(tmp_path, monkeypatch, "type")
    fault.armed = 1
    assert day.beat("deciding SA", within_s=1500) is not None
    assert day.phase == "deciding SA" and day.progress == (clock(), 1500.0)


# ======================= the heartbeat thread =======================

@pytest.mark.parametrize("fault_kind", ["clock", "type", "value", "os"])
@pytest.mark.parametrize("fail", [{2}, {2, 4}, {2, 5}, {3}])
def test_a_single_bad_beat_never_pages_and_never_alerts(tmp_path, monkeypatch, fault_kind,
                                                        fail):
    """One bad beat (or several, never two in a row): the thread keeps beating, the watchdog
    never sees a stale heartbeat, nothing is alerted; each failure and recovery is logged."""
    day, clock, out, fault = a_day(tmp_path, monkeypatch, fault_kind)
    ticks = drive(day, clock, 6, fault, fail)
    assert ticks.findings == [None] * 6  # never stale, at the file's oldest
    body = wd.read_heartbeat(day.heartbeat_path)
    assert body["at"] == clock().isoformat()  # the last beat wrote: the thread lived on
    assert alerts(day) == []
    assert sum("heartbeat not written" in line for line in out) == len(fail)
    assert sum("heartbeat written again" in line for line in out) == len(fail)


def test_a_failing_heartbeat_alerts_once_per_streak(tmp_path, monkeypatch):
    """Five failed beats in a row: logged once, alerted once (at the second, before the
    watchdog can see a stale heartbeat), then the watchdog reports it, the safe direction. It
    writes again, then a second streak alerts again."""
    day, clock, out, fault = a_day(tmp_path, monkeypatch, "type")
    ticks = drive(day, clock, 12, fault, {2, 3, 4, 5, 6, 9, 10, 11, 12})
    assert [f.key if f else None for f in ticks.findings] == [
        None, None, None, None, "stale", "stale", "stale", None, None, None, None, "stale"]
    assert ticks.alerted == [0, 0, 0, 1, 1, 1, 1, 1, 1, 1, 2, 2]  # each before any page
    got = alerts(day)
    assert len(got) == 2
    assert all(f"last {rd.PULSE_ALERT_AFTER} beats failed" in a["message"] for a in got)
    assert all("still running" in a["message"] and a["error"].startswith("TypeError")
               for a in got)
    assert sum("heartbeat not written" in line for line in out) == 2
    assert sum("written again after 5 failed" in line for line in out) == 1
    assert wd.read_heartbeat(day.heartbeat_path)["at"] != clock().isoformat()  # still failing


def test_the_alert_comes_before_the_watchdog_can_page_and_never_on_one_beat():
    assert rd.PULSE_ALERT_AFTER >= 2
    assert rd.PULSE_ALERT_AFTER * rd.HEARTBEAT_S < wd.HEARTBEAT_STALE_S


def test_a_recovery_log_that_fails_still_resets_the_streak(tmp_path, monkeypatch):
    """Review: the count is the beat's, never the log line's. A recovery that cannot be logged
    still resets it, so the next streak logs once and alerts once, on time."""
    day, clock, out, fault = a_day(tmp_path, monkeypatch, "value")

    def write(line: str) -> None:
        if "written again" in line:
            raise RuntimeError("console gone")
        out.append(line)

    day.write = write
    ticks = drive(day, clock, 8, fault, {2, 3, 6, 7})
    assert ticks.alerted == [0, 0, 0, 1, 1, 1, 1, 2]  # after the 2nd failure of each streak
    assert sum("heartbeat not written" in line for line in out) == 2


def test_a_logger_that_raises_never_ends_the_thread(tmp_path, monkeypatch):
    day, clock, _out, fault = a_day(tmp_path, monkeypatch, "value")

    def broken(_line: str) -> None:
        raise RuntimeError("console gone")

    day.write = broken
    ticks = drive(day, clock, 6, fault, {2, 3, 4})
    assert ticks.n == 6
    assert wd.read_heartbeat(day.heartbeat_path)["at"] == clock().isoformat()


def test_the_real_thread_survives_a_beat_that_raises(tmp_path, monkeypatch):
    """Belt and braces: even a beat() that raises (it never should) leaves the real thread
    beating."""
    day, clock, out, _fault = a_day(tmp_path, monkeypatch, "value")
    day.pulse_s = 0.01
    real = rd.Day.beat
    calls = {"n": 0}

    def raises_once(self, phase=None, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyError("boom")
        return real(self, phase, **kw)

    monkeypatch.setattr(rd.Day, "beat", raises_once)
    clock.advance(PERIOD)
    pulse = rd._Pulse(day)
    pulse.start()
    try:
        deadline = real_time.monotonic() + 10
        while real_time.monotonic() < deadline:
            body = wd.read_heartbeat(day.heartbeat_path)
            if isinstance(body, dict) and body.get("at") == clock().isoformat():
                break
            real_time.sleep(0.01)
        else:
            raise AssertionError("the heartbeat thread never wrote after the bad beat")
        assert pulse.is_alive() and calls["n"] >= 2
    finally:
        pulse.stop()
    assert any("heartbeat not written (KeyError" in line for line in out)


# ======================= the rest of run_day =======================

def test_a_day_whose_heartbeat_never_writes_still_runs_and_ends(tmp_path, monkeypatch):
    """Before #332 a non-OSError from the write, raised on the main thread, ended the day as
    an unexpected error. Now the day runs to its normal end, and the last beat says why the
    file may look stale."""
    day, clock, _dec, out = make_day(tmp_path, monkeypatch, universe=["SA"])

    def never(path, text):
        raise TypeError("not serializable")

    monkeypatch.setattr(rd, "atomic_write_text", never)
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    assert not any("unexpected error" in a["message"] for a in alerts(day))
    (end,) = [e for e in day.journal.entries() if e["status"] == "run_day_end"]
    assert not end["reason"].startswith("error")
    assert any("the last heartbeat (ended) was not written (TypeError" in line
               for line in out)


def test_a_reconcile_pass_whose_start_beat_fails_still_runs(tmp_path, monkeypatch):
    """The pass goes ahead (as with an OSError before #332): a reconciler that stopped
    whenever the heartbeat file could not be written would also stop flattening at the
    flat-by. The heartbeat thread alerts the failing writes; the watchdog pages them."""
    day, clock, _dec, _out = make_day(tmp_path, monkeypatch, start=TUE)
    passes: list[bool] = []
    day.reconciler = SimpleNamespace(
        pass_once=lambda final=False: passes.append(final) or {"complete": True})
    monkeypatch.setattr(rd, "atomic_write_text", FlakyWriter(ValueError("bad text")))
    rd.atomic_write_text.armed = 2  # the pass's start beat and its end beat
    assert rd.reconcile_pass(day) is True
    assert passes == [False] and day.reconciled_at == clock()
    assert not wd.read_heartbeat(day.heartbeat_path)  # never written
