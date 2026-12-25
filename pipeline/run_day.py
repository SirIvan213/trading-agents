"""run_day: one trading day of decisions, launched by Ivan's scheduler (Phase 5 PR 6, #156):
the Windows Task Scheduler task, or the systemd timer ta-run-day.timer on his server (#298).

    python -m pipeline.run_day               # dry run: prints the day's plan, calls nothing
    python -m pipeline.run_day --scheduled   # what Ivan's scheduler runs (billed calls)

CLAUDE.md rule 6 pre-approves run_day's Claude, FMP and Alpha Vantage calls only when the
scheduler Ivan set up launched it, `paper` is true, and all four daily caps are enforced in
code. So:
  - billed calls happen only with --scheduled, which only that scheduler passes; without it
    run_day prints its plan and exits (NOT_SCHEDULED), touching no data source and no client;
  - it refuses to start (REFUSED) for a missing or invalid config/run_day.json or cap
    (pipeline/budget.py), an invalid limits config, or `paper` not true;
  - a broker (--send, Alpaca PAPER only) is allowed only while the reconciler (#155) and the
    flat-by job (#135) both declare RUN_DAY_READY (`broker_allowed`, enforced in code).

The day (New York time, the NYSE calendar in tools/market_calendar.py):
  1. start: the calendar coverage warning (#141), the single-instance lock, the daily budget
     (continued if run_day restarts the same day), a `run_day_start` journal entry;
  2. a weekend, holiday or uncovered year: journaled, no decisions;
  3. start-of-day check (decision 8): an order sent on an earlier day that may still hold a
     position blocks, alerts and holds the day (HELD): no decisions, nothing closed. So does a
     journal that cannot be read. With a broker (#209), so does any position or open order AT
     THE BROKER that no order sent today explains, matched by order, never by symbol (#257: a
     position larger than today's fills explain holds too), and a broker that cannot be
     checked (fail closed). A held day still journals `run_day_end` (best effort) and sends
     the day's summary (#296);
  4. the scan at scan_time (09:40 by default, #131: trades and quotes are fresh by then, so
     the 120 s staleness rule applies unchanged), over the configured universe, with the
     listing (#168) and quarterly-reporting (#170) checks. Then the day's Alpha Vantage
     calendar is read (#230, check_calendar), even with no candidate, so a reply is saved on
     every trading day and the #385 reference never ages out. It goes through the day's
     cache (no request once a valid reply is saved; each request counted toward the cap of
     5) and, until it clears, read again after each cycle's scan, so a failed morning read
     is retried within the cap. A calendar that cannot prove any symbol clear alerts once;
  5. a decision cycle every cycle_minutes from the day's entry start until its entry_end
     (an early close moves entry_end, tools.market_calendar.day_times): a fresh scan, then at
     most candidates_per_cycle decisions, one at a time, one per symbol per day;
  6. it stops making decisions when a cap is reached (or the budget cannot be trusted), and
     starts none while the STOP file (config/STOP) exists or a fresh read of the limits says
     trading_enabled is not true (#298 PR 2): one alert when entries stop, one line when
     they resume; the reconciler and the flat-by go on. It also stops making decisions on
     a Claude API failure (pipeline/api_health.py): at once, with an urgent alert, when the
     key or the account is refused (HTTP 401, 403, 402, a spend limit, or the organization
     on hold); after
     api_health.STOP_AFTER decisions in a row that failed on other API errors (a high alert
     from api_health.WARN_AFTER in a row, at most every 15 minutes);
  7. with a broker (#248): it keeps the reconciler running until the account is flat or the
     market closes; at the flat-by (15:55 ET, 12:55 on an early close) the reconciler
     cancels today's working entries and flattens today's positions (#135). Not flat 3
     minutes before the close alerts; then a final pass, and exiting with anything still
     open alerts. It journals `run_day_end` with the day's counts.
A decision counts when it starts (run_decision's before_analysts hook, after the free SEC
check, the event gate's pre-check (#230) and the free plan gate). A symbol the event gate does
not clear (EVENT or UNKNOWN: no order could be sent, so on a day the calendar cannot prove any
symbol clear, every candidate) is journaled as `skipped` with skip "event_gate", is not
counted, and, like a #170 skip, is not checked again that day. A symbol the plan gate passes
on (#297: plan_exit refused every setup, so no model is called) is journaled as a PASS with
pre_ai true, is not counted, and, like a #170 skip, is not checked again that day. Each
ticket is asked in the watched terminal until the moment the decision was counted +
max_plan_age_s (never after the plan's expiry); no answer by then is declined.
With limits.approval_mode "auto_paper" (#285; paper true, never with a live flag, else
REFUSED) run_day answers the tickets itself: each is still printed and journaled, and every
check after the answer is unchanged (pipeline.order_flow.AutoPaperApprover).

Without an interactive console (a systemd service: stdin is not a terminal) nobody can answer
a ticket, so run_day refuses to start in approval_mode manual and alerts (exit 2). If the
limits are switched to manual during such a run, each ticket is declined at once, with an
alert, instead of waiting for an answer that cannot come.

Ctrl+C, or a stop signal (SIGTERM, which `systemctl stop` sends), stops run_day the same way:
the reconciler's last pass, an alert if anything is still open, an alert that run_day stopped,
a `run_day_end` entry and the heartbeat phase "stopped". It exits STOPPED (6). A stopped
run_day no longer watches the account and does not flatten at the flat-by.

A heartbeat file (journal/state/run_day.heartbeat.json) is rewritten at every step and, by a
background thread, at least every HEARTBEAT_S seconds of real time, during decisions too: a
heartbeat older than that means run_day stopped. Only the main thread stamps its progress in
it (#304): "progress_at", when its current step began or last moved, and "progress_within_s",
how long that step may legitimately take (a wait, a scan, a decision, a round of watching
until flat). The watchdog (pipeline/watchdog.py) reports a main thread past that bound as
hung, even while the background heartbeat keeps beating. Alerts are a console line and a journal
entry, and a phone notification (#207, pipeline/notify.py: ntfy, best effort, sent by a
background thread that nothing on the trading path waits for). Notifications also go out for
each BUY ticket and its answer, fills, closes with realized P&L, and the day's summary.

The command line also writes the console to a daily log file, journal/logs (pipeline/runlog.py):
faulthandler writes a native crash's traceback there, and an unhandled exception is logged in
full and notified before the exit. Nothing in the day reads it.

With a broker, the reconciler (pipeline/reconcile.py) runs in a thread every reconcile.POLL_S
seconds and once before each decision, and writes its last-pass time to the heartbeat
("reconciled_at"). If that is more than reconcile.STALE_S old, or the thread died, run_day
starts no decision and refuses every send (the broker's paper-account check fails first),
and alerts. Every send is also refused from the flat-by on. One in-process lock
(tools.broker.ACTION_LOCK) wraps every broker action, so the reconciler and a decision never
act at once.
"""
from __future__ import annotations

import argparse
import importlib
import json
import math
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from agents.orchestrator import load_checked_limits
from journal.log import Journal, JournalError
from journal.orders import APPROVED, SEND_UNKNOWN, SUBMITTING, OrderState
from pipeline.api_health import (
    HANGING,
    MEANINGS,
    ApiHealth,
    ApiStreak,
    account_alert,
    is_account,
    worst,
)
from pipeline.budget import (
    STATE_DIR,
    AlreadyDecided,
    CapReached,
    DailyBudget,
    RunDayConfig,
    RunDayConfigError,
    load_run_day_config,
)
from pipeline.decide import EVENT_GATE_SKIP, SymbolSkipped, run_decision
from pipeline.events import calendar_verdict, listing_input, reporting_check
from pipeline.filelock import LockTimeout, exclusive_file_lock
from pipeline.flatten import flat_by_reached, still_open
from pipeline.market import NY, run_scan
from pipeline.notify import (
    DEFAULT,
    NULL_NOTIFIER,
    Message,
    TradeWatch,
    alert_key,
    alert_message,
    answer_message,
    journal_error_message,
    notifier_from_env,
    refused_message,
    summary_job,
    ticket_message,
)
from pipeline.order_flow import (
    HUMAN_APPROVER,
    AutoPaperApprover,
    auto_paper_refusal,
    gate_window_end,
    limit_price,
    wall_clock,
)
from pipeline.reconcile import POLL_S as RECONCILE_POLL_S
from pipeline.reconcile import STALE_S as RECONCILE_STALE_S
from pipeline.reconcile import Reconciler, held_by_today
from pipeline.terminal import NO_ANSWER, WatchedTerminal
from tools.atomic_write import atomic_write_text
from tools.broker import ACTION_LOCK, BrokerError
from tools.config import AUTO_PAPER_APPROVAL, stop_file_set
from tools.feed import SIP_LAPSE_HINT, sip_refusal
from tools.market_calendar import (
    CalendarError,
    closed_reason,
    coverage_warning,
    day_times,
    session_hours,
)
from tools.scan import ScanCriteria, rejected_by_reason

OK = 0
REFUSED = 2
NOT_SCHEDULED = 3
ALREADY_RUNNING = 4
HELD = 5
STOPPED = 6  # Ctrl+C or a stop signal (SIGTERM) during the run

