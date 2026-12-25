"""#304: the watchdog reports a hung run_day main thread, never a normal wait.

run_day's main thread stamps its progress (progress_at, progress_within_s) in the heartbeat at
each step; the heartbeat and reconciler threads never do. Fake clock, tmp state folder; no
network, no billed call, no broker.
"""
from __future__ import annotations

import threading
import time as real_time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import pipeline.run_day as rd
import pipeline.watchdog as wd
from pipeline.notify import DEFAULT, URGENT
from tests.test_notify import Recording
from tests.test_run_day import LIMITS, Decisions, make_day
from tests.test_watchdog import HOURS, NY, TUE, Pings, assess, hb, once, write_hb

MONDAY_0930 = datetime(2026, 11, 23, 9, 30, tzinfo=NY)


def stamped(at, since, within, **kw):
    return hb(at, progress_at=since.isoformat(), progress_within_s=within, **kw)


# ======================= assess =======================

def test_progress_within_its_bound_is_quiet_past_it_is_hung_and_urgent():
    fresh = TUE - timedelta(seconds=10)  # the heartbeat thread keeps the file fresh
    assert assess(TUE, stamped(fresh, TUE - timedelta(seconds=1500), 1500,
                               phase="deciding SA")) is None
    f = assess(TUE, stamped(fresh, TUE - timedelta(seconds=1501), 1500, phase="deciding SA"))
    assert f.key == "hung" and f.fail and f.message.priority == URGENT
    assert '"deciding SA"' in f.message.body and "25 min" in f.message.body
    assert "MANUAL ACTION NEEDED" in f.message.body
    assert "reconciler is current" not in f.message.body  # no broker: not claimed


@pytest.mark.parametrize("extra", [
    {},  # a run_day from before #304
    {"progress_at": None, "progress_within_s": 60},
    {"progress_at": "not a time", "progress_within_s": 60},
    {"progress_at": "2026-11-24T08:00:00", "progress_within_s": 60},  # no zone
    {"progress_at": "2026-11-24T08:00:00-05:00"},
    {"progress_at": "2026-11-24T08:00:00-05:00", "progress_within_s": True},
    {"progress_at": "2026-11-24T08:00:00-05:00", "progress_within_s": "60"},
    {"progress_at": "2026-11-24T08:00:00-05:00", "progress_within_s": 0},
    {"progress_at": "2026-11-24T08:00:00-05:00", "progress_within_s": -5},
    {"progress_at": "2026-11-24T08:00:00-05:00", "progress_within_s": float("nan")},
])
def test_no_usable_stamp_gets_no_hung_check(extra):
    assert assess(TUE, hb(TUE - timedelta(seconds=10), **extra)) is None


@pytest.mark.parametrize("within", [10 ** 9, float("inf"), 10 ** 400])  # 10**400: no float
def test_a_huge_bound_is_capped_at_an_hour(within):
    fresh = TUE - timedelta(seconds=10)
    assert assess(TUE, stamped(fresh, TUE - timedelta(seconds=wd.PROGRESS_MAX_S),
                               within)) is None
    f = assess(TUE, stamped(fresh, TUE - timedelta(seconds=wd.PROGRESS_MAX_S + 1), within))
    assert f.key == "hung"


def test_a_stale_heartbeat_or_reconciler_is_reported_first():
    since = TUE - timedelta(hours=1)
    old = TUE - timedelta(seconds=91)
    assert assess(TUE, stamped(old, since, 60)).key == "stale"
    fresh = TUE - timedelta(seconds=10)
    stale_rc = (TUE - timedelta(seconds=121)).isoformat()
    assert assess(TUE, stamped(fresh, since, 60, reconciled_at=stale_rc)).key == "reconciler"


def test_with_a_current_reconciler_hung_says_it_still_watches():
    fresh = TUE - timedelta(seconds=10)
    f = assess(TUE, stamped(fresh, TUE - timedelta(seconds=700), 600,
                            reconciled_at=fresh.isoformat()))
    assert f.key == "hung" and "reconciler is current" in f.message.body


