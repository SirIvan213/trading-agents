"""The run_day watchdog (#295, #298 PR 3). Fake clock, tmp state folder, recording senders and
pingers; no network, no subprocess (timedatectl is faked)."""
from __future__ import annotations

import json
import subprocess
from dataclasses import fields
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import pipeline.reconcile as rc
import pipeline.run_day as rd
import pipeline.watchdog as wd
from pipeline.notify import DEFAULT, HIGH, URGENT
from tests.test_notify import Failing, Recording
from tests.test_run_day import LIMITS, make_day

NY = ZoneInfo("America/New_York")
TUE = datetime(2026, 11, 24, 11, 0, tzinfo=NY)  # a regular session, 09:30-16:00
HOURS = (time(9, 30), time(16, 0))
UUID_URL = "https://hc-ping.com/0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def hb(at, phase="cycle scan", **kw):
    return {"pid": 1, "at": at.isoformat(), "phase": phase, **kw}


def assess(now, heartbeat, **kw):
    kw.setdefault("hours", HOURS)
    return wd.assess(now, heartbeat, **kw)


class Pings:
    def __init__(self, fail_with: Exception | None = None) -> None:
        self.got: list[bool] = []
        self.fail_with = fail_with

    def ping(self, *, fail: bool) -> None:
        self.got.append(fail)
        if self.fail_with is not None:
            raise self.fail_with


def write_hb(state, body) -> None:
    state.mkdir(parents=True, exist_ok=True)
    (state / wd.HEARTBEAT_NAME).write_text(json.dumps(body), encoding="utf-8")


def once(state, now, *, sender=None, pinger=None, synchronized=None, log=None):
    return wd.run_once(now, state_dir=state, sender=sender, pinger=pinger, env={},
                       synchronized=synchronized,
                       log=(log.append if log is not None else lambda line: None))


# ======================= the constants =======================

def test_the_thresholds_follow_run_day_the_reconciler_and_flatten():
    import pipeline.flatten as fl
    from pipeline.budget import RunDayConfig
    assert wd.HEARTBEAT_STALE_S == 3 * rd.HEARTBEAT_S
    assert wd.RECONCILE_STALE_S == fl.BACKSTOP_STALE_S >= rc.STALE_S
    assert wd.PASS_RUNNING_S == fl.PASS_RUNNING_S
    (scan,) = [f.default for f in fields(RunDayConfig) if f.name == "scan_time"]
    assert wd.DEFAULT_SCAN == scan


# ======================= assess =======================

@pytest.mark.parametrize("now", [TUE.replace(hour=9, minute=39), TUE.replace(hour=16),
                                 TUE.replace(hour=20), TUE.replace(hour=8)])
def test_quiet_outside_the_scan_to_close_window(now):
    assert assess(now, None) is None


def test_quiet_on_a_day_with_no_session():
    assert assess(TUE, None, hours=None) is None


def test_the_window_follows_the_scan_time_and_an_early_close():
    assert assess(TUE.replace(hour=9, minute=50), None, scan_time=time(10, 0)) is None
    assert assess(TUE.replace(hour=13, minute=5), None, hours=(time(9, 30), time(13, 0))) is None
    assert assess(TUE.replace(hour=12, minute=55), None,
                  hours=(time(9, 30), time(13, 0))).key == "not_started"


def test_no_heartbeat_in_the_window_is_urgent():
    f = assess(TUE, None)
    assert f.key == "not_started" and f.fail and f.message.priority == URGENT
    assert "no heartbeat from today" in f.message.body


def test_yesterdays_heartbeat_is_not_started():
    assert assess(TUE, hb(TUE - timedelta(days=1), "ended")).key == "not_started"


def test_an_unreadable_heartbeat_says_so():
    f = assess(TUE, wd.UNREADABLE)
    assert f.key == "unreadable" and "cannot be read" in f.message.title
    assert f.message.priority == URGENT and f.fail


def test_the_window_starts_at_the_scan_time_inclusive():
    assert assess(TUE.replace(hour=9, minute=40), None).key == "not_started"