HEARTBEAT_S = 30.0
# #332: the heartbeat thread alerts once after this many failed beats in a row: 2 x 30 s, a
# beat before pipeline.watchdog.HEARTBEAT_STALE_S (90 s) can page "stale heartbeat", so run_day's
# own alert says it is alive first (a test keeps them in step). One failed beat never alerts.
PULSE_ALERT_AFTER = 2
CLOSE_WARNING = timedelta(minutes=3)  # not flat this long before the close: alert (#135)
# The reconciler (#155) and the flat-by job (#135): run_day refuses a broker unless both
# declare RUN_DAY_READY = True (the #199 runner-ordering note on #156).
SENDING_PREREQUISITES = ("pipeline.reconcile", "pipeline.flatten")
# Stop starting decisions when fewer tokens than this are left: a decision could not even
# make one call at the default max_tokens (16,000) doubled for a fallback.
MIN_TOKENS_TO_START = 32_000
# #304: how long the main thread may go without stamping its progress in each kind of step,
# before the watchdog reports it hung. Generous: a slow step must never page; a hang never
# ends. pipeline.watchdog.PROGRESS_MAX_S caps what it accepts (a test keeps them in step).
PROGRESS_MARGIN_S = 120  # beyond a wait's HEARTBEAT_S, and after "entries stopped"
START_WITHIN_S = 10 * 60  # starting the day: the journal and the start-of-day broker reads
# a scan: SCAN_BASE_S, and SCAN_PER_SYMBOL_S for each symbol of the universe (the first scan
# looks up each symbol's listing and SEC filings; 10 s timeouts)
SCAN_BASE_S = 5 * 60
SCAN_PER_SYMBOL_S = 5
# reading the day's earnings calendar after a scan (#230): at most one Alpha Vantage request
# (10 s timeouts), and none once a valid reply is saved for the day
CALENDAR_WITHIN_S = 5 * 60
# beyond max_plan_age_s: the debate's and the Trader's calls are not capped by the plan age
DECISION_MARGIN_S = 30 * 60
# one round of watching until flat: its broker reads, a pass of its own that may wait for the
# thread's flat-by pass to finish (each up to flatten.PASS_RUNNING_S), and a poll's sleep
WATCH_WITHIN_S = 15 * 60


class BrokerNotAllowed(RuntimeError):
    """run_day was given a broker before the reconciler and the flatten job are merged."""


def broker_allowed() -> tuple[bool, str]:
    """(True, "") only when every SENDING_PREREQUISITES module exists and declares
    RUN_DAY_READY = True; otherwise (False, why). The modules' own PRs set the flag."""
    for name in SENDING_PREREQUISITES:
        try:
            mod = importlib.import_module(name)
        except ModuleNotFoundError:
            return False, f"{name} is not merged yet (#155 reconciler, #135 flatten job)"
        if getattr(mod, "RUN_DAY_READY", None) is not True:
            return False, f"{name} does not declare RUN_DAY_READY = True"
    return True, ""


# ------------------------------------------------------------------------------------------
# The day's state, heartbeat and journal notes
# ------------------------------------------------------------------------------------------

@dataclass
class Day:
    config: RunDayConfig
    data: Any
    clients: Any
    journal: Journal
    clock: Callable[[], datetime]
    sleep: Callable[[float], None]
    terminal: WatchedTerminal
    state_dir: Path
    budget: DailyBudget | None = None
    broker: Any | None = None
    write: Callable[[str], None] = print
    phase: str = "starting"
    # #304: (when the main thread last stamped its progress, how long its current step may
    # take). One tuple, so the heartbeat thread never reads half of an update.
    progress: tuple[datetime, float] | None = None
    pulse_s: float | None = None  # the background heartbeat's period (None: HEARTBEAT_S)
    listings: dict[str, dict] = field(default_factory=dict)
    reporting: dict[str, dict] = field(default_factory=dict)
    # SymbolSkipped (#170, #230) or passed by the plan gate (#297) today: not retried, not
    # counted
    skipped: set[str] = field(default_factory=set)
    # #230: whether today's earnings calendar could prove any symbol clear at the last scan
    # (None: not read yet in this run); a change is journaled, a hold alerted
    calendar_clear: bool | None = None
    reconciler: Any | None = None  # with a broker: pipeline.reconcile.Reconciler (#155)
    # the reconciler's own client (verified every pass), so a decision's verify never blinds
    # it; None: it shares `broker` (tests)
    reconcile_broker: Any | None = None
    reconciled_at: datetime | None = None  # the end of its last completed pass
    reconcile_thread: Any | None = None
    pass_started_at: datetime | None = None  # a reconcile pass is under way since then
    limits: Any | None = None  # the checked limits (the flat-by guard on sends, #135)
    closed_out: bool = False  # the reconciler's final pass ran and what is open was checked
    feed_alerted: bool = False  # a refused-SIP alert was raised today (#271): once per run
    # A live path was requested (#285). run_day has no --live today (argparse refuses one);
    # any future live flag must set this, and run_day refuses to start with it in every mode.
    live: bool = False
    # #207: phone notifications (pipeline.notify). post() and job() never block or raise;
    # NULL_NOTIFIER (off) unless the live build found an accepted NTFY_TOPIC
    notifier: Any = NULL_NOTIFIER
    trade_watch: Any | None = None  # with a broker: the fills and closes job (TradeWatch)
    # A human can answer a ticket here: an interactive console. False under a service
    # (systemd: stdin is not a terminal): run_day then refuses approval_mode manual.
    # (The default is for tests: the live build, _build_live, always sets it.)
    console: bool = True
    owns_day: bool = False  # this process holds the single-instance lock
    started_day: date | None = None  # the run_day_start entry was journaled for this day
    ended: bool = False  # _end journaled run_day_end
    # #298 PR 2: a fresh read of the limits before each cycle and decision (the live build
    # passes load_checked_limits; None: only the STOP file is checked)
    limits_now: Callable[[], Any] | None = None
    entries_off: str | None = None  # why new entries are stopped now (None: allowed)
    # Claude API health: the metered client reports each call's final failure here (the live
    # build passes the same object to MeteredClient). An account failure, or STOP_AFTER failed
    # decisions in a row, sets api_stopped: no new decision for the rest of the day.
    api_health: ApiHealth = field(default_factory=ApiHealth)
    api_streak: ApiStreak = field(default_factory=ApiStreak)
    api_stopped: str | None = None

    def __post_init__(self) -> None:
        # the urgent alert goes out at the first refused call, from the thread that made it
        self.api_health.on_account = self.api_account_now

    @property
    def feed(self) -> str | None:
        """The market-data feed the day's data reads (#271; pipeline.data.LiveData.feed)."""
        feed = getattr(self.data, "feed", None)
        return feed if isinstance(feed, str) else None

    def feed_alert(self, message: str, **fields: Any) -> None:
        """The refused-SIP alert (#271), once per run; later refusals are journaled by their
        own entries (the scan's reason, the order's no_order) without a second bell."""
        if not self.feed_alerted:
            self.feed_alerted = True
            self.alert(message, feed=self.feed, **fields)

    @property
    def heartbeat_path(self) -> Path:
        return self.state_dir / "run_day.heartbeat.json"

    def note(self, status: str, **fields: Any) -> None:
        """A journal entry for the day (best effort: run_day never stops on a note)."""
        try:
            at = self.clock().astimezone(NY).isoformat()
        except Exception:  # noqa: BLE001
            at = None
        try:
            self.journal.append({"status": status, "at": at, **fields})
        except JournalError as exc:
            self.write(f"journal note failed ({status}): {exc}")
            self.notifier.post(journal_error_message(f"a {status} entry was not journaled",
                                                     exc), key=alert_key(f"journal:{status}"))

    def alert(self, message: str, *, notify: bool = True, **fields: Any) -> None:
        """A console ALERT line, a journal entry and a phone notification (decision 11,
        #207). `notify=False`: the phone already has it."""
        self.write(f"\aALERT: {message}")
        if notify:
            self.notify_alert(message)
        self.note("run_day_alert", message=message, **fields)

    def api_account_now(self, cls: str) -> None:
        """The first refused Claude call of the day (any thread): the urgent phone alert at
        once. decide_one writes the console line and the journal entry when the decision
        ends. Never blocks or raises (Notifier.post)."""
        self.notify_alert(account_alert(cls))

    def notify_alert(self, message: str) -> None:
        """The phone notification for an alert (#207): high priority, urgent for MANUAL
        ACTION NEEDED; a repeat within notify.DEDUPE_S is dropped. Never blocks."""
        self.notifier.post(alert_message(message), key=alert_key(message))

    def reconcile_alert(self, message: str) -> None:
        """The reconciler's alerts (it journals them itself as reconcile_alert): run_day's
        console, with the bell, and the phone."""
        self.write(f"\aALERT: {message}")
        self.notify_alert(message)

    def beat(self, phase: str | None = None, *, within_s: float | None = None) -> str | None:
        """Rewrite the heartbeat file (best effort). Only the main thread passes `within_s`:
        its progress stamp (#304), now, and how long the step it is in may take. The heartbeat
        and reconciler threads never pass it, so they never make a hung main thread look
        alive.

        Never raises (#332): returns None when the file was rewritten, else why it was not
        (the error's type and message). The heartbeat thread counts those; other callers go
        on, and the file simply ages."""
        try:
            Day._beat(self, phase, within_s)  # by name: a stand-in day (tests, the UI's) too
        except Exception as exc:  # noqa: BLE001 - a heartbeat never stops its caller
            return f"{type(exc).__name__}: {exc}"
        return None

    def _beat(self, phase: str | None, within_s: float | None) -> None:
        """beat()'s body: raises when the file is not rewritten (beat() catches it)."""
        if phase:
            self.phase = phase
        if within_s is not None:
            try:
                self.progress = (self.clock(), _progress_bound(within_s))
            except Exception:  # noqa: BLE001 - never stops a heartbeat; the last stamp stays
                pass  # and ages, so a main thread that cannot stamp is reported, not hidden.
                # Only if the day's very first stamp fails is there none: no hung check then.
        counts: dict[str, Any] = {}
        if self.budget is not None:
            try:
                s = self.budget.snapshot()
                counts = {k: s[k] for k in ("decisions", "tokens_used", "fmp_requests",
                                            "av_calls")}
                counts["tokens_reserved"] = sum(s["reservations"].values())
            except Exception as exc:  # noqa: BLE001 - a heartbeat never stops on the budget
                counts = {"budget": str(exc) if isinstance(exc, CapReached)
                          else f"unreadable ({type(exc).__name__})"}
        body = {"pid": os.getpid(), "at": self.clock().astimezone(NY).isoformat(),
                "phase": self.phase, **counts}
        if getattr(self, "reconciler", None) is not None:  # with a broker (#155)
            last = getattr(self, "reconciled_at", None)
            body["reconciled_at"] = last.astimezone(NY).isoformat() if last else None
            # a pass under way (pipeline.flatten --now never acts beside a busy run_day)
            running = getattr(self, "pass_started_at", None)
            body["reconcile_pass_started_at"] = (running.astimezone(NY).isoformat()
                                                 if running else None)
        progress = getattr(self, "progress", None)
        if progress is not None:  # #304: the main thread's last step (pipeline.watchdog)
            try:
                stamp = {"progress_at": progress[0].astimezone(NY).isoformat(),
                         "progress_within_s": _progress_bound(progress[1])}
            except Exception:  # noqa: BLE001 - a stamp beat() did not set is left out, never
                stamp = {}  # the heartbeat (and the watchdog then makes no hung check)
            body.update(stamp)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        # #213; on an error no temp file is left behind, and the next beat follows
        atomic_write_text(self.heartbeat_path, json.dumps(body, sort_keys=True))

    def wait_until(self, when: datetime, phase: str) -> None:
        """Sleep until `when`, rewriting the heartbeat (and the main thread's progress) at
        least every HEARTBEAT_S: a long wait is never a hung one."""
        within = HEARTBEAT_S + PROGRESS_MARGIN_S
        self.beat(phase, within_s=within)
        while True:
            left = (when - self.clock()).total_seconds()
            if left <= 0:
                return
            self.sleep(min(left, HEARTBEAT_S))
            self.beat(within_s=within)


