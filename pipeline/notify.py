"""Phone notifications for run_day (#207), through ntfy (https://ntfy.sh). Best effort, and
never on the trading path.

    python -m pipeline.notify --test    # send one test message to your ntfy topic

Setup: Ivan installs the ntfy app, subscribes to a long random topic and puts it in .env as
NTFY_TOPIC (docs/run_day_task_scheduler.md, "Phone notifications"). Anyone who knows the
topic can read the messages and post to it, so it is a secret:
  - it is read from the environment (.env) only, and never printed, logged or journaled.
    Errors name an exception type or an HTTP status, never the URL;
  - a topic shorter than MIN_TOPIC_LEN characters, or one using characters other than
    letters, digits, `_` and `-`, is refused.

How notifications stay out of the way of trading:
  - `Notifier.post` puts a message on a bounded queue and returns. It never blocks, never
    raises, and drops the message when the queue is full;
  - one daemon worker thread sends the messages. Each send has a SEND_TIMEOUT_S timeout and
    no retry. A failed send is logged by its exception type and dropped;
  - repeats are dropped: an alert with the same text, digits ignored, is sent at most once
    every DEDUPE_S seconds;
  - the journal reads behind the fill, close and summary messages run in the worker, never in
    a trading thread, and they are lock-free: they never wait on, or hold, the journal's lock;
  - nothing here is consulted by a decision, an approval, the risk check, a send, the
    reconciler or the flat-by. run_day only hands messages to `post` and `job`;
  - at the end of the day run_day waits at most CLOSE_WAIT_S seconds for the queue to drain,
    so the last alert and the summary go out.
No topic, or a refused one, turns notifications off (NullNotifier). It never refuses or stops
the trading day.

Every message passes through scrub() before it is sent. It removes the values of secret
environment variables, URLs, file paths, UUIDs (account and broker order ids), client order
ids, Alpaca account numbers and long digit runs. Money values are shown as the journal and
the tools recorded them. The day's realized P&L total and the drawdown since auto_paper
began (#334) are display-only sums that decide nothing.

The Sender interface is one method, `send(message)`. NtfySender implements it, and another
service (Pushover, say) can implement it later.
"""
from __future__ import annotations

import argparse
import os
import queue
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol

from journal.log import JournalError, unresolved_blocks
from journal.orders import APPROVED, CLOSED, OrderError, OrderState, replay
from pipeline.market import NY
from tools.config import AUTO_PAPER_APPROVAL

TOPIC_ENV = "NTFY_TOPIC"
NTFY_SERVER = "https://ntfy.sh"
MIN_TOPIC_LEN = 20
MAX_TOPIC_LEN = 64  # ntfy's own limit
TOPIC_CHARS = re.compile(r"^[A-Za-z0-9_-]+$")
SEND_TIMEOUT_S = 5.0
QUEUE_MAX = 100
DEDUPE_S = 300.0
CLOSE_WAIT_S = 10.0
MAX_TITLE = 120
MAX_BODY = 1500  # characters
MAX_BODY_BYTES = 3800  # under ntfy's 4096-byte limit (more becomes an attachment)
ROOT = Path(__file__).resolve().parent.parent

URGENT, HIGH, DEFAULT = "urgent", "high", "default"
MANUAL_ACTION = "MANUAL ACTION NEEDED"
# The statuses a Trader BUY ends in (pipeline.order_flow.Outcome, pipeline.decide).
BUY_OUTCOMES = frozenset({"no_order", "declined", "approved_not_sent", "refused_after_approval",
                          "changed_after_approval", "journal_error", "journal_locked"})


class NotifyConfigError(ValueError):
    """The ntfy topic is refused. The message never contains the topic."""


class NotifySendError(RuntimeError):
    """A send failed. The message is an HTTP status or an exception type, never the URL."""


@dataclass(frozen=True)
class Message:
    title: str
    body: str
    priority: str = DEFAULT  # ntfy: urgent, high, default
    tags: tuple[str, ...] = ()


class Sender(Protocol):
    """One notification service. `send` raises NotifySendError (or anything else) on
    failure; the Notifier logs and drops it."""

    def send(self, message: Message) -> None: ...


# ------------------------------------------------------------------------------------------
# ntfy
# ------------------------------------------------------------------------------------------