@pytest.mark.parametrize("body", [{"phase": "scan"}, {"at": "not a time"},
                                  {"at": "2026-11-24T11:00:00"}])  # no zone
def test_a_heartbeat_without_a_usable_time_is_not_started(body):
    assert assess(TUE, body).key == "not_started"


def test_a_fresh_heartbeat_is_quiet():
    assert assess(TUE, hb(TUE - timedelta(seconds=30))) is None


def test_a_heartbeat_older_than_90_s_is_stale_and_urgent():
    assert assess(TUE, hb(TUE - timedelta(seconds=90))) is None
    f = assess(TUE, hb(TUE - timedelta(seconds=91)))
    assert f.key == "stale" and f.fail and f.message.priority == URGENT
    assert "91 s old" in f.message.body


def test_ended_is_quiet_however_old():
    assert assess(TUE, hb(TUE - timedelta(hours=1), "ended")) is None


def test_stopped_is_reported_urgent_and_high_with_stop_set():
    f = assess(TUE, hb(TUE - timedelta(seconds=10), "stopped"))
    assert f.key == "stopped" and f.fail and f.message.priority == URGENT
    g = assess(TUE, hb(TUE - timedelta(seconds=10), "stopped"), stop_set=True)
    assert g.key == "stopped_by_ivan" and g.fail and g.message.priority == HIGH
    assert "config/STOP" in g.message.body


def test_the_reconciler_is_checked_only_with_a_broker():
    fresh = TUE - timedelta(seconds=10)
    assert assess(TUE, hb(fresh)) is None  # no reconciled_at key: no broker
    assert assess(TUE, hb(fresh, reconciled_at=fresh.isoformat())) is None
    old = (TUE - timedelta(seconds=121)).isoformat()
    f = assess(TUE, hb(fresh, reconciled_at=old))
    assert f.key == "reconciler" and "2 min ago" in f.message.body
    assert assess(TUE, hb(fresh, reconciled_at=None)).key == "reconciler"


def test_a_long_pass_under_way_is_not_a_stale_reconciler():
    fresh = TUE - timedelta(seconds=10)
    old = (TUE - timedelta(seconds=300)).isoformat()
    busy = hb(fresh, reconciled_at=old,
              reconcile_pass_started_at=(TUE - timedelta(seconds=60)).isoformat())
    assert assess(TUE, busy) is None
    flat_by = hb(fresh, reconciled_at=old,  # a flat-by pass waits for its fills
                 reconcile_pass_started_at=(TUE - timedelta(seconds=290)).isoformat())
    assert assess(TUE, flat_by) is None
    stuck = hb(fresh, reconciled_at=old,
               reconcile_pass_started_at=(TUE - timedelta(seconds=301)).isoformat())
    assert assess(TUE, stuck).key == "reconciler"


def test_a_just_started_run_day_gets_time_for_its_first_pass():
    fresh = TUE - timedelta(seconds=5)
    body = hb(fresh, reconciled_at=None)
    assert assess(TUE, body, seen_since=TUE - timedelta(seconds=60)) is None
    assert assess(TUE, body, seen_since=TUE - timedelta(seconds=121)).key == "reconciler"


def test_the_clock_finding_is_high_and_never_a_fail_ping():
    assert wd.clock_finding(True) is None and wd.clock_finding(None) is None
    f = wd.clock_finding(False)
    assert f.key == "clock" and not f.fail and f.message.priority == HIGH


# ======================= the real heartbeat =======================

def test_it_reads_what_run_day_writes(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA"],
                                    start=TUE.replace(hour=10))
    day.beat("cycle scan")
    state = tmp_path / "state"
    body = wd.read_heartbeat(state / wd.HEARTBEAT_NAME)
    assert body["phase"] == "cycle scan"
    assert assess(clock() + timedelta(seconds=30), body) is None
    assert assess(clock() + timedelta(seconds=120), body).key == "stale"
    assert rd.run_day(day, limits=LIMITS) == rd.OK  # its day ends: phase "ended"
    assert assess(clock(), wd.read_heartbeat(state / wd.HEARTBEAT_NAME)) is None