# ------------------------------------------------------------------------------------------
# Scan and decisions
# ------------------------------------------------------------------------------------------

def _progress_bound(within_s: Any) -> float:
    """#304: a progress bound as written: an int or float, finite and above 0, seconds. Raises
    on anything else (a bool, a string, NaN, inf, 0 or less, an int too big for a float):
    stricter than pipeline.watchdog, which caps an inf or huge bound."""
    if isinstance(within_s, bool) or not isinstance(within_s, (int, float)):
        raise TypeError(f"progress bound {within_s!r} is not a number of seconds")
    bound = float(within_s)
    if not (math.isfinite(bound) and bound > 0):
        raise ValueError(f"progress bound {within_s!r}")
    return bound


def scan_within_s(day: Day) -> float:
    """#304: how long a scan of the day's universe may take (the watchdog's bound)."""
    return SCAN_BASE_S + SCAN_PER_SYMBOL_S * len(day.config.universe)


def scan_universe(day: Day, limits: Any) -> dict:
    """run_scan over the universe at clock(), with the listing (#168) and quarterly-reporting
    (#170) maps. Both are cached for the day: neither changes intraday."""
    now = day.clock()
    syms = list(day.config.universe)
    try:
        snaps = day.data.snapshots(syms)
    except Exception as exc:  # noqa: BLE001 - a data error is an empty scan, never a crash
        # #271: a refused SIP request alerts (the subscription may have lapsed); the scan is
        # empty and no other feed is tried
        lapse = sip_refusal(exc, day.feed)
        day.note("run_day_scan", ok=False, feed=day.feed,
                 reason=f"snapshots failed ({type(exc).__name__})"
                 + (f": {SIP_LAPSE_HINT}" if lapse else ""))
        if lapse:
            day.feed_alert(lapse)
        return {"candidates": [], "rejected": []}
    listings, reporting = {}, {}
    listing_down = sec_down = False  # after one failed request, ask no more this scan
    for s in syms:
        if s in day.listings:
            listings[s] = day.listings[s]
        elif listing_down:
            listings[s] = {"ok": False, "reason": "listing lookups stopped for this scan"}
        else:
            listings[s] = listing_input(day.data, s)
            if listings[s].get("fetch_failed") and not str(
                    listings[s].get("reason", "")).startswith("HTTP 404"):
                listing_down = True  # a failed lookup is asked again at the next scan
            elif not listings[s].get("fetch_failed"):
                day.listings[s] = listings[s]
        if s in day.reporting:
            reporting[s] = day.reporting[s]
        elif sec_down:
            reporting[s] = {"covered": False, "reason": "SEC lookups stopped for this scan"}
        else:
            reporting[s] = reporting_check(day.data, s, now)
            if reporting[s].get("fetch_failed"):
                sec_down = True
            else:
                day.reporting[s] = reporting[s]
    out = run_scan(snaps, ScanCriteria(), limits, now, listings=listings,
                   reporting=reporting)
    # #212: bounded per-criterion counts (fixed keys, no reason text), so a quiet day explains
    # itself; #271: the feed the snapshots came from
    day.note("run_day_scan", ok=True, feed=day.feed,
             candidates=[c["symbol"] for c in out["candidates"]],
             rejected=len(out["rejected"]), **rejected_by_reason(out["rejected"]))
    return out


def check_calendar(day: Day, limits: Any) -> dict:
    """#230: read today's Alpha Vantage calendar after a scan, even with no candidates, so a
    reply is saved on every trading day and the #385 reference (at most 7 days old) never
    ages out on a quiet stretch. pipeline.events.calendar_verdict: the day's cache fetches
    only when no valid reply is saved for today (and not within its retry wait), and the
    metered fetch counts that request toward the Alpha Vantage cap of 5 first.

    Journals `run_day_calendar` the first time in a run and whenever the verdict changes. A
    calendar that cannot prove any symbol clear alerts (no entry can be sent while it holds;
    each candidate is skipped by the event gate before any billed call); clearing again is a
    line. Never raises."""
    day.beat("calendar", within_s=CALENDAR_WITHIN_S)
    try:
        now = day.clock()
        verdict = calendar_verdict(day.data, now, gate_window_end(now, limits))
    except Exception as exc:  # noqa: BLE001 - a check that fails is not clear (fail closed)
        verdict = {"clear": False, "problems": [f"calendar check failed ({type(exc).__name__})"],
                   "fetched_at": None, "reference_day": None}
    clear = verdict["clear"] is True
    if clear == day.calendar_clear:
        return verdict
    first = day.calendar_clear is None
    day.calendar_clear = clear
    problems = [str(p)[:300] for p in verdict["problems"]][:5]
    day.note("run_day_calendar", clear=clear, problems=problems,
             fetched_at=verdict["fetched_at"], reference_day=verdict["reference_day"])
    if not clear:
        day.alert("the earnings calendar cannot prove any symbol clear: "
                  + "; ".join(problems) + ". No entry can be sent while it holds: each "
                  "candidate is skipped by the event gate before any billed call (not a "
                  "decision). Check: python -m pipeline.check_av_calendar")
    elif not first:
        day.write("the earnings calendar can prove symbols clear again: candidates go to the "
                  "event gate as usual")
    return verdict


def _stop_reason(budget: DailyBudget) -> str | None:
    """Why no further decision may start, or None."""
    try:
        s = budget.snapshot()
    except CapReached as exc:
        return str(exc)
    if s["decisions"] >= budget.caps.max_decisions:
        return f"decision cap reached ({budget.caps.max_decisions} today)"
    left = budget.caps.max_tokens - budget.tokens_committed(s)
    if left < MIN_TOKENS_TO_START:
        return f"token cap: {left} tokens left, fewer than one call needs"
    return None