def check_topic(topic: object) -> str:
    """The topic, stripped, if ntfy may use it; NotifyConfigError otherwise."""
    if not isinstance(topic, str) or not topic.strip():
        raise NotifyConfigError(f"{TOPIC_ENV} is not set")
    topic = topic.strip()
    if len(topic) < MIN_TOPIC_LEN:
        raise NotifyConfigError(f"{TOPIC_ENV} is refused: it is shorter than {MIN_TOPIC_LEN} "
                                "characters (anyone who guesses it can read the messages)")
    if len(topic) > MAX_TOPIC_LEN:
        raise NotifyConfigError(f"{TOPIC_ENV} is refused: it is longer than {MAX_TOPIC_LEN} "
                                "characters (ntfy's limit)")
    if not TOPIC_CHARS.match(topic):
        raise NotifyConfigError(f"{TOPIC_ENV} is refused: use only letters, digits, _ and -")
    return topic


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would send the topic and the message to another URL: refuse it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None  # urllib then raises HTTPError for the 3xx reply


def open_no_redirect(req: urllib.request.Request, timeout: float) -> Any:
    """Open `req` with a timeout and no redirect (a 3xx raises HTTPError). Also used by the
    watchdog's healthchecks.io ping (pipeline/watchdog.py)."""
    return urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout)


_default_open = open_no_redirect


def _header(text: str) -> str:
    """A header value: one line of ASCII (HTTP headers are Latin-1)."""
    one_line = " ".join(text.split())
    return one_line.encode("ascii", "replace").decode("ascii")[:MAX_TITLE]


class NtfySender:
    """POSTs a message to NTFY_SERVER/<topic>: one request, SEND_TIMEOUT_S timeout, no
    redirect, no retry. `opener(request, timeout)` is injectable for tests."""

    def __init__(self, topic: str, *, timeout_s: float = SEND_TIMEOUT_S,
                 opener: Callable[[urllib.request.Request, float], Any] | None = None) -> None:
        self._url = f"{NTFY_SERVER}/{check_topic(topic)}"
        self._timeout = timeout_s
        self._open = opener or _default_open

    def __repr__(self) -> str:
        return "NtfySender(topic=<hidden>)"

    def send(self, message: Message) -> None:
        headers = {"Title": _header(message.title), "Priority": message.priority,
                   "Content-Type": "text/plain; charset=utf-8"}
        if message.tags:
            headers["Tags"] = _header(",".join(message.tags))
        req = urllib.request.Request(self._url, data=message.body.encode("utf-8"),
                                     headers=headers, method="POST")
        try:
            with self._open(req, self._timeout) as reply:
                status = getattr(reply, "status", None)
        except urllib.error.HTTPError as exc:
            raise NotifySendError(f"HTTP {exc.code}") from None
        except Exception as exc:  # noqa: BLE001 - its text may hold the URL: type only
            raise NotifySendError(type(exc).__name__) from None
        if not isinstance(status, int) or not 200 <= status < 300:
            raise NotifySendError(f"HTTP {status}")


def make_sender(env: Mapping[str, str] | None = None) -> NtfySender | None:
    """An NtfySender from NTFY_TOPIC, None when it is not set. NotifyConfigError when the
    topic is refused."""
    env = os.environ if env is None else env
    topic = env.get(TOPIC_ENV, "")
    if not topic.strip():
        return None
    return NtfySender(topic)


# ------------------------------------------------------------------------------------------
# Scrubbing: no keys, account numbers or file paths in a message
# ------------------------------------------------------------------------------------------

# SEC_USER_AGENT holds a name and an email address
_SECRET_NAME = re.compile(r"(KEY|SECRET|TOKEN|PASSWORD|TOPIC|AGENT)$")
_NOT_IN_PATH = r"[^\s'\"]*"
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"https?://[^\s'\"]+"), "[url]"),
    (re.compile(r"(?<![\w])[A-Za-z]:[\\/]" + _NOT_IN_PATH), "[path]"),  # C:\... or C:/...
    (re.compile(r"\\\\[^\s'\"]+"), "[path]"),  # \\server\share
    (re.compile(r"(?<![\w.:])~?/(?:[\w.-]+/)+[\w.-]*"), "[path]"),  # /home/x/...
    (re.compile(r"\b[\w.-]+(?:[\\/][\w.-]+)+\.[A-Za-z]\w*\b"), "[path]"),  # journal/x.json
    # an address ends in a letter domain: "AAPL@187.50" is not one
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b"), "[email]"),
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                r"[0-9a-fA-F]{12}\b"), "[id]"),  # Alpaca account and order ids
    (re.compile(r"\bta-[0-9a-f]{32}\b"), "[order]"),  # journal.orders.client_order_id
    (re.compile(r"\b[0-9a-f]{32}\b"), "[id]"),
    (re.compile(r"\bPA(?=[0-9A-Z]*\d)[0-9A-Z]{6,}\b"), "[account]"),  # Alpaca account number
    # a long digit run that is not part of a decimal number (a price or P&L stays as recorded)
    (re.compile(r"(?<![\d.])\d{8,}(?![\d.]*\.\d|\d)"), "[number]"),
)