def test_read_heartbeat_none_or_unreadable(tmp_path):
    assert wd.read_heartbeat(tmp_path / "missing.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{half", encoding="utf-8")
    assert wd.read_heartbeat(bad) == wd.UNREADABLE
    bad.write_text("[1, 2]", encoding="utf-8")
    assert wd.read_heartbeat(bad) == wd.UNREADABLE
    assert wd.read_heartbeat(tmp_path) == wd.UNREADABLE  # a folder: OSError
    bad.write_bytes(b'{"at": "\xff\xfe"}')  # not UTF-8: never raises
    assert wd.read_heartbeat(bad) == wd.UNREADABLE


def test_a_heartbeat_that_is_not_utf8_never_breaks_a_run(tmp_path):
    state, rec, pings = tmp_path / "state", Recording(), Pings()
    state.mkdir()
    (state / wd.HEARTBEAT_NAME).write_bytes(b'{"at": "\xff\xfe"}')
    (f,) = once(state, TUE, sender=rec, pinger=pings)
    assert f.key == "unreadable" and pings.got == [True]


# ======================= one run: notify, deduplicate, ping =======================

def test_a_problem_is_sent_once_then_again_after_15_minutes(tmp_path):
    state, rec, pings = tmp_path / "state", Recording(), Pings()
    write_hb(state, hb(TUE - timedelta(minutes=5)))
    for minutes in (0, 2, 4, 14):
        once(state, TUE + timedelta(minutes=minutes), sender=rec, pinger=pings)
    assert len(rec.got) == 1 and rec.got[0].priority == URGENT
    once(state, TUE + timedelta(minutes=15), sender=rec, pinger=pings)
    assert len(rec.got) == 2
    assert pings.got == [True] * 5  # every run pings fail while it lasts


def test_a_cleared_problem_says_so_once_and_pings_success(tmp_path):
    state, rec, pings = tmp_path / "state", Recording(), Pings()
    write_hb(state, hb(TUE - timedelta(minutes=5)))
    once(state, TUE, sender=rec, pinger=pings)
    write_hb(state, hb(TUE + timedelta(minutes=2)))  # run_day is back
    once(state, TUE + timedelta(minutes=2), sender=rec, pinger=pings)
    write_hb(state, hb(TUE + timedelta(minutes=4)))
    once(state, TUE + timedelta(minutes=4), sender=rec, pinger=pings)
    assert [m.priority for m in rec.got] == [URGENT, DEFAULT]
    assert rec.got[1].title == "run_day looks healthy again"
    assert pings.got == [True, False, False]


@pytest.mark.parametrize("phase", ["cycle scan", "stopped"])
def test_the_close_never_clears_a_problem(tmp_path, phase):
    """B1: outside the window assess says nothing, but a problem still open at the close
    is never called healthy: one HIGH 'never cleared' and a fail ping, then quiet."""
    state, rec, pings = tmp_path / "state", Recording(), Pings()
    write_hb(state, hb(TUE.replace(hour=15, minute=20), phase))
    for at in (TUE.replace(hour=15, minute=58), TUE.replace(hour=16),
               TUE.replace(hour=16, minute=2)):
        once(state, at, sender=rec, pinger=pings)
    assert [m.priority for m in rec.got] == [URGENT, HIGH]
    assert "never cleared" in rec.got[1].body and "healthy" not in rec.got[1].title
    assert pings.got == [True, True, False]


def test_a_day_run_day_never_started_is_never_called_healthy(tmp_path):
    state, rec = tmp_path / "state", Recording()
    once(state, TUE.replace(hour=15, minute=59), sender=rec)
    once(state, TUE.replace(hour=16, minute=1), sender=rec)
    assert [m.title for m in rec.got] == ["run_day is not running",
                                         "watchdog: problem never cleared"]


def test_a_new_problem_is_sent_at_once_without_a_recovery(tmp_path):
    state, rec = tmp_path / "state", Recording()
    write_hb(state, hb(TUE - timedelta(minutes=5)))
    once(state, TUE, sender=rec)
    write_hb(state, hb(TUE + timedelta(minutes=1), "stopped"))
    once(state, TUE + timedelta(minutes=2), sender=rec)
    assert [m.title for m in rec.got] == ["run_day may have died", "run_day stopped"]