def decide_one(day: Day, symbol: str, limits: Any) -> str | None:
    """One decision for `symbol`. Returns a reason to stop the day (a cap), or None."""
    assert day.budget is not None
    start = day.clock()
    age = timedelta(seconds=limits.max_plan_age_s)
    # The plan-age clock starts after the free SEC check, when the decision is counted: the
    # ticket's deadline counts from there, never later than the plan's expiry.
    due = {"at": start + age}
    asker = day.terminal.asker(lambda: due["at"], day.clock)

    def ask(prompt: str) -> str:  # #207: the phone hears of a ticket as it is asked
        if not day.console:  # switched to manual during a run without a console
            day.alert(f"approval_mode is manual but run_day has no console: the {symbol} "
                      "ticket is declined, nobody can answer it. Set approval_mode "
                      "auto_paper (paper only), or run run_day from a console")
            return NO_ANSWER
        try:
            day.notifier.post(ticket_message(
                symbol, due["at"].astimezone(NY).strftime("%H:%M:%S ET")))
        except Exception:  # noqa: BLE001 - a notification never touches the approval
            pass
        return asker(prompt)

    # #285: an approver only when this run STARTED in auto_paper (run_day checked paper and no
    # live flag), so a run started in manual never auto-approves. approve() reads the limits
    # again at every ticket: set to manual, the next ticket asks the human; set back to
    # auto_paper in a run that started in it, auto approval resumes.
    approver = (AutoPaperApprover(day.write) if limits.approval_mode == AUTO_PAPER_APPROVAL
                else None)
    budget = day.budget
    day.terminal.last_timed_out = False  # S4: never carried over from the last decision

    def count_it() -> None:
        budget.start_decision(symbol)  # CapReached: no billed call is made
        due["at"] = day.clock() + age
        day.beat(f"deciding {symbol}", within_s=limits.max_plan_age_s + DECISION_MARGIN_S)

    day.write(f"\n=== decision: {symbol} at {start.astimezone(NY):%H:%M:%S} ET ===")
    day.api_health.begin()
    try:
        result = run_decision(symbol, data=day.data, clients=day.clients, journal=day.journal,
                              clock=day.clock, ask=ask,
                              broker=GuardedBroker(day) if day.broker is not None else None,
                              before_analysts=count_it, approver=approver)
    except SymbolSkipped as exc:  # #170, #230: not a decision, nothing counted, not retried
        day.skipped.add(symbol)    # today
        by = " by the event gate" if getattr(exc, "kind", None) == EVENT_GATE_SKIP else ""
        day.write(f"{symbol} skipped{by} before any billed call (not a decision): {exc.reason}")
        return None
    except AlreadyDecided:
        return None
    except CapReached as exc:
        day.note("run_day_cap", reason=str(exc))
        return str(exc)
    except ValueError as exc:  # a config or validation problem: stop the day, safely
        day.alert(f"decision for {symbol} stopped ({type(exc).__name__}): {exc}")
        return f"stopped: {type(exc).__name__}"
    except Exception as exc:  # noqa: BLE001 - one decision's crash never ends the day
        day.alert(f"decision for {symbol} failed ({type(exc).__name__})", symbol=symbol)
        return api_verdict(day, symbol, None)
    if getattr(result, "pre_ai", False) is True:  # #297: not a decision, nothing counted
        day.skipped.add(symbol)  # not checked again today, like a #170 skip
        gate = result.plan_gate
        day.write(f"{symbol}: PASS before the AI (no_plans: {gate.reason}); no model called, "
                  "not counted as a decision")
        if getattr(result, "record_error", None):
            day.alert(f"{symbol}: {result.record_error}", symbol=symbol)
        return api_verdict(day, symbol, result)  # closes the API window; no call was made
    if day.terminal.last_timed_out:
        day.note("run_day_approval_timeout", symbol=symbol, run_id=result.ledger_run_id)
    if getattr(result, "record_error", None):
        day.alert(f"{symbol}: {result.record_error}", symbol=symbol)
    outcome = getattr(result, "outcome", None)
    if outcome is not None and SIP_LAPSE_HINT in str(getattr(outcome, "reason", None) or ""):
        day.feed_alert(f"{symbol}: no order: {outcome.reason}. There is no IEX fallback: "
                       "check the subscription, then run python -m pipeline.check_sip during "
                       "market hours.", symbol=symbol)  # #271
    if outcome is not None:
        day.write(f"{symbol}: {outcome.status}" + (f" ({outcome.reason})"
                                                   if outcome.reason else ""))
        _notify_answer(day, symbol, result, approver)
    return api_verdict(day, symbol, result)


def api_stop(day: Day) -> str | None:
    """Why no new decision may start on Claude API grounds, or None: the day's stop, or an
    account failure seen since (a late call of an abandoned analyst, say)."""
    if day.api_stopped is None and is_account(day.api_health.account_failure):
        day.api_stopped = _api_stop_reason(day.api_health.account_failure)
        day.alert(account_alert(day.api_health.account_failure), notify=False,
                  failure_class=day.api_health.account_failure)
    return day.api_stopped


def _api_stop_reason(cls: str | None) -> str:
    return f"no new decisions: Claude API {cls} failure"


def api_verdict(day: Day, symbol: str, result: Any) -> str | None:
    """After a decision: was it a failed decision (an API failure, and no model decision
    from the Trader)? Calls still waiting on the API when an undecided decision ends (given up
    at the analysts' timeout) count as HANGING. Journals a failed decision as
    run_day_api_failure, keeps the streak, and returns why the day stops making decisions, or
    None. Never touches the decision's outcome. (The alerts name the symbol as last_symbol:
    the decision itself is its own journal entry.)"""
    api = day.api_health.end()
    account = day.api_health.account_failure
    trader = getattr(result, "trader", None)
    decided = trader is not None and getattr(trader, "ok", False) is True
    classes = list(api.classes) + ([HANGING] if api.in_flight and not decided else [])
    failed = bool(classes) and not decided
    if failed:
        cls = worst(classes)
        fields: dict[str, Any] = {"in_a_row": day.api_streak.count + 1}
        day.note("run_day_api_failure", symbol=symbol,
                 run_id=getattr(result, "ledger_run_id", None), failure_class=cls,
                 classes=sorted(set(classes)), **({} if is_account(cls) else fields))
        day.write(f"{symbol}: failed on the Claude API ({cls}: {MEANINGS.get(cls, cls)})")
    if is_account(account):
        if day.api_stopped is None:
            day.api_stopped = _api_stop_reason(account)
            day.alert(account_alert(account), notify=False, last_symbol=symbol,
                      failure_class=account)
        return day.api_stopped
    if not failed:
        if api.replies:  # the API answered and nothing failed: the count starts again
            day.api_streak.succeeded()
        return None
    warn, stop = day.api_streak.failed(day.clock())
    n, cls = day.api_streak.count, worst(classes)
    what = f"{MEANINGS.get(cls, cls)}, {cls}"
    if stop:
        day.api_stopped = f"no new decisions: {n} decisions in a row failed on the Claude API"
        day.alert(f"Claude API: {n} decisions in a row failed on API errors (the last: {what})."
                  " No new decisions today. The reconciler and the flat-by keep running. "
                  "Check status.anthropic.com, and python -m pipeline.check_anthropic",
                  last_symbol=symbol, failure_class=cls, in_a_row=n)
        return day.api_stopped
    if warn:
        day.alert(f"Claude API: {n} decisions in a row failed on API errors (the last: {what})."
                  f" At {day.api_streak.stop_after} in a row, no new decisions today",
                  last_symbol=symbol, failure_class=cls, in_a_row=n)
    return None


def _notify_answer(day: Day, symbol: str, result: Any, approver: Any) -> None:
    """#207: a BUY's outcome on the phone: who answered, and the order as the tools built it
    (the re-checked order when there is one). Never raises."""
    try:
        outcome = result.outcome
        p = getattr(outcome, "recheck", None) or getattr(outcome, "proposal", None)
        order = getattr(p, "order", None) if p is not None else None
        by = (AUTO_PAPER_APPROVAL if approver is not None
              and getattr(approver, "last_answer", None) == "yes" else HUMAN_APPROVER)
        sent = getattr(getattr(result, "sent", None), "status", None)
        day.notifier.post(answer_message(
            symbol, str(outcome.status), getattr(outcome, "reason", None), approved_by=by,
            order=order, limit=limit_price(p) if order is not None else None,
            sent=sent if isinstance(sent, str) else None))
    except Exception:  # noqa: BLE001 - a notification never touches the decision
        pass


# ------------------------------------------------------------------------------------------
# The reconciler (#155): a thread, its health, and the guard on sends
# ------------------------------------------------------------------------------------------

def reconcile_pass(day: Day, *, final: bool = False) -> bool:
    """One reconcile pass under the broker's action lock; records its end time. False when it
    failed (the reconciler's own alerts say why; an unexpected error is alerted here)."""
    if day.reconciler is None:
        return True
    try:
        with ACTION_LOCK:
            day.pass_started_at = day.clock()
            day.beat()  # the pass start is in the heartbeat (pipeline.flatten --now)
            try:
                report = day.reconciler.pass_once(final=final)
            finally:
                day.pass_started_at = None
    except Exception as exc:  # noqa: BLE001 - never kill the thread; staleness tells run_day
        day.alert(f"the reconcile pass failed ({type(exc).__name__}): {exc}")
        return False
    finally:
        if day.trade_watch is not None:  # #207: fills and closes, read in the notify worker
            day.notifier.job("trades", day.trade_watch)
    if not report.get("complete"):
        return False  # it could not see everything (it alerted): not a pass for health
    day.reconciled_at = day.clock()
    day.beat()
    return True


def reconcile_problem(day: Day) -> str | None:
    """Why new entries must stop because the reconciler is not watching, or None. No broker:
    nothing to watch."""
    if day.reconciler is None:
        return None
    thread = day.reconcile_thread
    if thread is not None and not thread.is_alive():
        return "the reconciler thread has stopped"
    last = day.reconciled_at
    if last is None:
        return "the reconciler has not completed a pass yet"
    age = (day.clock() - last).total_seconds()
    if age > RECONCILE_STALE_S:
        return f"the reconciler's last pass was {int(age)} s ago (more than {RECONCILE_STALE_S})"
    return None


class _Reconcile(threading.Thread):
    """Runs a reconcile pass every `period` (reconcile.POLL_S) seconds."""

    def __init__(self, day: Day, period: float = RECONCILE_POLL_S) -> None:
        super().__init__(daemon=True, name="run-day-reconcile")
        self.day, self.period = day, period
        self._stop_event = threading.Event()

    def run(self) -> None:
        while not self._stop_event.is_set():
            reconcile_pass(self.day)
            if self._stop_event.wait(self.period):
                return

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=30)


class GuardedBroker:
    """The broker a decision sends through: its paper-account check (which pipeline/send.py
    makes before any POST) refuses while the reconciler is not watching, so nothing is sent
    then (the order is journaled not sent). Everything else passes through."""

    def __init__(self, day: Day) -> None:
        self._day = day

    def verify_paper_account(self) -> dict:
        why = reconcile_problem(self._day)
        limits = self._day.limits
        if why is None and limits is not None and flat_by_reached(self._day.clock(), limits):
            why = "the flat-by time has passed: no new entries (#135)"
        if why is not None:
            self._day.alert(f"send refused: {why}")
            raise BrokerError(f"send refused: {why}")
        return self._day.broker.verify_paper_account()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._day.broker, name)


def held_from_earlier_days(day: Day, now: datetime) -> list[str]:
    """Start-of-day check (decision 8): client_order_ids of orders SENT on an earlier day
    that may still hold a position. Unsent approvals past their plan are expired first."""
    day.journal.expire_unsent(now)
    today = now.astimezone(NY).date()
    return [cid for cid, o in day.journal.orders().items()
            if o.open and o.sent and o.status != APPROVED
            and o.approved_at.astimezone(NY).date() < today]


