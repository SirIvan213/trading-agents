"""The run_day watchdog (#295, #298 PR 3): run_day cannot report its own death.

A separate, short process that the server's own timer starts every 2 minutes on weekdays
(deploy/systemd, PR 7). It is meant for the Linux server. Each run reads run_day's heartbeat
(journal/state/run_day.heartbeat.json) once and, from the scan time to the close of a session
day, notifies the phone when run_day looks dead or stopped:

  - no heartbeat from today ("run_day is not running"), or one that cannot be read;
  - the heartbeat older than HEARTBEAT_STALE_S (3 x run_day.HEARTBEAT_S): it may have died;
  - the heartbeat phase "stopped" (Ctrl+C or a stop signal, #298 PR 1);
  - with a broker, no reconcile pass completed for RECONCILE_STALE_S, unless a pass has been
    under way for less than PASS_RUNNING_S (a flat-by pass waits for its fills), or this run_day
    process started less than START_GRACE_S ago;
  - run_day's main thread hung (#304): its progress stamp ("progress_at") older than the bound
    run_day wrote for the step it is in ("progress_within_s", at most PROGRESS_MAX_S), while
    the background heartbeat keeps beating. A wait between cycles stamps its progress at every
    heartbeat, so it is never reported; a scan, a decision or a round of watching until flat
    has its own, longer bound (pipeline.run_day).

It stays quiet outside that window, on a day with no session, and once the phase is "ended"
(run_day finished its day; a held day alerts by itself). A problem is sent again at most every
REALERT_S. When it clears inside the window, one normal notification says so; when the close
comes first, one high-priority notification says it was never cleared. A stop with config/STOP
set (Ivan's own) is sent once. On Linux it also warns when the clock is not synchronized
(timedatectl), at most hourly, and daily when the market calendar does not cover the year.

A run_day that writes no progress stamp (one from before #304) gets no hung check.

healthchecks.io (D4 on #298, optional): with HEALTHCHECKS_URL set, each run pings the check:
a fail ping when run_day looks dead, stopped or not started (or its reconciler stale), or when
the close came with that never cleared; a success ping otherwise. The ping carries no data (an
empty GET). If the server itself dies, the pings stop and healthchecks.io reports it, which
nothing on the server can. A refused HEALTHCHECKS_URL turns the pings off, never the
notifications.

It is read only: no broker, no billed call, no lock, no journal entry. It reads the heartbeat
with one plain read and never holds it open (on Linux a reader never blocks run_day's atomic
rename); its own memory is journal/state/watchdog.json. Messages go through pipeline.notify
(scrubbed); the ntfy topic and the ping URL are never printed.

    python -m pipeline.watchdog                    # one check (what the timer runs)
    python -m pipeline.watchdog --test             # one test notification and one ping
    python -m pipeline.watchdog --unit-failed NAME # systemd OnFailure: the unit failed
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pipeline.budget import STATE_DIR, RunDayConfigError, load_run_day_config
from pipeline.notify import (
    DEFAULT,
    HIGH,
    MAX_BODY,
    MAX_TITLE,
    ROOT,
    URGENT,
    Message,
    NotifyConfigError,
    make_sender,
    open_no_redirect,
    scrub,
)
from tools.atomic_write import atomic_write_text
from tools.config import stop_file_set
from tools.market_calendar import CalendarError, session_hours

NY = ZoneInfo("America/New_York")
HEARTBEAT_STALE_S = 90  # 3 x pipeline.run_day.HEARTBEAT_S (a test keeps them in step)
RECONCILE_STALE_S = 120  # pipeline.flatten.BACKSTOP_STALE_S (a test keeps them in step)
PASS_RUNNING_S = 300  # pipeline.flatten.PASS_RUNNING_S: longer, a pass under way is hung
START_GRACE_S = 120  # a run_day just (re)started has not made its first pass yet
# #304: the longest step bound accepted from the heartbeat: a larger (or odd) value is capped,
# so a hung main thread is reported within this. Above every bound run_day writes (a test).
PROGRESS_MAX_S = 60 * 60
REALERT_S = 15 * 60
CLOCK_REALERT_S = 60 * 60
DAILY_S = 24 * 60 * 60
DEFAULT_SCAN = time(9, 40)  # pipeline.budget.RunDayConfig.scan_time's default (a test)
HC_ENV = "HEALTHCHECKS_URL"
PING_TIMEOUT_S = 10.0
HEARTBEAT_NAME = "run_day.heartbeat.json"
STATE_NAME = "watchdog.json"
_HC_URL = re.compile(
    r"https://hc-ping\.com/(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|[A-Za-z0-9_-]{22}/(?!(?:fail|start|log|[0-9]+)$)[a-z0-9-]{1,100})")
_UNIT = re.compile(r"[A-Za-z0-9@._:-]{1,100}")
UNREADABLE = "unreadable"
# The run_day problems (what "cleared" and "never cleared" are about), with a short name
RUN_DAY_KEYS = {"not_started": "run_day was not running",
                "unreadable": "run_day's heartbeat could not be read",
                "stale": "run_day's heartbeat was stale",
                "stopped": "run_day was stopped",
                "stopped_by_ivan": "run_day was stopped (config/STOP set)",
                "reconciler": "run_day's reconciler was stale",
                "hung": "run_day's main thread made no progress"}
REALERT = {"clock": CLOCK_REALERT_S, "config": CLOCK_REALERT_S, "calendar": DAILY_S,
           "stopped_by_ivan": None}  # None: once; any other key: REALERT_S


class WatchdogConfigError(ValueError):
    """HEALTHCHECKS_URL is set but is not a healthchecks.io ping URL."""


@dataclass(frozen=True)
class Finding:
    key: str  # one of RUN_DAY_KEYS, or "clock", "config", "calendar"
    message: Message
    fail: bool = True  # a fail ping to healthchecks.io


# ------------------------------------------------------------------------------------------
# What is wrong
# ------------------------------------------------------------------------------------------

def _when(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at.astimezone(NY) if at.tzinfo is not None else None


def _age(now: datetime, then: datetime) -> str:
    s = max(0, int((now - then).total_seconds()))
    return f"{s} s" if s < 120 else f"{s // 60} min"


def in_window(now: datetime, scan_time: time, hours: tuple[time, time] | None) -> bool:
    """From the scan time (run_day's heartbeat exists by then) to the close of today's
    session; never on a day with no session."""
    if hours is None:
        return False
    now = now.astimezone(NY)
    return (datetime.combine(now.date(), scan_time, tzinfo=NY) <= now
            < datetime.combine(now.date(), hours[1], tzinfo=NY))


def _urgent(key: str, title: str, text: str) -> Finding:
    return Finding(key, Message(title, text, URGENT, ("rotating_light",)))


def assess(now: datetime, heartbeat: Mapping[str, Any] | str | None, *,
           scan_time: time = DEFAULT_SCAN,
           hours: tuple[time, time] | None = None,
           stop_set: bool = False,
           seen_since: datetime | None = None) -> Finding | None:
    """The run_day problem to report now, or None. `heartbeat` is the parsed file, None when
    there is none, or UNREADABLE; `hours` is today's (open, close) session, None for none;
    `seen_since` is when the watchdog first saw this heartbeat's pid."""
    now = now.astimezone(NY)
    if not in_window(now, scan_time, hours):
        return None
    check = "MANUAL ACTION NEEDED: check the server (ta-status) and the account."
    if heartbeat == UNREADABLE:
        return _urgent("unreadable", "run_day's heartbeat cannot be read",
                       f"run_day's heartbeat file cannot be read and the market is open. "
                       f"{check}")
    hb = heartbeat if isinstance(heartbeat, Mapping) else None
    at = _when(hb.get("at")) if hb is not None else None
    if hb is None or at is None or at.date() != now.date():
        return _urgent("not_started", "run_day is not running",
                       f"run_day has not started today (no heartbeat from today) and the "
                       f"market is open. {check}")
    phase = hb.get("phase")
    if phase == "ended":
        return None  # its day is over (a held day alerted by itself)
    if phase == "stopped":
        if stop_set:
            return Finding("stopped_by_ivan", Message(
                "run_day stopped",
                "run_day was stopped during market hours, with config/STOP set. It no longer "
                "watches the account or flattens at the flat-by: check that the account is "
                "flat (ta-status). Sent once.", HIGH, ("warning",)))
        return _urgent("stopped", "run_day stopped",
                       f"run_day was stopped {_age(now, at)} ago during market hours. It no "
                       f"longer watches the account or flattens at the flat-by. {check}")
    if (now - at).total_seconds() > HEARTBEAT_STALE_S:
        return _urgent("stale", "run_day may have died",
                       f"run_day's heartbeat is {_age(now, at)} old during market hours: it "
                       f"may have died. {check} The bracket legs still protect an open "
                       "position at the broker.")
    return _reconciler(now, hb, seen_since, check) or _hung(now, hb, check)


def _reconciler(now: datetime, hb: Mapping[str, Any], seen_since: datetime | None,
                check: str) -> Finding | None:
    """With a broker (#155): no reconcile pass completed for too long."""
    if "reconciled_at" not in hb:
        return None
    last = _when(hb.get("reconciled_at"))
    running = _when(hb.get("reconcile_pass_started_at"))
    if running is not None and (now - running).total_seconds() <= PASS_RUNNING_S:
        return None  # a pass under way (a flat-by pass waits for its fills)
    if last is None and seen_since is not None and \
            (now - seen_since).total_seconds() <= START_GRACE_S:
        return None  # just (re)started: its first pass is coming
    if last is None or (now - last).total_seconds() > RECONCILE_STALE_S:
        ago = "has not completed a pass" if last is None else \
            f"last completed a pass {_age(now, last)} ago"
        return _urgent("reconciler", "run_day's reconciler is stale",
                       f"run_day is running but its reconciler {ago}: fills and closes "
                       f"are not being followed. {check}")
    return None


def _hung(now: datetime, hb: Mapping[str, Any], check: str) -> Finding | None:
    """#304: the main thread's progress stamp older than the bound run_day wrote for its step
    (capped at PROGRESS_MAX_S), while the heartbeat thread keeps the file fresh. No usable
    stamp (a run_day from before #304): no check."""
    since = _when(hb.get("progress_at"))
    within = hb.get("progress_within_s")
    if since is None or isinstance(within, bool) or not isinstance(within, (int, float)) \
            or not within > 0:  # NaN is not > 0
        return None
    bound = min(within, PROGRESS_MAX_S)  # never float(): a huge int would overflow
    if (now - since).total_seconds() <= bound:
        return None
    step = str(hb.get("phase"))[:60]
    last = _when(hb.get("reconciled_at"))
    watching = (" Its reconciler is current: it still follows fills and closes and flattens "
                "at the flat-by." if last is not None
                and (now - last).total_seconds() <= RECONCILE_STALE_S else "")
    return _urgent("hung", "run_day's main thread looks hung",
                   f"run_day is running (its heartbeat is fresh) but its main thread has made "
                   f"no progress for {_age(now, since)} in the step \"{step}\" (allowed: "
                   f"{_age(now, now - timedelta(seconds=bound))}). It may be stuck in a call: "
                   f"no new decision and no end of day until it moves.{watching} {check}")


def clock_finding(synchronized: bool | None) -> Finding | None:
    if synchronized is not False:
        return None
    return Finding("clock", Message(
        "server clock not synchronized",
        "The server's clock is not synchronized (timedatectl: NTP). run_day's times and the "
        "market calendar depend on it: check systemd-timesyncd.", HIGH, ("clock3",)),
        fail=False)


def ntp_synchronized() -> bool | None:
    """timedatectl's NTPSynchronized on Linux; None when it cannot tell (never raises)."""
    if not sys.platform.startswith("linux") or shutil.which("timedatectl") is None:
        return None
    try:
        out = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                             capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    value = out.stdout.strip()
    return True if value == "yes" else False if value == "no" else None


# ------------------------------------------------------------------------------------------
# Reading and remembering
# ------------------------------------------------------------------------------------------

def read_heartbeat(path: Path) -> Mapping[str, Any] | str | None:
    """The heartbeat file: a dict, None when there is none, UNREADABLE otherwise (never
    raises). One read, never held open, never a lock."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, ValueError):  # ValueError: not UTF-8
        return UNREADABLE
    try:
        body = json.loads(text)
    except ValueError:
        return UNREADABLE
    return body if isinstance(body, dict) else UNREADABLE


def _load_state(path: Path) -> tuple[dict[str, str], dict[str, Any]]:
    """(sent: key -> when it was last sent, pid: {"pid", "since"}); empty when unreadable."""
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, {}
    if not isinstance(body, dict):
        return {}, {}
    sent = body.get("sent")
    pid = body.get("pid")
    return ({k: v for k, v in sent.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(sent, dict) else {}), (pid if isinstance(pid, dict) else {})


def _save_state(path: Path, sent: Mapping[str, str], pid: Mapping[str, Any],
                log: Callable[[str], None]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps({"sent": dict(sent), "pid": dict(pid)},
                                           sort_keys=True))
    except OSError as exc:
        log(f"watchdog: its state could not be saved ({type(exc).__name__})")


# ------------------------------------------------------------------------------------------
# healthchecks.io
# ------------------------------------------------------------------------------------------

def check_ping_url(url: object) -> str:
    text = url.strip() if isinstance(url, str) else ""
    if not _HC_URL.fullmatch(text):
        raise WatchdogConfigError(
            f"{HC_ENV} must be a healthchecks.io ping URL (https://hc-ping.com/<uuid>, or "
            "https://hc-ping.com/<ping key>/<slug>)")
    return text


class Pinger:
    """Pings one healthchecks.io check: an empty GET to the URL (success) or URL/fail. One
    request, PING_TIMEOUT_S, no redirect, no retry. The URL is never printed."""

    def __init__(self, url: str, *, opener: Callable[..., Any] | None = None) -> None:
        self._url = check_ping_url(url)
        self._open = opener or open_no_redirect

    def __repr__(self) -> str:
        return "Pinger(url=<hidden>)"

    def ping(self, *, fail: bool) -> None:
        req = urllib.request.Request(self._url + ("/fail" if fail else ""), method="GET")
        try:
            with self._open(req, PING_TIMEOUT_S) as reply:
                status = getattr(reply, "status", None)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise RuntimeError(f"HTTP {exc.code}") from None
        except Exception as exc:  # noqa: BLE001 - its text may hold the URL: type only
            raise RuntimeError(type(exc).__name__) from None
        if not isinstance(status, int) or not 200 <= status < 300:
            raise RuntimeError(f"HTTP {status}")


def make_pinger(env: Mapping[str, str]) -> Pinger | None:
    url = env.get(HC_ENV, "")
    return Pinger(url) if url.strip() else None


# ------------------------------------------------------------------------------------------
# One run
# ------------------------------------------------------------------------------------------

def _send(sender: Any, message: Message, env: Mapping[str, str],
          log: Callable[[str], None]) -> bool:
    if sender is None:
        return False
    clean = Message(scrub(message.title, env, limit=2 * MAX_TITLE),
                    scrub(message.body, env, limit=2 * MAX_BODY), message.priority,
                    message.tags)
    try:
        sender.send(clean)
        return True
    except Exception as exc:  # noqa: BLE001 - logged and dropped; text may hold the URL
        log(f"watchdog: a notification was not sent ({type(exc).__name__}: "
            f"{scrub(exc, env, limit=200)})")
        return False


def _heartbeat_state(now: datetime, heartbeat: Mapping[str, Any] | str | None, *,
                     stop_set: bool, seen_since: datetime | None) -> str:
    """'ended' (today's heartbeat says the day is over), 'fresh' (every check assess makes
    passes, as if the window were open: today's, recent, not stopped, its reconciler current)
    or 'unknown'."""
    if not isinstance(heartbeat, Mapping):
        return "unknown"
    at = _when(heartbeat.get("at"))
    if at is None or at.date() != now.date():
        return "unknown"
    if heartbeat.get("phase") == "ended":
        return "ended"
    whole_day = assess(now, heartbeat, scan_time=time.min, hours=(time.min, time.max),
                       stop_set=stop_set, seen_since=seen_since)
    return "fresh" if whole_day is None else "unknown"


def _due(key: str, last: datetime | None, now: datetime) -> bool:
    if last is None:
        return True
    gap = REALERT.get(key, REALERT_S)
    return gap is not None and (now - last).total_seconds() >= gap


def run_once(now: datetime, *, state_dir: Path, sender: Any, pinger: Any,
             env: Mapping[str, str], scan_time: time = DEFAULT_SCAN,
             synchronized: bool | None = None, config_problem: str | None = None,
             log: Callable[[str], None] = print) -> list[Finding]:
    """One check: read, assess, notify (deduplicated), ping. Never raises; returns the
    findings (for tests and the console line)."""
    now = now.astimezone(NY)
    findings: list[Finding] = []
    try:
        hours = session_hours(now.date())
    except CalendarError:
        hours = None  # run_day does not run in an uncovered year either
        findings.append(Finding("calendar", Message(
            "market calendar out of date",
            "The market calendar does not cover this year: run_day will not trade and the "
            "watchdog cannot watch. Add the year to tools/market_calendar.py.", HIGH,
            ("calendar",)), fail=False))
    state_path = state_dir / STATE_NAME
    sent, seen = _load_state(state_path)
    heartbeat = read_heartbeat(state_dir / HEARTBEAT_NAME)
    pid = heartbeat.get("pid") if isinstance(heartbeat, Mapping) else None
    since = _when(seen.get("since"))
    if pid is not None and (seen.get("pid") != pid or since is None
                            or since.date() != now.date()):  # a pid reused another day
        seen = {"pid": pid, "since": now.isoformat()}
    stop_set, seen_since = stop_file_set(), _when(seen.get("since"))
    problem = assess(now, heartbeat, scan_time=scan_time, hours=hours, stop_set=stop_set,
                     seen_since=seen_since)
    findings += [f for f in (problem, clock_finding(synchronized)) if f is not None]
    if config_problem:
        findings.append(Finding("config", Message(
            "watchdog configuration refused", config_problem, HIGH, ("warning",)),
            fail=False))
    keys = {f.key for f in findings}
    for f in findings:
        if _due(f.key, _when(sent.get(f.key)), now):
            if _send(sender, f.message, env, log) or sender is None:
                sent[f.key] = now.isoformat()
    open_before = [k for k in RUN_DAY_KEYS if k in sent and k not in keys]
    never_cleared = False
    delivered = True
    if open_before and problem is None:
        names = "; ".join(RUN_DAY_KEYS[k] for k in open_before)
        state = _heartbeat_state(now, heartbeat, stop_set=stop_set, seen_since=seen_since)
        if state == "ended":  # it ended its day after the problem: held, an error, a cap
            delivered = _send(sender, Message(
                "run_day ended its day after a problem",
                f"Earlier: {names}. run_day has now ended its day (held, an error, a cap or "
                "the account flat): read its last alert. Nothing is watching the account "
                "now: check that it is flat (ta-status).", HIGH, ("warning",)), env, log)
        elif state == "fresh":  # in the window, or a recovery just before the close
            delivered = _send(sender, Message(
                "run_day looks healthy again",
                f"The watchdog's earlier problem has cleared ({names}).", DEFAULT,
                ("white_check_mark",)), env, log)
        else:  # the close came first: never call that healthy
            never_cleared = True
            delivered = _send(sender, Message(
                "watchdog: problem never cleared",
                f"The market has closed and this was never cleared: {names}. MANUAL ACTION "
                "NEEDED: check that the account is flat (ta-status, or the Alpaca paper "
                "dashboard).", HIGH, ("warning",)), env, log)
    keep = set(open_before) if not delivered and sender is not None else set()
    for k in [k for k in sent if k not in keys and k not in keep]:  # undelivered: retried
        del sent[k]
    _save_state(state_path, sent, seen, log)
    if pinger is not None:
        try:
            pinger.ping(fail=never_cleared or any(f.fail for f in findings))
        except Exception as exc:  # noqa: BLE001 - never stops the watchdog
            log(f"watchdog: the healthchecks.io ping failed ({exc})")
    log("watchdog: " + ("; ".join(f.message.title for f in findings) if findings
                        else "nothing to report"))
    return findings


def unit_failed_message(unit: str) -> Message:
    return Message(f"server unit failed: {unit}",
                   f"The systemd unit {unit} failed or gave up restarting. MANUAL ACTION "
                   f"NEEDED: check it (journalctl --user -u {unit}) and the account "
                   "(ta-status).", URGENT, ("rotating_light",))


TEST_MESSAGE = Message("trading-agents: watchdog test",
                       "Test from python -m pipeline.watchdog --test. If this reached your "
                       "phone, the watchdog's alerts will too.", DEFAULT, ("test_tube",))


# ------------------------------------------------------------------------------------------
# CLI
# ------------------------------------------------------------------------------------------

def _scan_time(log: Callable[[str], None]) -> time:
    try:
        return load_run_day_config().scan_time
    except RunDayConfigError as exc:
        log(f"watchdog: config/run_day.json cannot be used ({exc}); scan time "
            f"{DEFAULT_SCAN:%H:%M} assumed")
        return DEFAULT_SCAN


def main(argv: list[str] | None = None, *, env: Mapping[str, str] | None = None,
         sender: Any = None, pinger: Any = None,
         clock: Callable[[], datetime] = lambda: datetime.now(NY),
         state_dir: Path = STATE_DIR,
         ntp: Callable[[], bool | None] = ntp_synchronized) -> int:
    """Exit codes: 0 done (a check always exits 0, so systemd never marks the watchdog
    failed for what it found); 1 --test or --unit-failed could not deliver; 2 a refused
    NTFY_TOPIC, or --test with a refused HEALTHCHECKS_URL or nothing configured."""
    p = argparse.ArgumentParser(prog="python -m pipeline.watchdog",
                                description="Notify the phone when run_day looks dead.")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--test", action="store_true",
                   help="send one test notification and one healthchecks.io success ping")
    g.add_argument("--unit-failed", metavar="UNIT",
                   help="systemd OnFailure: notify that UNIT failed, and a fail ping")
    args = p.parse_args(argv)
    log = print
    if env is None:
        from pipeline.smoke_common import load_dotenv
        try:
            load_dotenv(ROOT / ".env")  # values never printed
        except ValueError as exc:
            print(f"watchdog: {exc}", file=sys.stderr)
            return 2
        env = os.environ
    try:
        sender = sender if sender is not None else make_sender(env)
    except NotifyConfigError as exc:
        print(f"watchdog: refused: {exc}", file=sys.stderr)
        return 2
    config_problem = None
    try:
        pinger = pinger if pinger is not None else make_pinger(env)
    except WatchdogConfigError as exc:  # the pings are off; the notifications are not
        config_problem = f"{exc}. The healthchecks.io pings are off until it is fixed."
        print(f"watchdog: refused: {exc}", file=sys.stderr)
        if args.test:
            return 2
    if args.test:
        return _self_test(sender, pinger, env)
    if args.unit_failed is not None:
        unit = args.unit_failed if _UNIT.fullmatch(args.unit_failed) else "(unnamed)"
        ok = _send(sender, unit_failed_message(unit), env, log)
        if pinger is not None:
            try:
                pinger.ping(fail=True)
                ok = True
            except Exception as exc:  # noqa: BLE001
                log(f"watchdog: the healthchecks.io ping failed ({exc})")
        return 0 if ok else 1
    run_once(clock(), state_dir=state_dir, sender=sender, pinger=pinger, env=env,
             scan_time=_scan_time(log), synchronized=ntp(), config_problem=config_problem,
             log=log)
    return 0


def _self_test(sender: Any, pinger: Any, env: Mapping[str, str]) -> int:
    if sender is None and pinger is None:
        print("watchdog: nothing to test: neither NTFY_TOPIC nor HEALTHCHECKS_URL is set "
              "(see .env.example)", file=sys.stderr)
        return 2
    ok = True
    if sender is None:
        print("notification: not configured (NTFY_TOPIC is not set)")
    elif _send(sender, TEST_MESSAGE, env, print):
        print("notification: sent. Check the phone.")
    else:
        ok = False
    if pinger is None:
        print("healthchecks.io: not configured (HEALTHCHECKS_URL is not set)")
    else:
        try:
            pinger.ping(fail=False)
            print("healthchecks.io: success ping sent. The check should show it.")
        except Exception as exc:  # noqa: BLE001
            print(f"healthchecks.io: the ping failed ({exc})")
            ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