def test_a_stop_with_the_stop_file_is_sent_once(tmp_path):
    import tools.config as tc
    state, rec, pings = tmp_path / "state", Recording(), Pings()
    tc.STOP_FILE.write_text("", encoding="utf-8")
    write_hb(state, hb(TUE - timedelta(seconds=5), "stopped"))
    for minutes in (0, 16, 40, 90):
        once(state, TUE + timedelta(minutes=minutes), sender=rec, pinger=pings)
    assert len(rec.got) == 1 and pings.got == [True] * 4


def test_a_state_that_cannot_be_saved_is_logged(tmp_path):
    state, log = tmp_path / "state", []
    write_hb(state, hb(TUE - timedelta(seconds=5)))
    (state / wd.STATE_NAME).mkdir()  # a folder where the file goes: the write fails
    once(state, TUE, log=log)
    assert any("state could not be saved" in line for line in log)


def test_an_uncovered_year_warns_daily_and_pings_success(tmp_path, monkeypatch):
    from tools.market_calendar import CalendarError

    def uncovered(day):
        raise CalendarError("not covered")

    monkeypatch.setattr(wd, "session_hours", uncovered)
    state, rec, pings = tmp_path / "state", Recording(), Pings()
    for hours in (0, 2, 25):
        once(state, TUE + timedelta(hours=hours), sender=rec, pinger=pings)
    assert [m.title for m in rec.got] == ["market calendar out of date"] * 2
    assert pings.got == [False] * 3


def test_nothing_wrong_sends_nothing_and_pings_success(tmp_path):
    state, rec, pings = tmp_path / "state", Recording(), Pings()
    write_hb(state, hb(TUE - timedelta(seconds=20)))
    assert once(state, TUE, sender=rec, pinger=pings) == []
    assert rec.got == [] and pings.got == [False]
    assert once(state, TUE.replace(hour=20), sender=rec, pinger=pings) == []  # after close
    assert pings.got == [False, False]


def test_a_failed_send_is_logged_and_tried_again_next_run(tmp_path):
    state, log = tmp_path / "state", []
    failing = Failing()
    once(state, TUE, sender=failing, log=log)
    once(state, TUE + timedelta(minutes=2), sender=failing, log=log)
    assert failing.calls == 2  # not recorded as sent, so the next run tries again
    assert any("was not sent (OSError" in line for line in log)
    assert not any("secret.txt" in line or "someone" in line for line in log)  # scrubbed


def test_a_failed_ping_never_stops_the_run(tmp_path):
    state, rec, log = tmp_path / "state", Recording(), []
    pings = Pings(fail_with=RuntimeError("HTTP 500"))
    findings = once(state, TUE, sender=rec, pinger=pings, log=log)
    assert [f.key for f in findings] == ["not_started"] and len(rec.got) == 1
    assert any("ping failed (HTTP 500)" in line for line in log)


def test_the_clock_warning_is_hourly_and_pings_success(tmp_path):
    state, rec, pings = tmp_path / "state", Recording(), Pings()
    after_close = TUE.replace(hour=17)
    once(state, after_close, sender=rec, pinger=pings, synchronized=False)
    once(state, after_close + timedelta(minutes=30), sender=rec, pinger=pings,
         synchronized=False)
    once(state, after_close + timedelta(minutes=61), sender=rec, pinger=pings,
         synchronized=False)
    assert [m.title for m in rec.got] == ["server clock not synchronized"] * 2
    assert pings.got == [False, False, False]


def test_an_unreadable_state_file_starts_afresh(tmp_path):
    state, rec = tmp_path / "state", Recording()
    state.mkdir()
    (state / wd.STATE_NAME).write_text("{broken", encoding="utf-8")
    once(state, TUE, sender=rec)
    assert len(rec.got) == 1
    saved = json.loads((state / wd.STATE_NAME).read_text(encoding="utf-8"))
    assert list(saved["sent"]) == ["not_started"]