EARLIER_DAY = ("from an earlier day: not closed automatically (decision 8). Check it in the "
               "Alpaca paper dashboard, then resolve the block: python -m journal.resolve")


def block(day: Day, kind: str, key: str, reason: str, **fields: Any) -> None:
    """Open a reconcile block (once per key): every new entry stops until Ivan resolves it
    (risk_check). This is decision 8's kill switch. A block that cannot be written alerts;
    the day is held either way."""
    try:
        day.journal.add_block(kind, key, reason, day.clock(), **fields)
    except JournalError as exc:
        day.alert(f"could not journal a block ({kind}: {reason}): {exc}")


def block_held(day: Day, held: list[str]) -> None:
    """Decision 8: block each order from an earlier day that may still hold a position (the
    same key the reconciler uses for one, so never twice)."""
    try:
        orders = day.journal.orders()
    except JournalError:
        orders = {}
    for cid in held:
        sym = orders[cid].symbol if cid in orders else None
        block(day, "unprotected", f"earlier-day:{cid}",
              f"{sym}: an order sent on an earlier day ({cid}) may still hold a position, "
              + EARLIER_DAY, symbol=sym, client_order_id=cid)


def broker_start_check(day: Day, today: date
                       ) -> tuple[list[str], list[str], list[str]] | None:
    """#209, #257: before the reconciler starts, what AT THE BROKER no order sent today
    explains, matched BY ORDER, never by symbol. Each is blocked:
      - an open order, unless it is an order sent today (its client_order_id, same symbol) or
        one of their bracket legs (the leg ids their lookups show);
      - a position, unless it is long and no larger than what today's orders still hold
        (held_by_today). Partly explained is unexplained: a position larger than today's
        fills explain is blocked in full;
      - an open order that cannot be read;
      - a position that cannot be read (#322): no usable symbol, side or quantity (a
        finite number other than 0; above 0 for a long, as Alpaca reports a short's below
        0). It is unexplained and blocked like any other, as pipeline.reconcile does, never
        a reason to stop judging the rest. So is every position in a symbol the broker lists
        more than once (one position per symbol: each alone could hide the other).
    So an earlier day's leftover (or something placed by hand) in a symbol also traded today
    holds the day like any other, on a run_day restart too. A close the reconciler placed (at
    the flat-by, or for an orphan or an unprotected position) has an Alpaca-made id that
    nothing records, so one still working at a restart holds the day as well (fail closed).

    #266: when everything the first read finds unexplained is a long position in a symbol
    with an order sent today (the only finding a fill of today's between its lookups and the
    positions read can cause: a restart while an entry is working), everything is read once
    more, inside the same ACTION_LOCK, and only what that second read finds is blocked. Any
    other finding (an open order, an unreadable one, a short, a position in a symbol not
    traded today) is evidence a fill cannot explain: it is blocked from the first read, with
    no re-read. Each read alone can only over-count what is unexplained (held_by_today takes
    today's fills from before the positions read and their sales from after it), so an
    earlier day's leftover still there is found by the second read too and holds the day.
    This rests on #257's assumption that the positions endpoint already reflects a fill an
    earlier order lookup showed. A second read that fails in any way holds the day and
    blocks what the first read found (fail closed). A re-read that changed the findings is
    journaled (run_day_start_reread, both reads).

    Returns (those, what of today's is at the broker: positions and working entries, the
    symbols with an order sent today that also hold something unexplained: --now leaves all
    of such a symbol alone, #265), ([], ...) when clean; None when the broker cannot be
    checked, or its positions reply is not a list, or an order lookup or the open orders
    cannot be read (the caller holds the day: fail closed; a single position it cannot read
    is blocked instead, #322). Reads only: nothing is closed or cancelled (decision 8). The
    account flags are the paper-account check's. Today's orders are looked up before AND
    after the positions read (held_by_today)."""
    broker = day.reconcile_broker or day.broker
    reread_failed: Exception | None = None
    try:
        orders = day.journal.orders()
        sent_today = {cid: o for cid, o in orders.items()
                      if o.sent and o.approved_at.astimezone(NY).date() == today}
        with ACTION_LOCK:
            broker.verify_paper_account()  # active, not blocked or suspended, no shorting
            first = _start_findings(sent_today, *_start_read(broker, sent_today))
            judged = first
            if first.found and first.reread_may_clear:  # #266: once more before blocking
                try:
                    judged = _start_findings(sent_today, *_start_read(broker, sent_today))
                except Exception as exc:  # noqa: BLE001 - the first read's blocks are kept
                    reread_failed = exc
        if reread_failed is not None:  # written outside the broker lock, then re-raised
            for kind, key, reason, fields in first.blocks:
                block(day, kind, key, reason, **fields)
            raise reread_failed
    except (BrokerError, JournalError, KeyError, TypeError, ValueError,
            ArithmeticError) as exc:
        day.alert(f"the start-of-day broker check failed ({type(exc).__name__}: {exc}): no "
                  "decisions today (fail closed)")
        return None
    if sorted(judged.found) != sorted(first.found):  # the re-read changed the findings
        day.write("the start-of-day broker check read the broker again: first read "
                  + ("; ".join(first.found) or "-") + "; second read "
                  + ("; ".join(judged.found) or "nothing unexplained"))
        day.note("run_day_start_reread", first_read=first.found, second_read=judged.found)
    for kind, key, reason, fields in judged.blocks:
        block(day, kind, key, reason, **fields)
    return judged.found, judged.todays, judged.mixed


def _start_read(broker: Any, sent_today: dict[str, OrderState]
                ) -> tuple[dict[str, dict | None], list[dict], dict[str, dict | None], dict]:
    """One read for broker_start_check (under ACTION_LOCK): today's orders looked up, the
    positions, today's orders again, the open orders."""
    before = {cid: broker.get_order_by_client_id(cid) for cid in sent_today}
    positions = broker.list_positions()
    after = {cid: broker.get_order_by_client_id(cid) for cid in sent_today}
    listing = broker.list_open_orders_checked()
    return before, positions, after, listing


@dataclass
class StartFindings:
    """broker_start_check's judgement of one read: what is unexplained (`found`), what of
    today's is there (`todays`), the symbols holding both (`mixed`), and the blocks to open
    as (kind, key, reason, fields). Nothing is written while judging."""
    found: list[str] = field(default_factory=list)
    todays: list[str] = field(default_factory=list)
    mixed: list[str] = field(default_factory=list)
    blocks: list[tuple[str, str, str, dict]] = field(default_factory=list)
    # every finding is a long position in a symbol with an order sent today: what a fill
    # between the reads can cause, so a second read may clear it (#266)
    reread_may_clear: bool = True


def _start_findings(sent_today: dict[str, OrderState], before: dict[str, dict | None],
                    positions: list[dict], after: dict[str, dict | None], listing: dict
                    ) -> StartFindings:
    """broker_start_check's judgement of one read. Pure: no broker call, no journal write."""
    out = StartFindings()
    held, leg_ids = held_by_today(sent_today, before, after)
    unexplained: set[str | None] = set()
    read = [_position_fields(pos) for pos in positions]
    listed = [sym for sym, _side, _qty in read if sym is not None]
    for sym, side, qty in read:
        mine = held.get(sym, Decimal(0)) if sym is not None else Decimal(0)
        shares = _shares(qty)
        if mine > 0:
            out.todays.append(f"{sym} position ({_shown(shares, qty)} shares)")
        readable = (sym is not None and shares is not None
                    and (side == "short" and shares != 0 or side == "long" and shares > 0))
        twice = sym is not None and listed.count(sym) > 1
        if readable and not twice and side == "long" and shares <= mine:
            continue
        unexplained.add(sym)
        if not readable or twice or side != "long" or not any(o.symbol == sym
                                                              for o in sent_today.values()):
            out.reread_may_clear = False  # a fill between the reads cannot cause it
        if not readable:  # #322: unexplained, blocked like any other
            what = (f"a position that cannot be read (symbol {sym or 'unreadable'}, side "
                    f"{_shown(None, side)}, qty {_shown(None, qty)})")
            why = "it cannot be judged"
        elif twice:
            what = f"a {side} position in {sym} ({shares} shares)"
            why = "the broker lists more than one position in it"
        else:
            what = f"a {side} position in {sym} ({shares} shares)"
            why = (f"orders sent today explain only {mine} of them" if mine > 0
                   else "not from an order sent today")
        out.found.append(f"{what}: {why}")
        out.blocks.append(("orphan", f"start-of-day:{sym or 'unreadable-position'}",
                           f"{what} at the start of the day, {why}: " + EARLIER_DAY,
                           {"symbol": sym}))
    for o in listing["orders"]:
        entry = sent_today.get(o.get("client_order_id"))
        if entry is not None and entry.symbol == o["symbol"]:
            out.todays.append(f"{o['symbol']} entry order ({o['status']})")
            continue
        if o["id"] in leg_ids:
            continue
        unexplained.add(o["symbol"])
        out.reread_may_clear = False
        what = f"an open {o['type']} {o['side']} order in {o['symbol']} ({o['id']})"
        out.found.append(what)
        out.blocks.append(("orphan", f"start-of-day-order:{o['id']}",
                           f"{what} at the start of the day, not from an order sent today: "
                           + EARLIER_DAY, {"symbol": o["symbol"]}))
    for u in listing["unreadable"]:
        unexplained.add(u.get("symbol"))
        out.reread_may_clear = False
        what = f"an open order that cannot be read (id {u.get('id')}, symbol {u.get('symbol')})"
        out.found.append(what)
        out.blocks.append(("unreadable_order",
                           f"unreadable:{u.get('id') or u.get('symbol') or u.get('why')}",
                           f"{what} at the start of the day: " + EARLIER_DAY,
                           {"symbol": u.get("symbol")}))
    # pipeline.flatten --now (today_only) matches by order too (#265): it blocks such a
    # symbol and closes nothing in it, today's shares included, so the alert says so
    any_today = {o.symbol for o in sent_today.values()}
    out.mixed = sorted(s for s in any_today & unexplained if s is not None)
    return out