def _secret_values(env: Mapping[str, str]) -> list[str]:
    values = {v.strip() for k, v in env.items()
              if _SECRET_NAME.search(k.upper()) and isinstance(v, str) and len(v.strip()) >= 8}
    return sorted(values, key=len, reverse=True)


def _local_dirs(env: Mapping[str, str]) -> list[str]:
    """This machine's home, repo and temp folders: a path under one is removed whole, even
    with a space in it (C:\\Users\\jane doe\\...)."""
    found = {str(ROOT), env.get("USERPROFILE", ""), env.get("HOME", "")}
    for where in (Path.home, tempfile.gettempdir):
        try:  # Path.home() raises when no home folder can be found: skip it
            found.add(str(where()))
        except Exception:  # noqa: BLE001
            pass
    out = set()
    for d in found:
        d = d.strip().rstrip("\\/")
        if len(d) >= 4 and ("\\" in d or "/" in d):
            out |= {d, d.replace("\\", "/")}
    return sorted(out, key=len, reverse=True)


def _cut(text: str, limit: int) -> str:
    """At most `limit` characters, cut at the last whitespace so no partial token survives
    (some patterns below are quadratic on long input)."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    at = max(head.rfind(c) for c in " \n\t")
    return (head[:at] if at >= 0 else "") + " ..."


def scrub(text: object, env: Mapping[str, str] | None = None, *,
          limit: int | None = None) -> str:
    """`text` without secret environment values, local folders and paths, URLs, email
    addresses, account or order ids and long digit runs. Prices and P&L stay as recorded.
    With `limit`, the text is cut to about that many characters after the (linear) secret
    and folder passes and before the patterns."""
    env = os.environ if env is None else env
    out = str(text)
    for secret in _secret_values(env):
        out = out.replace(secret, "[redacted]")
    for folder in _local_dirs(env):  # a whole folder name: /app never matches in "apple"
        out = re.sub(r"(?<![\w.])" + re.escape(folder) + r"(?![\w.-])" + _NOT_IN_PATH,
                     "[path]", out, flags=re.IGNORECASE)
    if limit is not None:
        out = _cut(out, limit)
    for pattern, replacement in _PATTERNS:
        out = pattern.sub(replacement, out)
    return out


# ------------------------------------------------------------------------------------------
# The queue and its worker
# ------------------------------------------------------------------------------------------

def _fit(body: str) -> str:
    """At most MAX_BODY characters and MAX_BODY_BYTES bytes of UTF-8."""
    body = body[:MAX_BODY]
    while len(body.encode("utf-8")) > MAX_BODY_BYTES:
        body = body[:-50]
    return body


def _stderr(line: str) -> None:
    try:
        print(line, file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001 - logging a notification problem never raises
        pass


_STOP = object()


class Notifier:
    """Sends messages from one daemon worker thread. `post` and `job` never block and never
    raise; see the module docstring."""

    enabled = True

    def __init__(self, sender: Sender, *, log: Callable[[str], None] = _stderr,
                 monotonic: Callable[[], float] = time.monotonic, dedupe_s: float = DEDUPE_S,
                 queue_max: int = QUEUE_MAX, close_wait_s: float = CLOSE_WAIT_S,
                 env: Mapping[str, str] | None = None) -> None:
        self._sender = sender
        self._log = log
        self._monotonic = monotonic
        self._dedupe_s = dedupe_s
        self._close_wait_s = close_wait_s
        self._env = env
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=queue_max)
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}
        self._pending: set[str] = set()
        self._dropping = False
        self._closed = False
        self._worker = threading.Thread(target=self._run, daemon=True, name="notify")
        self._worker.start()

    # ---- the callers' side: never blocks, never raises ---------------------------------
    def post(self, message: Message, *, key: str | None = None) -> bool:
        """Queue `message`. False when it is dropped: a repeat of `key` within DEDUPE_S, a
        full queue, or a closed notifier."""
        try:
            if key is not None and not self._fresh(key):
                return False
            if self._put(message):
                return True
            if key is not None:  # never queued: a later repeat may still be sent. (A
                # repeat posted between _fresh and here is dropped too; the queue was full.)
                with self._lock:
                    self._last.pop(key, None)
            return False
        except Exception:  # noqa: BLE001 - never into the trading path
            return False

    def job(self, name: str, fn: Callable[[], Iterable[Message]]) -> bool:
        """Run `fn` in the worker and send the messages it returns. At most one job per
        `name` waits in the queue: a second one while the first waits is dropped."""
        try:
            with self._lock:
                if name in self._pending:
                    return False
                self._pending.add(name)
            if self._put((name, fn)):
                return True
            with self._lock:
                self._pending.discard(name)
            return False
        except Exception:  # noqa: BLE001 - never into the trading path
            return False

    def close(self, wait_s: float | None = None) -> None:
        """Stop taking messages and wait at most `wait_s` (CLOSE_WAIT_S) seconds for the
        queued ones to go out. Never raises."""
        try:
            self._closed = True
            try:
                self._queue.put_nowait(_STOP)
            except queue.Full:
                pass  # the worker is stuck or slow: wait the time allowed, then leave it
            self._worker.join(self._close_wait_s if wait_s is None else max(wait_s, 0.0))
        except Exception:  # noqa: BLE001
            pass

    def _fresh(self, key: str) -> bool:
        with self._lock:
            now = self._monotonic()
            last = self._last.get(key)
            if last is not None and now - last < self._dedupe_s:
                return False
            if len(self._last) > 1000:  # forget keys past their window
                self._last = {k: t for k, t in self._last.items()
                              if now - t < self._dedupe_s}
            self._last[key] = now
            return True

    def _put(self, item: Any) -> bool:
        if self._closed:
            return False
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            # _dropping is read and set without the lock: a race only costs one extra or
            # one missing log line
            if not self._dropping:  # one line when dropping starts, not one per message
                self._dropping = True
                self._log("notifications are being dropped: the queue is full "
                          "(the notification service is slow or unreachable)")
            return False
        self._dropping = False
        return True

    # ---- the worker ---------------------------------------------------------------------
    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is _STOP:
                return
            if isinstance(item, tuple):
                name, fn = item
                with self._lock:
                    self._pending.discard(name)
                try:
                    messages = list(fn() or ())
                except Exception as exc:  # noqa: BLE001 - a failed job sends nothing
                    self._log(f"notification job {name} failed ({type(exc).__name__})")
                    messages = []
            else:
                messages = [item]
            for message in messages:
                self._send(message)

    def _send(self, message: Message) -> None:
        try:
            clean = Message(scrub(message.title, self._env, limit=2 * MAX_TITLE)[:MAX_TITLE],
                            _fit(scrub(message.body, self._env, limit=2 * MAX_BODY)),
                            message.priority, message.tags)
            self._sender.send(clean)
        except NotifySendError as exc:
            self._log(f"notification not sent ({exc}); dropped")
        except Exception as exc:  # noqa: BLE001 - logged by type only, then dropped
            self._log(f"notification not sent ({type(exc).__name__}); dropped")


class NullNotifier:
    """Notifications off: every call does nothing."""

    enabled = False

    def post(self, message: Message, *, key: str | None = None) -> bool:
        return False

    def job(self, name: str, fn: Callable[[], Iterable[Message]]) -> bool:
        return False

    def close(self, wait_s: float | None = None) -> None:
        return None


NULL_NOTIFIER = NullNotifier()


def notifier_from_env(env: Mapping[str, str] | None = None, *,
                      log: Callable[[str], None] = _stderr
                      ) -> tuple[Notifier | NullNotifier, str]:
    """The day's notifier and one line saying whether notifications are on. A missing or
    refused topic turns them off; it never stops the day. The line never shows the topic."""
    try:
        sender = make_sender(env)
    except NotifyConfigError as exc:
        return NULL_NOTIFIER, f"phone notifications OFF: {exc}"
    if sender is None:
        return NULL_NOTIFIER, f"phone notifications off ({TOPIC_ENV} is not set)"
    return Notifier(sender, log=log, env=env), "phone notifications on (ntfy)"


# ------------------------------------------------------------------------------------------
# Messages: fixed templates over recorded values
# ------------------------------------------------------------------------------------------

def alert_key(text: str) -> str:
    """Alerts that differ only in a clock time or an age in seconds are one repeat. Every
    other number (a block id, a share count) keeps two alerts apart."""
    folded = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", "#:#", text)
    return "alert:" + re.sub(r"\b\d+(?:\.\d+)? ?s\b", "# s", folded)


def alert_message(text: str) -> Message:
    if MANUAL_ACTION in text:
        return Message(f"run_day: {MANUAL_ACTION}", text, URGENT, ("rotating_light",))
    return Message("run_day ALERT", text, HIGH, ("warning",))


def journal_error_message(what: str, error: object) -> Message:
    return Message("run_day: journal error", f"{what}: {error}", HIGH, ("warning",))


def refused_message(why: str) -> Message:
    return Message("run_day refused to start", f"run_day did not start: {why}. No decisions "
                   "today until it is fixed and run again.", HIGH, ("warning",))


def ticket_message(symbol: str, deadline_label: str) -> Message:
    return Message(f"run_day: BUY ticket {symbol}",
                   f"BUY ticket for {symbol}: read it and answer in the run_day console by "
                   f"{deadline_label}. No answer by then = declined.", DEFAULT, ("bell",))


def _order_line(order: Mapping[str, Any] | None, limit: object) -> str:
    if not isinstance(order, Mapping):
        return ""
    return (f" {order.get('qty')} shares, limit {limit if limit is not None else 'n/a'}, "
            f"stop {order.get('stop_loss')}, target {order.get('take_profit')}.")


def answer_message(symbol: str, status: str, reason: str | None, *, approved_by: str,
                   order: Mapping[str, Any] | None, limit: object,
                   sent: str | None) -> Message:
    """A ticket's answer: its outcome status, who answered, and the order as the tools
    built it (the re-checked order when there is one)."""
    why = f" ({reason})" if reason else ""
    if status == "approved_not_sent":
        sent_line = f" Send result: {sent}." if sent else ""
        return Message(f"run_day: BUY {symbol} approved",
                       f"{symbol}: approved by {approved_by}." + _order_line(order, limit)
                       + sent_line, DEFAULT, ("white_check_mark",))
    if status in ("journal_error", "journal_locked"):
        return journal_error_message(f"{symbol}: the approval could not be recorded",
                                     f"{status}{why}")
    if status == "declined":
        return Message(f"run_day: BUY {symbol} declined", f"{symbol}: declined{why}.",
                       DEFAULT, ("x",))
    if status in ("refused_after_approval", "changed_after_approval"):
        return Message(f"run_day: BUY {symbol} not placed",
                       f"{symbol}: {approved_by} said yes, but there is no order: "
                       f"{status}{why}.", DEFAULT, ("x",))
    return Message(f"run_day: BUY {symbol}, no order", f"{symbol}: {status}{why}.",
                   DEFAULT, ("x",))


def fill_message(o: OrderState) -> Message:
    what = "filled" if o.filled_qty >= o.qty else "partly filled"
    return Message(f"run_day: {o.symbol} {what}",
                   f"{o.symbol}: entry {what}, {o.filled_qty} of {o.qty} shares at an average "
                   f"{o.avg_price if o.avg_price is not None else 'n/a'}.", DEFAULT,
                   ("chart_with_upwards_trend",))


def close_message(o: OrderState) -> Message:
    return Message(f"run_day: {o.symbol} closed",
                   f"{o.symbol}: closed by {o.closed_by or 'n/a'}, {o.filled_qty} shares; "
                   f"realized P&L {o.realized_pnl if o.realized_pnl is not None else 'n/a'}.",
                   DEFAULT, ("moneybag",))


def _read_orders(journal: Any) -> tuple[list[dict], dict[str, OrderState]]:
    """The journal's entries and order states, read WITHOUT its lock (like the reconciler's
    _block_open), so a notification never waits on, or holds up, a trading write. A read
    that meets a half-written last line raises JournalError; the caller skips it."""
    entries = journal._read_entries()  # noqa: SLF001 - read only, lock-free
    try:
        return entries, replay(entries)
    except OrderError as exc:
        raise JournalError(f"journal order history is invalid: {exc}") from None


class TradeWatch:
    """A worker job: the fills and closes recorded since the last check. run_day takes the
    baseline at start-up (one lock-free read, before any decision or reconcile pass), so a
    restart does not announce the day's earlier fills again; without a baseline the first
    check only takes one. A journal that cannot be read now is read again at the next
    check."""

    def __init__(self, journal: Any) -> None:
        self._journal = journal
        self._seen: dict[str, tuple[int, str]] | None = None

    def baseline(self) -> None:
        """What is already filled and closed: never announced. Never raises."""
        try:
            _, orders = _read_orders(self._journal)
            self._seen = {cid: (o.filled_qty, o.status) for cid, o in orders.items()}
        except Exception:  # noqa: BLE001 - the first check takes the baseline instead
            self._seen = None

    def __call__(self) -> list[Message]:
        try:
            _, orders = _read_orders(self._journal)
        except JournalError:
            return []
        now = {cid: (o.filled_qty, o.status) for cid, o in orders.items()}
        out: list[Message] = []
        if self._seen is not None:
            for cid, o in orders.items():
                filled, status = self._seen.get(cid, (0, ""))
                if o.filled_qty > filled:
                    out.append(fill_message(o))
                if o.status == CLOSED and status != CLOSED:
                    out.append(close_message(o))
        self._seen = now
        return out


def _ny_date(text: object) -> date | None:
    if not isinstance(text, str):
        return None
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.astimezone(NY).date() if when.tzinfo is not None else None


def _signed(value: Decimal) -> str:
    return f"+{value}" if value > 0 else str(value)


# ------------------------------------------------------------------------------------------
# The account's drawdown since auto_paper began (#334, decision 3): display only
# ------------------------------------------------------------------------------------------

# #334 decision 3: a $500 peak-to-trough drawdown pauses auto_paper for review. The automatic
# pause is a later risk-sensitive PR; until then the pause is manual (ta-stop). Shown here only.
DRAWDOWN_LIMIT = Decimal("500")
# #334 (decision 3's timing): a high-priority alert in every daily summary while the drawdown
# is at or above this. Display only: it is not a limit, and nothing reads it back.
DRAWDOWN_ALERT = Decimal("300")


@dataclass(frozen=True)
class Drawdown:
    """The running drawdown of closed-trade realized P&L since the first auto_paper approval.

    `since` is that approval's time (None: auto_paper has not approved an order yet). `peak`
    is the highest cumulative P&L so far, starting at 0; `now` the cumulative P&L now;
    `amount` = peak - now. `unknown` names a closed trade whose realized P&L cannot be read:
    then `peak`, `now` and `amount` are None, never 0."""

    since: datetime | None
    trades: int = 0
    peak: Decimal | None = None
    now: Decimal | None = None
    amount: Decimal | None = None
    unknown: str | None = None


def _aware_time(text: object) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    return when if when.tzinfo is not None and when.utcoffset() is not None else None


def drawdown(entries: list[dict], orders: Mapping[str, OrderState]) -> Drawdown:
    """The account's running drawdown since auto_paper began (#334). In Decimal, for display.

    Start: the earliest approved entry with approved_by "auto_paper". Trades: every order
    CLOSED at or after the start, by either approver (the $500 is an account limit), in the
    order they closed. A trade closed before the start is not counted."""
    starts = [t for e in entries
              if e.get("status") == APPROVED
              and e.get("approved_by") == AUTO_PAPER_APPROVAL
              and (t := _aware_time(e.get("approved_at"))) is not None]
    if not starts:
        return Drawdown(since=None)
    since = min(starts)
    closed = [(n, o) for n, o in enumerate(orders.values())
              if o.status == CLOSED and (o.last_at is None or o.last_at >= since)]
    closed.sort(key=lambda item: (item[1].last_at or since, item[0]))
    cumulative = peak = Decimal(0)
    for _, o in closed:
        pnl = o.realized_pnl
        if o.last_at is None or not isinstance(pnl, Decimal) or not pnl.is_finite():
            when = o.last_at.astimezone(NY).date().isoformat() if o.last_at else "an unknown day"
            return Drawdown(since=since, trades=len(closed),
                            unknown=f"{o.symbol} closed {when}")
        cumulative += pnl
        peak = max(peak, cumulative)
    return Drawdown(since=since, trades=len(closed), peak=peak, now=cumulative,
                    amount=peak - cumulative)


def _cents(value: Decimal) -> Decimal:
    """A zero shows as 0.00, like the recorded amounts (a sum from the $0 start is 0)."""
    return value if value != 0 else Decimal("0.00")


def drawdown_line(d: Drawdown) -> str:
    """The summary's drawdown line: a fixed template over the recorded P&L."""
    if d.since is None:
        return "Drawdown since auto_paper began: auto_paper has not approved an order yet."
    start = d.since.astimezone(NY).date().isoformat()
    if d.amount is None:
        return (f"Drawdown since auto_paper began ({start}): UNKNOWN, the realized P&L of "
                f"{d.unknown} cannot be read. Not counted as 0.")
    return (f"Drawdown since auto_paper began ({start}): {_cents(d.amount)} of the "
            f"{DRAWDOWN_LIMIT} limit (peak {_signed(_cents(d.peak))}, "  # type: ignore[arg-type]
            f"now {_signed(_cents(d.now))}, {d.trades} closed trades).")  # type: ignore[arg-type]