def test_without_a_sender_it_still_pings_and_logs(tmp_path):
    state, pings, log = tmp_path / "state", Pings(), []
    once(state, TUE, pinger=pings, log=log)
    assert pings.got == [True]
    assert log[-1] == "watchdog: run_day is not running"


def test_the_stop_file_lowers_a_stop_to_high(tmp_path):
    import tools.config as tc
    state, rec = tmp_path / "state", Recording()
    write_hb(state, hb(TUE - timedelta(seconds=5), "stopped"))
    tc.STOP_FILE.write_text("", encoding="utf-8")
    once(state, TUE, sender=rec)
    (m,) = rec.got
    assert m.priority == HIGH and "config/STOP" in m.body


# ======================= healthchecks.io =======================

@pytest.mark.parametrize("url", [UUID_URL, "https://hc-ping.com/abcdefghijABCDEFGHIJ_-/run-day"])
def test_ping_urls_accepted(url):
    assert wd.check_ping_url(f"  {url} ") == url


@pytest.mark.parametrize("url", [
    "http://hc-ping.com/0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",  # not https
    "https://example.com/0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
    "https://hc-ping.com.evil.test/0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
    UUID_URL + "/fail", UUID_URL + "?x=1", "https://hc-ping.com/", "", None, 5,
    "https://hc-ping.com/abcdefghijABCDEFGHIJ_-/fail",
    "https://hc-ping.com/abcdefghijABCDEFGHIJ_-/start",
    "https://hc-ping.com/abcdefghijABCDEFGHIJ_-/3"])
def test_ping_urls_refused_without_echoing_them(url):
    with pytest.raises(wd.WatchdogConfigError) as exc:
        wd.check_ping_url(url)
    assert "evil" not in str(exc.value) and "0a1b2c3d" not in str(exc.value)


class Reply:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_a_ping_is_an_empty_get_to_the_url_or_its_fail_path():
    seen = []

    def opener(req, timeout):
        seen.append((req.get_method(), req.full_url, req.data, timeout))
        return Reply()

    p = wd.Pinger(UUID_URL, opener=opener)
    p.ping(fail=False)
    p.ping(fail=True)
    assert seen == [("GET", UUID_URL, None, wd.PING_TIMEOUT_S),
                    ("GET", UUID_URL + "/fail", None, wd.PING_TIMEOUT_S)]
    assert "0a1b2c3d" not in repr(p)


def test_a_failed_ping_never_shows_the_url():
    import urllib.error

    def http_error(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 404, "nope", {}, None)

    def other(req, timeout):
        raise OSError(f"cannot reach {req.full_url}")

    with pytest.raises(RuntimeError, match="^HTTP 404$"):
        wd.Pinger(UUID_URL, opener=http_error).ping(fail=False)
    with pytest.raises(RuntimeError) as exc:
        wd.Pinger(UUID_URL, opener=other).ping(fail=False)
    assert str(exc.value) == "OSError"
    with pytest.raises(RuntimeError, match="HTTP 500"):
        wd.Pinger(UUID_URL, opener=lambda r, t: Reply(500)).ping(fail=False)


# ======================= NTP =======================

@pytest.mark.parametrize("out, want", [("yes\n", True), ("no\n", False), ("maybe", None)])
def test_ntp_synchronized_reads_timedatectl(monkeypatch, out, want):
    monkeypatch.setattr(wd.sys, "platform", "linux")
    monkeypatch.setattr(wd.shutil, "which", lambda name: "/usr/bin/timedatectl")
    monkeypatch.setattr(wd.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(stdout=out, returncode=0))
    assert wd.ntp_synchronized() is want


def test_ntp_synchronized_cannot_tell(monkeypatch):
    monkeypatch.setattr(wd.sys, "platform", "linux")
    monkeypatch.setattr(wd.shutil, "which", lambda name: None)
    assert wd.ntp_synchronized() is None
    monkeypatch.setattr(wd.shutil, "which", lambda name: "/usr/bin/timedatectl")

    def slow(*a, **k):
        raise subprocess.TimeoutExpired("timedatectl", 5)

    monkeypatch.setattr(wd.subprocess, "run", slow)
    assert wd.ntp_synchronized() is None
    monkeypatch.setattr(wd.sys, "platform", "win32")
    assert wd.ntp_synchronized() is None