def _position_fields(pos: object) -> tuple[str | None, object, object]:
    """(symbol, side, qty) of one position from the broker (#322). The symbol is the
    broker's text exactly as given (an odd one never matches today's orders and is named in
    its block) when it is 1 to 32 printable ASCII characters with no surrounding space, else
    None. Never stripped or upper-cased: " SPY" must not match today's SPY. Never raises."""
    if not isinstance(pos, dict):
        return None, None, None
    raw = pos.get("symbol")
    ok = (isinstance(raw, str) and 0 < len(raw) <= 32 and raw == raw.strip()
          and raw.isascii() and raw.isprintable())
    return (raw if ok else None), pos.get("side"), pos.get("qty")


def _shown(shares: Decimal | None, raw: object) -> str:
    """A quantity or side for an alert: the Decimal when there is one, else a short repr
    (never a long or multi-line text in the journal)."""
    return str(shares) if shares is not None else repr(raw)[:24]


def _shares(qty: object) -> Decimal | None:
    """A position's quantity as a finite Decimal, else None (unreadable, #322). Never
    raises."""
    if isinstance(qty, bool):
        return None
    try:
        shares = Decimal(str(qty))
        return shares if shares.is_finite() else None
    except (TypeError, ValueError, ArithmeticError):
        return None


def _held_unwatched(day: Day, todays: list[str] | None = None,
                    mixed: list[str] | None = None) -> None:
    """A held day starts no reconciler, so nothing watches or flattens today's positions (a
    restart): say so (#135 review). None: the broker could not be read, so say it may hold
    some. `mixed`: symbols with an order sent today that also hold something no order sent
    today explains; pipeline.flatten --now matches by order (#265) and leaves such a symbol
    alone, today's shares in it too, so those are for the dashboard (#257)."""
    if todays == []:
        return
    if todays is None:  # the broker could not be read: only if an order was sent today
        try:
            today = day.clock().astimezone(NY).date()
            if not any(o.sent and o.approved_at.astimezone(NY).date() == today
                       for o in day.journal.orders().values()):
                return
        except JournalError:
            pass  # cannot tell: say it
    what = ("; ".join(todays) if todays else
            "any position of today's (the broker could not be read)")
    if mixed:
        how = ("close today's shares in the Alpaca paper dashboard. python -m "
               "pipeline.flatten --now leaves alone every symbol that also holds what an "
               "earlier day left (it blocks it and closes nothing there): "
               + ", ".join(mixed))
    else:
        how = "check the Alpaca paper dashboard, or run python -m pipeline.flatten --now"
    day.alert(f"held: run_day will not watch or flatten {what}. MANUAL ACTION NEEDED: {how}")


def _unsettled_sends(day: Day) -> list[str]:
    """Orders whose send may still reach the broker (submitting, send unknown): never flat
    while one is (the reconciler settles each within its lost-send grace). Unreadable
    journal: one line saying so."""
    try:
        orders = day.journal.orders()
    except JournalError:
        return ["the journal cannot be read"]
    return [f"a send of {o.symbol} not settled yet ({o.status})" for o in orders.values()
            if o.status in (SUBMITTING, SEND_UNKNOWN)]


def started_today(journal: Journal, today: date) -> bool:
    return any(e.get("status") == "run_day_start" and e.get("day") == today.isoformat()
               for e in journal.entries())


def skipped_today(journal: Journal, today: date) -> set[str]:
    """Symbols run_decision settled today before any analyst, from the journal, so a
    restarted run_day does not check them again: skipped (#170 SEC reporting, #230 event gate),
    or a PASS the plan gate decided (#297: forced_pass "no_plans" with pre_ai true)."""
    out = set()
    for e in journal.entries():
        at = e.get("checked_at")
        before_ai = e.get("status") == "skipped" or (
            e.get("status") == "pass" and e.get("pre_ai") is True)
        if before_ai and isinstance(at, str) and isinstance(e.get("symbol"), str):
            try:
                if datetime.fromisoformat(at).astimezone(NY).date() == today:
                    out.add(e["symbol"])
            except ValueError:
                continue
    return out


# ------------------------------------------------------------------------------------------
# The day
# ------------------------------------------------------------------------------------------

def run_day(day: Day, *, limits: Any | None = None) -> int:
    """Run one trading day. Returns an exit code (OK, REFUSED, ALREADY_RUNNING, HELD,
    STOPPED). At the end it waits at most notify.CLOSE_WAIT_S for queued notifications to go
    out."""
    try:
        return _run_day(day, limits)
    except KeyboardInterrupt:  # Ctrl+C, or SIGTERM through _stop_on_signal
        return _stopped(day)
    finally:
        day.notifier.close()


def _stopped(day: Day) -> int:
    """STOPPED: the run was interrupted. By now _locked_day's finally tried to make the
    reconciler's last pass and alerted if anything is still open (close_out). Say that
    run_day stopped, end the day's record and mark the heartbeat, so the UI and a watchdog
    see a stop, not a normal end."""
    if not day.owns_day:  # stopped before taking the lock: another run may own the day
        day.write("run_day was stopped before its day started")
        return STOPPED
    last = ("" if day.reconcile_thread is None or day.closed_out else
            " The reconciler's last pass may not have completed.")
    if day.ended:  # stopped after the day's end: the watch until flat already ran
        day.alert(f"run_day was stopped (Ctrl+C or a stop signal) after its day ended.{last}")
    else:
        day.alert("run_day was stopped (Ctrl+C or a stop signal): it no longer watches the "
                  "account and will not flatten at the flat-by. Check with python -m "
                  f"pipeline.flatten --check.{last}")
    if day.started_day is not None and not day.ended:
        counts = _counts(day)
        reason = "stopped (Ctrl+C or a stop signal)"
        day.note("run_day_end", day=day.started_day.isoformat(), reason=reason, **counts)
        day.notifier.job("summary", summary_job(day.journal, day.started_day, counts, reason))
    # after a normal end the heartbeat already says "ended": a watchdog must not page for a
    # day that is over
    _last_beat(day, "ended" if day.ended else "stopped")
    return STOPPED


def _last_beat(day: Day, phase: str) -> None:
    """The day's last heartbeat. Its failure is printed (#332): no thread beats after it, so
    the watchdog would otherwise page a day that is over with nothing saying why."""
    why = day.beat(phase)
    if why is not None:
        day.write(f"the last heartbeat ({phase}) was not written ({why}): the watchdog may "
                  "report run_day stale although its day is over")


def _stop_on_signal(signum: int, frame: Any) -> None:
    """SIGTERM handler: stop exactly as Ctrl+C does. A second stop signal is ignored, so the
    last reconcile pass can finish (systemd kills the process after TimeoutStopSec anyway). A
    second Ctrl+C is not ignored: a human at the console can still force the exit."""
    signal.signal(signum, signal.SIG_IGN)
    raise KeyboardInterrupt


def install_stop_signal() -> None:
    """Route SIGTERM to the Ctrl+C path (the CLI only; never in tests or imports)."""
    signal.signal(signal.SIGTERM, _stop_on_signal)


def has_console() -> bool:
    """True when stdin is an interactive console, where a human can answer a ticket."""
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def _refused(day: Day, why: str) -> int:
    """REFUSED: the console line and a phone notification (#207)."""
    day.write(f"refused: {why}")
    day.notifier.post(refused_message(why))
    return REFUSED


def _run_day(day: Day, limits: Any | None) -> int:
    if day.broker is not None:
        allowed, why = broker_allowed()
        if not allowed:
            return _refused(day, "no broker until the reconciler and flatten job are merged: "
                                 f"{why}")
    try:
        limits = load_checked_limits(limits)
    except ValueError as exc:
        return _refused(day, str(exc))
    if limits.paper is not True:
        return _refused(day, "paper must be true (CLAUDE.md rule 6)")
    if day.live:  # #285: run_day is paper only (CLAUDE.md rule 6), in every approval mode
        return _refused(day, "run_day is paper only and never runs with a live flag")
    if limits.approval_mode != AUTO_PAPER_APPROVAL and not day.console:
        day.alert("refused to start: approval_mode is manual but run_day has no console, so "
                  "nobody can answer a ticket. MANUAL ACTION NEEDED: set approval_mode "
                  "auto_paper in config/limits.json (paper only), or run run_day from a "
                  "console")
        return REFUSED
    if limits.approval_mode == AUTO_PAPER_APPROVAL:  # #285: paper only, never with live
        why = auto_paper_refusal(limits, live=day.live)
        if why is not None:
            return _refused(day, why)
        day.write("approval_mode auto_paper: tickets are answered yes without a human, on the "
                  "Alpaca PAPER account only. To stop new entries: create config/STOP (or set "
                  "trading_enabled false).")
    day.limits = limits
    now = day.clock()
    today = now.astimezone(NY).date()
    warning = coverage_warning(today)  # #141: on the real path, every run
    if warning:
        day.alert(f"calendar: {warning}")
    try:
        with exclusive_file_lock(day.state_dir / "run_day.lock", timeout_s=0):
            day.owns_day = True  # stays True: _stopped runs after the lock is released
            return _locked_day(day, limits, now, today)
    except LockTimeout:
        day.write("another run_day is already running: exiting")
        return ALREADY_RUNNING