def test_a_pass_under_way_never_hides_a_hung_main_thread():
    fresh = TUE - timedelta(seconds=10)
    busy = stamped(fresh, TUE - timedelta(seconds=700), 600,
                   reconciled_at=(TUE - timedelta(seconds=200)).isoformat(),
                   reconcile_pass_started_at=(TUE - timedelta(seconds=60)).isoformat())
    f = assess(TUE, busy)
    assert f.key == "hung"
    assert "reconciler is current" not in f.message.body  # its last pass is 200 s old


def test_hung_is_quiet_outside_the_window_and_once_ended():
    stuck = stamped(TUE - timedelta(seconds=10), TUE - timedelta(hours=2), 60)
    assert assess(TUE.replace(hour=16, minute=30), stuck) is None
    assert assess(TUE, {**stuck, "phase": "ended"}) is None


# ======================= one run =======================

def test_a_hung_main_thread_alerts_then_its_recovery_says_so(tmp_path):
    state, rec, pings = tmp_path / "state", Recording(), Pings()
    write_hb(state, stamped(TUE - timedelta(seconds=5), TUE - timedelta(minutes=40), 1500,
                            phase="deciding SA"))
    (f,) = once(state, TUE, sender=rec, pinger=pings)
    assert f.key == "hung"
    write_hb(state, stamped(TUE + timedelta(minutes=2), TUE + timedelta(minutes=2), 150))
    assert once(state, TUE + timedelta(minutes=2), sender=rec, pinger=pings) == []
    assert [m.priority for m in rec.got] == [URGENT, DEFAULT]
    assert rec.got[0].title == "run_day's main thread looks hung"
    assert "main thread made no progress" in rec.got[1].body
    assert pings.got == [True, False]


# ======================= the bounds =======================

def test_the_cap_is_above_every_bound_run_day_writes():
    from pipeline.budget import MAX_UNIVERSE
    longest_plan_age = 900  # tools.config: max_plan_age_s is an integer from 1 to 900
    assert wd.PROGRESS_MAX_S >= longest_plan_age + rd.DECISION_MARGIN_S
    largest_scan = rd.SCAN_BASE_S + rd.SCAN_PER_SYMBOL_S * MAX_UNIVERSE
    for bound in (rd.START_WITHIN_S, largest_scan, rd.WATCH_WITHIN_S,
                  rd.HEARTBEAT_S + rd.PROGRESS_MARGIN_S, rd.PROGRESS_MARGIN_S,
                  rd.CALENDAR_WITHIN_S):
        assert 0 < bound <= wd.PROGRESS_MAX_S
    # a wait stamps at every heartbeat: its bound leaves room for a late one
    assert rd.HEARTBEAT_S + rd.PROGRESS_MARGIN_S >= 2 * rd.HEARTBEAT_S
    # a watching-until-flat round: its own pass may wait on the thread's flat-by pass, each
    # up to PASS_RUNNING_S, then a poll's sleep, with room for its broker reads
    assert rd.WATCH_WITHIN_S >= 2 * wd.PASS_RUNNING_S + rd.RECONCILE_POLL_S + 60


def test_the_scan_bound_grows_with_the_universe(tmp_path, monkeypatch):
    day, _clock, _dec, _out = make_day(tmp_path, monkeypatch, universe=["SA", "SB"])
    assert rd.scan_within_s(day) == rd.SCAN_BASE_S + 2 * rd.SCAN_PER_SYMBOL_S


# ======================= the real run_day =======================

def test_only_the_main_thread_stamps_progress(tmp_path, monkeypatch):
    """The heartbeat thread and the reconciler call beat() without within_s: the file stays
    fresh, the stamp does not move, so a hung main thread is not hidden."""
    day, clock, _dec, _out = make_day(tmp_path, monkeypatch, start=TUE)
    day.beat("deciding SA", within_s=1500)
    first = wd.read_heartbeat(day.heartbeat_path)
    clock.advance(1600)
    day.beat()  # what _Pulse and reconcile_pass do
    body = wd.read_heartbeat(day.heartbeat_path)
    assert body["at"] == clock().isoformat()
    assert body["progress_at"] == first["progress_at"] == TUE.isoformat()
    assert body["progress_within_s"] == 1500
    assert assess(clock(), body).key == "hung"


@pytest.mark.parametrize("bad", ["soon", "1500", float("nan"), float("inf"), 0, -5, True,
                                 10 ** 400])