def drawdown_alert(d: Drawdown, today: date) -> Message | None:
    """A high-priority alert while the drawdown is at or above DRAWDOWN_ALERT; None below
    it, or when it is unknown (the summary itself is then high priority)."""
    if d.amount is None or d.amount < DRAWDOWN_ALERT:
        return None
    at_limit = d.amount >= DRAWDOWN_LIMIT
    what = (f"It has reached the {DRAWDOWN_LIMIT} limit, which pauses auto_paper for review: "
            "the pause is manual for now." if at_limit else
            f"The limit is {DRAWDOWN_LIMIT}, which pauses auto_paper for review.")
    return Message(f"run_day: drawdown {d.amount} ({today.isoformat()})",
                   f"The account's drawdown since auto_paper began is {d.amount}, at or above "
                   f"the {DRAWDOWN_ALERT} alert level. {what} Consider ta-stop.",
                   HIGH, ("chart_with_downwards_trend",))


def _safe_drawdown(entries: list[dict], orders: Mapping[str, OrderState]) -> Drawdown | str:
    """The drawdown, or (it raised) a short reason. A failure costs only the line."""
    try:
        return drawdown(entries, orders)
    except Exception as exc:  # noqa: BLE001 - display only: never stops the summary
        return f"could not be computed ({type(exc).__name__})"