def _locked_day(day: Day, limits: Any, now: datetime, today: date) -> int:
    # S5: ONE budget for the run. The live build made it for the metered client and data;
    # if the New York day changed since, refuse rather than count against two days.
    if day.budget is None:
        day.budget = DailyBudget(day.config.caps, today, day.state_dir)
    elif day.budget.day != today:
        return _refused(day, "the New York day changed during start-up; start again")
    elif Path(day.budget.state_dir).resolve() != Path(day.state_dir).resolve():
        return _refused(day, "the budget and the day use different state folders")
    budget = day.budget
    try:
        budget.open_day(started_today=started_today(day.journal, today))
    except CapReached as exc:
        day.alert(f"daily budget closed: {exc}")
        day.note("run_day_end", day=today.isoformat(), reason=str(exc))
        return OK
    except JournalError as exc:
        return _refused(day, f"journal unreadable: {exc}")
    try:
        day.skipped |= skipped_today(day.journal, today)
        # S6: the day-started marker is REQUIRED: without it, a lost budget file could
        # later read as a fresh day.
        day.journal.append({"status": "run_day_start", "day": today.isoformat(),
                            "at": day.clock().astimezone(NY).isoformat(), "pid": os.getpid(),
                            "caps": vars(day.config.caps), "feed": day.feed,
                            "approval_mode": limits.approval_mode,
                            "universe": list(day.config.universe)})
    except JournalError as exc:
        day.write(f"\aALERT: refused: the run_day_start entry could not be journaled: {exc}")
        day.notifier.post(refused_message(
            f"the run_day_start entry could not be journaled: {exc}"))
        return REFUSED
    day.started_day = today
    day.beat("started", within_s=START_WITHIN_S)  # #304: progress stamped before the pulse
    pulse = _Pulse(day)
    pulse.start()
    if day.broker is not None:  # the thread starts after the held check (_the_day)
        # its alerts through run_day's console, with the bell (the reconciler journals
        # them itself as reconcile_alert)
        day.reconciler = Reconciler(day.journal, day.reconcile_broker or day.broker,
                                    clock=day.clock, limits=limits,
                                    alert=day.reconcile_alert)  # console and phone (#207)
        if day.notifier.enabled:  # #207: fills and closes, checked in the notify worker
            day.trade_watch = TradeWatch(day.journal)
            day.trade_watch.baseline()  # what is already filled or closed is not announced
    try:
        return _the_day(day, limits, now, today, budget)
    except CapReached as exc:  # S9: a budget doubt anywhere ends the day cleanly
        return _end(day, today, str(exc))
    except Exception as exc:  # noqa: BLE001 - S9: never exit without run_day_end
        day.alert(f"run_day stopped on an unexpected error ({type(exc).__name__})")
        return _end(day, today, f"error: {type(exc).__name__}")
    finally:
        close_out(day)  # never on a held day: the thread never started
        pulse.stop()


class _Pulse(threading.Thread):
    """Rewrites the heartbeat every day.pulse_s (default HEARTBEAT_S) seconds of real time,
    so a decision (analysts, debate, Trader, up to max_plan_age_s of approval) never looks
    like a stopped run."""

    def __init__(self, day: Day) -> None:
        super().__init__(daemon=True, name="run-day-heartbeat")
        self.day = day
        self._stop_event = threading.Event()

    def run(self) -> None:
        period = self.day.pulse_s if self.day.pulse_s is not None else HEARTBEAT_S
        failed = 0  # beats in a row that did not rewrite the file (#332)
        while not self._stop_event.wait(period):
            try:
                why = self.day.beat()
            except Exception as exc:  # noqa: BLE001 - beat() never raises; if it ever did,
                why = f"{type(exc).__name__}: {exc}"  # the thread still lives (#332)
            failed = self._after_beat(failed, why)

    def _after_beat(self, failed: int, why: str | None) -> int:
        """#332: a failed beat is logged once, then the thread keeps beating. PULSE_ALERT_AFTER
        failures in a row are alerted once (run_day is alive, but the watchdog may soon report
        its heartbeat stale); a beat that works again is logged. Returns the new count, which
        a failed log line never changes. Never raises."""
        count = 0 if why is None else failed + 1
        try:
            if why is None:
                if failed:
                    self.day.write(f"heartbeat written again after {failed} failed beat(s)")
            elif count == 1:
                self.day.write(f"heartbeat not written ({why}); still beating")
            if count == PULSE_ALERT_AFTER:
                self.day.alert(f"the heartbeat thread's last {count} beats failed ({why}). "
                               "run_day is still running, but the watchdog may report its "
                               "heartbeat stale", error=why)
        except Exception:  # noqa: BLE001 - logging never ends the heartbeat thread
            pass
        return count

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=5)


def _the_day(day: Day, limits: Any, now: datetime, today: date, budget: DailyBudget) -> int:
    day.beat("started", within_s=START_WITHIN_S)
    try:
        hours = session_hours(today)
    except CalendarError as exc:
        day.alert(f"calendar: {exc}")
        return _end(day, today, "calendar does not cover today")
    if hours is None:
        day.write(f"no session today ({closed_reason(today)})")
        return _end(day, today, f"no session ({closed_reason(today)})")
    try:
        held = held_from_earlier_days(day, now)
    except JournalError as exc:  # #296: held like any other, through _end (its summary).
        # The dashboard, not _held_unwatched's flatten --now: that reads this journal too.
        unwatched = (" run_day will not watch or flatten any position today. MANUAL ACTION "
                     "NEEDED: check the Alpaca paper dashboard" if day.reconciler is not None
                     else "")
        why = str(exc).rstrip(".")
        day.alert(f"journal unreadable at the start of day: {why}. No decisions today (fail "
                  f"closed).{unwatched}")
        _end(day, today, "held: the journal cannot be read at the start of day")
        return HELD
    if held:
        block_held(day, held)
        day.alert("an order from an earlier day may still hold a position: no decisions "
                  "today until Ivan checks it (nothing is closed automatically)", orders=held)
        _end(day, today, "held: position from an earlier day")
        return HELD
    if day.reconciler is not None:  # not held: check the broker, then watch (#209, #155)
        checked = broker_start_check(day, today)
        if checked is None:
            _held_unwatched(day)
            _end(day, today, "held: the start-of-day broker check failed")
            return HELD
        found, todays, mixed = checked
        if found:
            day.alert("at the broker, not from an order sent today: " + "; ".join(found)
                      + ". No decisions today until Ivan checks it (nothing is closed "
                      "automatically)")
            _held_unwatched(day, todays, mixed)
            _end(day, today, "held: the broker holds something from an earlier day")
            return HELD
        day.reconcile_thread = _Reconcile(day)
        day.reconcile_thread.start()
    entry_start, entry_end, _flat = day_times(today, limits)
    at = lambda t: datetime.combine(today, t, tzinfo=NY)  # noqa: E731
    scan_at, end_at = at(day.config.scan_time), at(entry_end)
    if day.clock() < scan_at:
        day.wait_until(scan_at, "waiting for the scan")
    if day.clock() < end_at:
        day.beat("scan", within_s=scan_within_s(day))
        scan_universe(day, limits)  # #131: at scan_time, trades and quotes fresh
        check_calendar(day, limits)  # #230: at scan_time, even with no candidate
    cycle = at(entry_start)
    step = timedelta(minutes=day.config.cycle_minutes)
    while cycle < end_at:
        if day.clock() < cycle:
            day.wait_until(cycle, "waiting for the next cycle")
        if day.clock() >= end_at:
            break
        stop = _stop_reason(budget) or api_stop(day)
        if stop:
            return _end(day, today, stop)
        if not entries_allowed(day):  # STOP or trading_enabled false: no tokens spent
            day.beat("entries stopped", within_s=PROGRESS_MARGIN_S)
            while cycle <= day.clock():
                cycle += step
            continue
        day.beat("cycle scan", within_s=scan_within_s(day))
        picked = [c["symbol"] for c in scan_universe(day, limits)["candidates"]
                  if c["symbol"] not in day.skipped
                  and not budget.decided(c["symbol"])][:day.config.candidates_per_cycle]
        if day.calendar_clear is not True:  # #230: a failed morning read is tried again
            check_calendar(day, limits)     # (capped); a saved reply that clears stays clear
        for sym in picked:
            if day.clock() >= end_at:
                break
            if day.reconciler is not None:  # a pass before each decision, then its health
                reconcile_pass(day)
                why = reconcile_problem(day)
                if why is not None:
                    day.alert(f"no new decision: {why}")
                    break  # the next cycle tries again; the thread keeps watching
            if not entries_allowed(day):
                break
            stop = _stop_reason(budget) or api_stop(day) or decide_one(day, sym, limits)
            if stop:
                return _end(day, today, stop)
        while cycle <= day.clock():  # the next cycle after a long decision
            cycle += step
    return _end(day, today, "entry window closed")


def entries_stopped(day: Day) -> str | None:
    """Why no new decision may start now (#298 PR 2), or None. The STOP file
    (config/STOP), or a fresh read of the limits that says trading_enabled is not true or
    cannot be read. risk_check refuses those orders anyway (the kill switch); this saves
    the tokens a decision would spend to reach that refusal."""
    if stop_file_set():
        return "the STOP file (config/STOP) is set"
    if day.limits_now is None:
        return None
    try:
        now = day.limits_now()
    except Exception:  # noqa: BLE001 - load_checked_limits raises ValueError; fail closed
        return "the limits config cannot be read"
    if getattr(now, "trading_enabled", None) is not True:
        return "trading_enabled is not true in config/limits.json"
    return None