def test_a_bound_that_cannot_be_stamped_keeps_the_last_stamp_and_the_heartbeat(
        tmp_path, monkeypatch, bad):
    """A stamp that cannot be set never stops a heartbeat: the file is rewritten, and the last
    good stamp stays and ages, so a main thread that cannot stamp is still reported."""
    day, clock, _dec, _out = make_day(tmp_path, monkeypatch, start=TUE)
    day.beat("deciding SA", within_s=1500)
    clock.advance(1600)
    day.beat("deciding SB", within_s=bad)
    body = wd.read_heartbeat(day.heartbeat_path)
    assert body["at"] == clock().isoformat() and body["phase"] == "deciding SB"
    assert body["progress_at"] == TUE.isoformat() and body["progress_within_s"] == 1500
    assert assess(clock(), body).key == "hung"


def test_a_clock_that_fails_while_stamping_never_stops_the_heartbeat(tmp_path, monkeypatch):
    day, clock, _dec, _out = make_day(tmp_path, monkeypatch, start=TUE)
    day.beat("deciding SA", within_s=1500)
    clock.advance(60)
    calls = {"n": 0}
    real = day.clock

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:  # the stamp's own read of the clock
            raise OSError("clock")
        return real()

    day.clock = flaky
    day.beat("deciding SB", within_s=1500)
    assert calls["n"] == 2  # the stamp's read failed, the heartbeat's own read did not
    body = wd.read_heartbeat(day.heartbeat_path)
    assert body["at"] == clock().isoformat() and body["progress_at"] == TUE.isoformat()


@pytest.mark.parametrize("stored", [("not a time", 1500.0), (TUE, "x"), (TUE,), 42,
                                    (TUE, float("nan")), (TUE, "1500"), (TUE, True)])
def test_a_corrupt_stored_stamp_is_left_out_never_the_heartbeat(tmp_path, monkeypatch, stored):
    day, clock, _dec, _out = make_day(tmp_path, monkeypatch, start=TUE)
    day.progress = stored
    day.beat("deciding SA")
    body = wd.read_heartbeat(day.heartbeat_path)
    assert body["at"] == clock().isoformat() and body["phase"] == "deciding SA"
    assert "progress_at" not in body and "progress_within_s" not in body


def test_a_day_without_a_progress_field_still_beats(tmp_path):
    """Day.beat on an object with no `progress` attribute at all (a pre-#304 shape, as the UI's
    own fixture once was) writes the heartbeat without a stamp."""
    fake = SimpleNamespace(phase="starting", budget=None, clock=lambda: TUE,
                           state_dir=tmp_path, heartbeat_path=tmp_path / "hb.json")
    assert rd.Day.beat(fake, "deciding SA") is None
    body = wd.read_heartbeat(tmp_path / "hb.json")
    assert body["phase"] == "deciding SA" and "progress_at" not in body


def test_a_reconcile_pass_never_stamps_progress(tmp_path, monkeypatch):
    """The reconciler thread's pass rewrites the heartbeat (its start and end) but never the
    main thread's progress."""
    day, clock, _dec, _out = make_day(tmp_path, monkeypatch, start=TUE)
    day.beat("deciding SA", within_s=1500)
    clock.advance(1600)
    day.reconciler = SimpleNamespace(pass_once=lambda final=False: {"complete": True})
    assert rd.reconcile_pass(day)
    body = wd.read_heartbeat(day.heartbeat_path)
    assert body["reconciled_at"] == clock().isoformat()
    assert body["progress_at"] == TUE.isoformat()
    f = assess(clock(), body)
    assert f.key == "hung" and "reconciler is current" in f.message.body


def test_watching_until_flat_stamps_progress_when_its_reads_fail(tmp_path, monkeypatch):
    """A round that raises (the broker cannot be read) still stamps after its sleep, so a
    failing watch is never reported as a hung one."""
    day, clock, _dec, _out = make_day(tmp_path, monkeypatch,
                                      start=TUE.replace(hour=15, minute=59, second=10))
    day.reconcile_thread = SimpleNamespace(is_alive=lambda: True, stop=lambda: None)

    def unreadable(broker):
        raise RuntimeError("broker down")

    monkeypatch.setattr(rd, "still_open", unreadable)
    stamps: list[tuple[datetime, float]] = []
    real = rd.Day.beat

    def spy(self, phase=None, **kw):
        why = real(self, phase, **kw)
        if "within_s" in kw:
            stamps.append((self.clock(), kw["within_s"]))
        return why

    monkeypatch.setattr(rd.Day, "beat", spy)
    rd.watch_until_flat(day, TUE.date())
    assert len(stamps) >= 3  # the start, then after each failed round's sleep
    assert all(w == rd.WATCH_WITHIN_S for _t, w in stamps)
    assert all((b - a).total_seconds() <= rd.WATCH_WITHIN_S
               for (a, _), (b, _) in zip(stamps, stamps[1:], strict=False))