def summary_message(entries: list[dict], orders: Mapping[str, OrderState], today: date,
                    counts: Mapping[str, Any], reason: str,
                    dd: Drawdown | str | None = None) -> Message:
    """The day's summary: decisions and tokens (the budget's counts), BUY / PASS / skip
    counts (today's journal entries; the event gate's skips, #230, on their own too), the
    decisions that failed on the Claude API with their
    failure class (run_day_api_failure entries: not counted as PASSes), trades, realized P&L
    (each closed trade's as recorded, and their display-only total), open blocks and the
    account's drawdown since auto_paper began (#334: display only; unknown is high
    priority). `dd` is the drawdown already computed (_safe_drawdown), or None to compute it."""
    def on_day(e: dict) -> bool:
        return _ny_date(e.get("checked_at")) == today

    failed = [e for e in entries if e.get("status") == "run_day_api_failure"
              and _ny_date(e.get("at")) == today]
    failed_runs = {e.get("run_id") for e in failed if e.get("run_id")}
    buys = {e.get("run_id") for e in entries
            if e.get("status") in BUY_OUTCOMES and e.get("run_id") and on_day(e)}
    passes = sum(1 for e in entries if e.get("status") == "pass" and on_day(e)
                 and e.get("run_id") not in failed_runs and e.get("pre_ai") is not True)
    # #297: PASSes the plan gate settled before any model call; not decisions
    pre_ai = sum(1 for e in entries if e.get("status") == "pass" and on_day(e)
                 and e.get("pre_ai") is True)
    skips = sum(1 for e in entries if e.get("status") == "skipped" and on_day(e))
    # #230: of those, the event gate's (and how many because the calendar held every symbol)
    gated = [e for e in entries if e.get("status") == "skipped" and on_day(e)
             and e.get("skip") == "event_gate"]
    held = sum(1 for e in gated if e.get("gate_scope") == "calendar")
    sent = [o for o in orders.values() if o.sent and o.approved_at.astimezone(NY).date() == today]
    closed = [o for o in orders.values() if o.status == CLOSED and o.last_at is not None
              and o.last_at.astimezone(NY).date() == today]
    open_ = [o for o in sent if o.status != CLOSED and not o.released]
    pnl_parts, total, known = [], Decimal(0), True
    for o in closed:
        pnl_parts.append(f"{o.symbol} {o.realized_pnl if o.realized_pnl is not None else 'n/a'}")
        try:
            total += Decimal(str(o.realized_pnl))
        except (InvalidOperation, ValueError, TypeError):
            known = False
    blocks = unresolved_blocks(entries)
    if dd is None:
        dd = _safe_drawdown(entries, orders)
    dd_unknown = isinstance(dd, str) or dd.unknown is not None
    lines = [
        f"Day {today.isoformat()} ended: {reason}.",
        f"Decisions {counts.get('decisions', 'n/a')}: BUY {len(buys)}, PASS {passes}, "
        f"failed {len(failed)}, skipped {skips}."
        + (f" No plan before the AI (not decisions) {pre_ai}." if pre_ai else "")
        + (f" Skipped by the event gate {len(gated)}"
           + (f" ({held} because the earnings calendar could not prove any symbol clear)"
              if held else "") + "." if gated else ""),
        *([f"Failed on the Claude API (not a PASS) {len(failed)}: " + "; ".join(
            f"{e.get('symbol') or '?'} {e.get('failure_class') or '?'}" for e in failed[:10])
           + ("; ..." if len(failed) > 10 else "") + "."] if failed else []),
        f"Trades sent {len(sent)}, closed today {len(closed)}, still open {len(open_)}.",
        ("Realized P&L " + (_signed(total) if known else "n/a") + " ("
         + "; ".join(pnl_parts) + ")") if closed else "Realized P&L: no trade closed today.",
        # before the variable-length lines, so _fit's cut never takes it
        (f"Drawdown since auto_paper began: {dd}." if isinstance(dd, str)
         else drawdown_line(dd)),
        f"Tokens used {counts.get('tokens_used', 'n/a')}.",
        (f"Open blocks {len(blocks)}: " + "; ".join(
            f"{b.get('block_id')} {b.get('kind')} {b.get('symbol') or ''}".strip()
            for b in blocks[:10])) if blocks else "Open blocks: none.",
    ]
    if "budget" in counts:
        lines.append(f"Budget: {counts['budget']}.")
    priority = HIGH if blocks or open_ or failed or dd_unknown else DEFAULT
    return Message(f"run_day summary {today.isoformat()}", "\n".join(lines), priority,
                   ("bar_chart",))