def entries_allowed(day: Day) -> bool:
    """entries_stopped, with one alert when entries stop and one line (and a normal
    notification) when they resume, never one per check."""
    why = entries_stopped(day)
    if why != day.entries_off:
        if why is not None:
            day.alert(f"new entries are stopped: {why}. No new decision until it is cleared; "
                      "the reconciler keeps watching and flattens at the flat-by")
        else:
            day.write("new entries are allowed again: decisions resume")
            day.notifier.post(Message("run_day: entries resume", "New entries are allowed "
                                      "again: run_day's decisions resume.", DEFAULT,
                                      ("arrow_forward",)))
        day.entries_off = why
    return why is None


def watch_until_flat(day: Day, today: date) -> None:
    """#248: after the decisions, keep the reconciler running (it flattens at the flat-by,
    #135) until the account is flat or the market closes, keeping its health rule (a pass
    older than STALE_S or a dead thread alerts; run_day then makes the pass itself). Not
    flat CLOSE_WARNING before the close alerts. Flat, or at the close: close_out (the final
    pass records the last closes before run_day_end is written). Never raises."""
    if day.reconcile_thread is None or day.closed_out:
        return
    try:
        hours = session_hours(today)
    except CalendarError:
        hours = None
    close_at = datetime.combine(today, hours[1], tzinfo=NY) if hours else None
    warned = False
    day.beat("watching until flat", within_s=WATCH_WITHIN_S)
    while True:
        try:
            left = still_open(day.reconcile_broker or day.broker)
            if left is not None:
                left += _unsettled_sends(day)
            if left == []:
                day.write("the paper account is flat: no position and no open order")
                break
            now = day.clock()
            if close_at is None or now >= close_at:
                break
            if not warned and now >= close_at - CLOSE_WARNING:
                warned = True
                day.alert("not flat 3 minutes before the close: " + (
                    "; ".join(left) if left is not None else "the broker cannot be read"))
            why = reconcile_problem(day)
            running = day.pass_started_at
            if why is not None and running is not None and (
                    day.clock() - running).total_seconds() <= RECONCILE_STALE_S:
                why = None  # a long pass (a flatten waits for its fills) is not a stale one
            if why is not None:
                day.alert(f"after the entry window: {why}; run_day makes the pass itself")
                reconcile_pass(day)
            day.sleep(max(1.0, min(float(RECONCILE_POLL_S),
                                   (close_at - day.clock()).total_seconds())))
            day.beat(within_s=WATCH_WITHIN_S)
        except Exception as exc:  # noqa: BLE001 - the watch never ends the day early
            day.alert(f"watching until flat: {type(exc).__name__}: {exc}")
            if close_at is None or day.clock() >= close_at:
                break  # never past the close, whatever keeps failing
            day.sleep(float(RECONCILE_POLL_S))
            day.beat(within_s=WATCH_WITHIN_S)
    close_out(day)


def close_out(day: Day) -> None:
    """Stop the reconcile thread, make one last (final) pass, and alert if anything is still
    open at the broker: run_day exits with it (MANUAL ACTION NEEDED). Once."""
    if day.reconcile_thread is None or day.closed_out:
        return
    try:
        day.reconcile_thread.stop()
        reconcile_pass(day, final=True)  # one last pass at the end of the day
        left = still_open(day.reconcile_broker or day.broker)
    except Exception as exc:  # noqa: BLE001 - the exit check is always made
        day.alert(f"the last reconcile pass failed ({type(exc).__name__}): {exc}")
        left = None
    if left:
        day.alert("run_day exits with this still open at the broker: " + "; ".join(left)
                  + ". MANUAL ACTION NEEDED in the Alpaca paper dashboard (tomorrow it is an "
                  "earlier day's position: held, never closed automatically)", open=left)
    elif left is None:
        day.alert("run_day exits and the broker cannot be read: check the Alpaca paper "
                  "dashboard for open positions and orders")
    # only now: an interrupt during the pass leaves it False, so _locked_day's finally tries
    # once more and _stopped can say the last pass may not have completed
    day.closed_out = True


def _end(day: Day, today: date, reason: str) -> int:
    watch_until_flat(day, today)  # #248: with a broker, never before flat or the close
    counts = _counts(day)
    day.note("run_day_end", day=today.isoformat(), reason=reason, **counts)
    day.ended = True
    day.write(f"run_day ends: {reason} {counts}")
    # #207: the day's summary, built from the journal in the notify worker
    day.notifier.job("summary", summary_job(day.journal, today, counts, reason))
    _last_beat(day, "ended")
    return OK


def _counts(day: Day) -> dict[str, Any]:
    """The day's counts for run_day_end (never raises)."""
    if day.budget is None:
        return {}
    try:
        s = day.budget.snapshot()
        return {k: s[k] for k in ("decisions", "tokens_used", "fmp_requests", "av_calls")}
    except Exception as exc:  # noqa: BLE001 - the end entry is always written
        return {"budget": str(exc) if isinstance(exc, CapReached)
                else f"unreadable ({type(exc).__name__})"}


# ------------------------------------------------------------------------------------------
# CLI
# ------------------------------------------------------------------------------------------

def _plan(config: RunDayConfig, now: datetime) -> str:
    c = config.caps
    return (f"run_day dry run ({now.astimezone(NY):%Y-%m-%d %H:%M} ET): scan at "
            f"{config.scan_time:%H:%M}, a cycle every {config.cycle_minutes} min, at most "
            f"{config.candidates_per_cycle} decisions per cycle; caps: {c.max_decisions} "
            f"decisions, {c.max_tokens} tokens, FMP {c.max_fmp_requests}, Alpha Vantage "
            f"{c.max_av_calls}; universe {len(config.universe)} symbols. Nothing was called. "
            "Ivan's scheduler passes --scheduled.")


def main(argv: list[str] | None = None, *, clock: Callable[[], datetime] = wall_clock,
         build: Callable[..., Day] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m pipeline.run_day", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--scheduled", action="store_true",
                   help="make billed calls (only Ivan's scheduler passes it: the Task "
                        "Scheduler task, or ta-run-day.service on his server)")
    p.add_argument("--send", action="store_true",
                   help="send approved orders to the Alpaca PAPER account (refused unless the "
                        "reconciler and the flat-by job declare RUN_DAY_READY)")
    args = p.parse_args(argv)
    try:
        config = load_run_day_config()
    except RunDayConfigError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return REFUSED
    if args.send:
        allowed, why = broker_allowed()
        if not allowed:
            print(f"refused: --send needs the reconciler and the flatten job: {why}",
                  file=sys.stderr)
            return REFUSED
    if not args.scheduled:
        print(_plan(config, clock()))
        return NOT_SCHEDULED
    try:
        day = (build or _build_live)(config, clock=clock, send=args.send)
    except ValueError as exc:  # an invalid limits config (the feed, #271), or any other
        # ValueError while building the day: refused before any billed call
        print(f"refused: {exc}", file=sys.stderr)
        return REFUSED
    return run_day(day)


def _build_live(config: RunDayConfig, *, clock: Callable[[], datetime], send: bool) -> Day:
    """The real day: env keys from .env, the metered client and data, the journal. Only
    reached with --scheduled (Ivan's scheduler)."""
    from pipeline.metering import MeteredClient, metered_live_data
    from pipeline.smoke_common import ROOT, load_dotenv

    if (ROOT / ".env").is_file():
        load_dotenv(ROOT / ".env")  # keys only from the environment / .env, never logged
    today = clock().astimezone(NY).date()
    # #271: the market-data feed from the checked limits (ValueError: main refuses)
    feed = load_checked_limits().market_data_feed
    budget = DailyBudget(config.caps, today, STATE_DIR)
    from agents.llm import make_client
    health = ApiHealth()  # the day's (Day.__post_init__ attaches the urgent alert)
    client = MeteredClient(make_client(max_retries=0), budget, health=health)
    broker = reconcile_broker = None
    if send:  # main refuses --send unless broker_allowed()
        from tools.broker import AlpacaPaperBroker
        broker = AlpacaPaperBroker(load_checked_limits())
        reconcile_broker = AlpacaPaperBroker(load_checked_limits())  # its own client
    # #207: phone notifications from NTFY_TOPIC; a missing or refused topic only turns them
    # off (the line never shows the topic)
    notifier, notify_line = notifier_from_env()
    print(notify_line)
    # ONE budget (S5): the metered client, the metered data and the day's loop share it
    return Day(config=config, data=metered_live_data(budget, feed=feed), clients=client,
               journal=Journal(), clock=clock, sleep=time.sleep, terminal=WatchedTerminal(),
               state_dir=STATE_DIR, broker=broker, budget=budget,
               reconcile_broker=reconcile_broker, notifier=notifier, console=has_console(),
               limits_now=load_checked_limits, api_health=health)


def cli(argv: list[str] | None = None, *, log_dir: Path | None = None) -> int:
    """`python -m pipeline.run_day`: main() with the day's log file (pipeline/runlog.py): the
    console copied to journal/logs, faulthandler, and an unhandled exception logged in full
    and notified before the exit. The log only watches: main() runs exactly as without it."""
    from pipeline import runlog

    args = sys.argv[1:] if argv is None else argv
    session = runlog.start(args, **({"log_dir": log_dir} if log_dir is not None else {}))
    code: object = 1
    try:
        code = main(args)
        return code  # type: ignore[return-value]
    except SystemExit as exc:  # argparse: --help, a bad argument
        code = exc.code
        raise
    except KeyboardInterrupt:  # Ctrl+C or a stop signal before run_day's own handler
        code = "interrupted"
        raise
    except BaseException as exc:
        code = f"1 (unhandled {type(exc).__name__})"
        runlog.crashed(session, exc)
        raise
    finally:
        runlog.stop(session, code)


if __name__ == "__main__":
    install_stop_signal()  # systemctl stop (SIGTERM) takes the Ctrl+C path
    sys.exit(cli())