class Hangs(Decisions):
    """The first decision hangs after it is counted, until released (a call that never
    returns); later ones are quick."""

    def __init__(self, clock) -> None:
        super().__init__(clock)
        self.inside = threading.Event()
        self.release = threading.Event()

    def __call__(self, symbol, *, before_analysts, ask, broker=None, **kw):
        before_analysts()
        self.calls.append((symbol, self.clock()))
        if len(self.calls) == 1:
            self.inside.set()
            assert self.release.wait(30)
        return SimpleNamespace(outcome=SimpleNamespace(status="pass", reason=None),
                               record_error=None, ledger_run_id=f"run-{symbol}")


def _pulse_caught_up(day, clock) -> dict:
    """The heartbeat once the background thread has written it at the clock's time."""
    deadline = real_time.monotonic() + 10
    while real_time.monotonic() < deadline:
        body = wd.read_heartbeat(day.heartbeat_path)
        if isinstance(body, dict) and body.get("at") == clock().isoformat():
            return body
        real_time.sleep(0.01)
    raise AssertionError("the heartbeat thread never wrote at the clock's time")


def test_a_hung_decision_is_reported_while_the_heartbeat_stays_fresh(tmp_path, monkeypatch):
    day, clock, dec, _out = make_day(tmp_path, monkeypatch, universe=["SA"],
                                     start=MONDAY_0930, decisions=Hangs(None))
    dec.clock = clock  # make_day builds the clock
    day.pulse_s = 0.01  # the real heartbeat thread, beating fast
    codes: list[int] = []
    runner = threading.Thread(target=lambda: codes.append(rd.run_day(day, limits=LIMITS)),
                              daemon=True)
    runner.start()
    try:
        assert dec.inside.wait(10)  # the main thread is inside the decision now
        bound = LIMITS.max_plan_age_s + rd.DECISION_MARGIN_S
        clock.advance(bound)  # a slow decision, still within its bound
        body = _pulse_caught_up(day, clock)
        assert body["phase"] == "deciding SA" and body["progress_within_s"] == bound
        assert assess(clock(), body) is None
        clock.advance(2)  # past it: hung, though the heartbeat is fresh
        body = _pulse_caught_up(day, clock)
        f = assess(clock(), body)
        assert f is not None and f.key == "hung" and '"deciding SA"' in f.message.body
    finally:
        dec.release.set()
        runner.join(10)
    assert codes == [rd.OK]  # released: the day goes on and ends normally


def test_a_whole_day_of_idle_waits_is_never_reported(tmp_path, monkeypatch):
    """One symbol, decided once: the rest of the day is waits between cycles. The heartbeat
    is assessed at every sleep, the moment just before the main thread stamps again: never a
    finding, in any phase, from the scan to the end of the entry window."""
    day, clock, _dec, _out = make_day(tmp_path, monkeypatch, universe=["SA"],
                                      start=MONDAY_0930)
    monkeypatch.setattr(rd, "HEARTBEAT_S", 30.0)  # the real period: a stamp every 30 s
    seen: list[tuple[str, object]] = []

    def sleep_and_check(s: float) -> None:
        clock.sleep(s)
        body = wd.read_heartbeat(day.heartbeat_path)
        seen.append((body["phase"], assess(clock(), body, hours=HOURS)))

    day.sleep = sleep_and_check
    assert rd.run_day(day, limits=LIMITS) == rd.OK
    waits = [f for phase, f in seen if phase == "waiting for the next cycle"]
    assert len(waits) > 500  # 09:45 to 15:30, every 30 s
    assert [f for _phase, f in seen if f is not None] == []