# ======================= the CLI =======================

def cli(tmp_path, argv, **kw):
    kw.setdefault("env", {})
    kw.setdefault("clock", lambda: TUE)
    kw.setdefault("ntp", lambda: None)
    return wd.main(argv, state_dir=tmp_path / "state", **kw)


def test_a_check_always_exits_0(tmp_path, capsys):
    rec, pings = Recording(), Pings()
    assert cli(tmp_path, [], sender=rec, pinger=pings) == 0
    assert len(rec.got) == 1 and pings.got == [True]
    assert "watchdog: run_day is not running" in capsys.readouterr().out


def test_self_test_sends_and_pings(tmp_path, capsys):
    rec, pings = Recording(), Pings()
    assert cli(tmp_path, ["--test"], sender=rec, pinger=pings) == 0
    assert rec.got == [wd.TEST_MESSAGE] and pings.got == [False]
    out = capsys.readouterr().out
    assert "notification: sent" in out and "success ping sent" in out


def test_self_test_with_nothing_configured_is_2(tmp_path, capsys):
    assert cli(tmp_path, ["--test"]) == 2
    assert "nothing to test" in capsys.readouterr().err


def test_self_test_reports_a_failure(tmp_path, capsys):
    assert cli(tmp_path, ["--test"], pinger=Pings(fail_with=RuntimeError("HTTP 404"))) == 1
    out = capsys.readouterr().out
    assert "not configured (NTFY_TOPIC" in out and "the ping failed (HTTP 404)" in out


def test_a_refused_ping_url_turns_off_pings_never_notifications(tmp_path, capsys):
    secret = "https://example.com/0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    rec = Recording()
    assert cli(tmp_path, [], env={"HEALTHCHECKS_URL": secret}, sender=rec) == 0
    titles = [m.title for m in rec.got]
    assert "run_day is not running" in titles and "watchdog configuration refused" in titles
    captured = capsys.readouterr()
    assert "refused" in captured.err
    assert "0a1b2c3d" not in captured.err + captured.out + "".join(m.body for m in rec.got)
    assert cli(tmp_path, ["--test"], env={"HEALTHCHECKS_URL": secret}, sender=rec) == 2


def test_a_refused_ping_url_still_lets_unit_failed_notify(tmp_path):
    rec = Recording()
    assert cli(tmp_path, ["--unit-failed", "ta-run-day.service"], sender=rec,
               env={"HEALTHCHECKS_URL": "nope"}) == 0
    assert rec.got[0].priority == URGENT


def test_unit_failed_sends_urgent_and_a_fail_ping(tmp_path):
    rec, pings = Recording(), Pings()
    assert cli(tmp_path, ["--unit-failed", "ta-run-day.service"], sender=rec,
               pinger=pings) == 0
    (m,) = rec.got
    assert m.priority == URGENT and "ta-run-day.service" in m.title
    assert pings.got == [True]


def test_unit_failed_never_echoes_an_odd_unit_name(tmp_path):
    rec = Recording()
    assert cli(tmp_path, ["--unit-failed", "x; rm -rf /"], sender=rec) == 0
    assert "(unnamed)" in rec.got[0].title and "rm -rf" not in rec.got[0].body


def test_unit_failed_with_nothing_delivered_is_1(tmp_path):
    assert cli(tmp_path, ["--unit-failed", "ta-run-day.service"], sender=Failing()) == 1
    assert cli(tmp_path, ["--unit-failed", "ta-run-day.service"],
               pinger=Pings(fail_with=RuntimeError("HTTP 500"))) == 1


def test_unit_failed_with_only_a_pinger_is_0(tmp_path):
    pings = Pings()
    assert cli(tmp_path, ["--unit-failed", "ta-run-day.service"], pinger=pings) == 0
    assert pings.got == [True]


def test_the_default_pinger_cannot_reach_the_network_in_tests():
    with pytest.raises(RuntimeError, match="^RuntimeError$"):  # conftest's network guard
        wd.Pinger(UUID_URL).ping(fail=False)