def summary_job(journal: Any, today: date, counts: Mapping[str, Any],
                reason: str) -> Callable[[], list[Message]]:
    """A worker job that reads the journal and builds the day's summary, followed by the
    drawdown alert while the drawdown is at or above DRAWDOWN_ALERT (#334)."""
    counts = dict(counts)

    def build() -> list[Message]:
        try:
            entries, orders = _read_orders(journal)
        except JournalError as exc:
            return [Message(f"run_day summary {today.isoformat()}",
                            f"Day {today.isoformat()} ended: {reason}. The journal could not "
                            f"be read for the summary ({exc}). Decisions "
                            f"{counts.get('decisions', 'n/a')}, tokens used "
                            f"{counts.get('tokens_used', 'n/a')}.", HIGH, ("bar_chart",))]
        dd = _safe_drawdown(entries, orders)
        messages = [summary_message(entries, orders, today, counts, reason, dd)]
        alert = drawdown_alert(dd, today) if isinstance(dd, Drawdown) else None
        return messages + ([alert] if alert is not None else [])
    return build


# ------------------------------------------------------------------------------------------
# CLI: the self-test
# ------------------------------------------------------------------------------------------

TEST_MESSAGE = Message("trading-agents: test notification",
                       "Test from python -m pipeline.notify --test. If this reached your "
                       "phone, run_day's notifications will too.", DEFAULT, ("test_tube",))