# ======================= after a problem: ended, recovered at the close, retried =======

def test_a_problem_then_run_day_ending_its_day_is_never_called_healthy(tmp_path):
    """A crash, then a restart that comes up HELD (or an error) and ends its day: the phone's
    last word must not be "healthy"."""
    state, rec, pings = tmp_path / "state", Recording(), Pings()
    write_hb(state, hb(TUE - timedelta(minutes=5)))
    once(state, TUE, sender=rec, pinger=pings)
    write_hb(state, {**hb(TUE + timedelta(seconds=30), "ended"), "pid": 2})
    once(state, TUE + timedelta(minutes=1), sender=rec, pinger=pings)
    once(state, TUE + timedelta(minutes=3), sender=rec, pinger=pings)
    assert [m.title for m in rec.got] == ["run_day may have died",
                                         "run_day ended its day after a problem"]
    assert rec.got[1].priority == HIGH and "Nothing is watching" in rec.got[1].body
    assert pings.got == [True, False, False]


def test_a_recovery_just_before_the_close_is_healthy_not_never_cleared(tmp_path):
    state, rec, pings = tmp_path / "state", Recording(), Pings()
    write_hb(state, hb(TUE.replace(hour=15, minute=50)))
    once(state, TUE.replace(hour=15, minute=58), sender=rec, pinger=pings)
    write_hb(state, hb(TUE.replace(hour=15, minute=59, second=50), "watching until flat"))
    once(state, TUE.replace(hour=16), sender=rec, pinger=pings)
    assert [m.title for m in rec.got] == ["run_day may have died",
                                         "run_day looks healthy again"]
    assert pings.got == [True, False]


class FailsOnce(Recording):
    def __init__(self) -> None:
        super().__init__()
        self.failed = False

    def send(self, message):
        if "never cleared" in message.body and not self.failed:
            self.failed = True
            raise OSError("down")
        super().send(message)


def test_an_undelivered_never_cleared_is_tried_again(tmp_path):
    state, sender = tmp_path / "state", FailsOnce()
    once(state, TUE.replace(hour=15, minute=59), sender=sender)
    once(state, TUE.replace(hour=16, minute=1), sender=sender)  # the send fails
    once(state, TUE.replace(hour=16, minute=3), sender=sender)  # tried again
    once(state, TUE.replace(hour=16, minute=5), sender=sender)  # and then never again
    assert sender.failed
    assert [m.title for m in sender.got] == ["run_day is not running",
                                            "watchdog: problem never cleared"]


def test_a_pid_seen_on_another_day_gets_a_fresh_grace(tmp_path):
    state, rec = tmp_path / "state", Recording()
    state.mkdir()
    (state / wd.STATE_NAME).write_text(json.dumps(
        {"sent": {}, "pid": {"pid": 7, "since": (TUE - timedelta(days=1)).isoformat()}}),
        encoding="utf-8")
    write_hb(state, {**hb(TUE - timedelta(seconds=5), reconciled_at=None), "pid": 7})
    assert once(state, TUE, sender=rec) == []  # just started today: its first pass is coming


def test_a_stale_reconciler_at_the_close_is_never_called_healthy(tmp_path):
    """N2: run_day is alive (a fresh heartbeat) but its reconciler is still stale when the
    close comes: "never cleared" and a fail ping, never "healthy again"."""
    state, rec, pings = tmp_path / "state", Recording(), Pings()
    old = TUE.replace(hour=15, minute=48).isoformat()
    write_hb(state, hb(TUE.replace(hour=15, minute=57, second=50), "watching until flat",
                       reconciled_at=old))
    once(state, TUE.replace(hour=15, minute=58), sender=rec, pinger=pings)
    write_hb(state, hb(TUE.replace(hour=15, minute=59, second=50), "watching until flat",
                       reconciled_at=old))
    once(state, TUE.replace(hour=16), sender=rec, pinger=pings)
    assert [m.title for m in rec.got] == ["run_day's reconciler is stale",
                                         "watchdog: problem never cleared"]
    assert pings.got == [True, True]