def main(argv: list[str] | None = None, *, env: Mapping[str, str] | None = None,
         sender: Sender | None = None) -> int:
    """Exit codes: 0 sent, 1 the send failed, 2 not configured, refused or no --test."""
    p = argparse.ArgumentParser(prog="python -m pipeline.notify",
                                description="Phone notifications for run_day (ntfy).")
    p.add_argument("--test", action="store_true",
                   help=f"send one test message to the ntfy topic in {TOPIC_ENV}")
    args = p.parse_args(argv)
    if not args.test:
        p.print_help()
        return 2
    if sender is None:
        if env is None:
            from pipeline.smoke_common import load_dotenv
            try:
                load_dotenv(ROOT / ".env")  # values never printed
            except ValueError as exc:
                print(f"not sent: {exc}", file=sys.stderr)
                return 2
        try:
            sender = make_sender(env)
        except NotifyConfigError as exc:
            print(f"not sent: {exc}", file=sys.stderr)
            return 2
        if sender is None:
            print(f"not sent: {TOPIC_ENV} is not set (see .env.example)", file=sys.stderr)
            return 2
    try:
        sender.send(TEST_MESSAGE)
    except NotifySendError as exc:
        print(f"not sent: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - type only: its text may hold the URL
        print(f"not sent: {type(exc).__name__}", file=sys.stderr)
        return 1
    print("sent: one test message to your ntfy topic. Check the phone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
