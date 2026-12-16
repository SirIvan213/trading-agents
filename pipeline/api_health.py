"""Claude API health for run_day: which kind of failure a billed Claude call ended in,
and what run_day does about it. Off the order path: nothing here sizes, checks, approves,
sends, reconciles or flattens anything; it only tells run_day to start no new decision.

On 2026-12-14 and 12-15 every decision on the server failed because the Anthropic key was
invalid (HTTP 401): the analysts ended in api_error, the Trader was a forced PASS, no token was
billed, and nothing told Ivan. So:

  - every Claude call run_day makes goes through pipeline.metering.MeteredClient, which reports
    the call's final failure (after its one retry) to the day's ApiHealth;
  - `failure_class` names the failure from the HTTP status, the API's error type and its
    error code, never from the message text, and never from anything holding the key;
  - an ACCOUNT failure (the key refused, no permission, out of credit, over the spend limit)
    fails every later call too. The first one calls ApiHealth's listener at once (run_day posts
    an urgent phone alert from it), and run_day starts no new decision for the rest of the day;
  - any other API failure (a timeout, a lost connection, 5xx, overloaded, a rate limit, a
    rejected request) counts toward ApiStreak: WARN_AFTER decisions in a row that failed that
    way alert (high, at most every REPEAT_S), STOP_AFTER in a row stop new decisions for the
    day. One decision without such a failure resets the count.
The reconciler and the flat-by never read any of this: they keep running either way.
"""
from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

# Account classes: every later call fails the same way until Ivan fixes the key or the account.
AUTH, PERMISSION, BILLING, SPEND_LIMIT = "auth", "permission", "billing", "spend_limit"
ACCOUNT_CLASSES = (AUTH, PERMISSION, BILLING, SPEND_LIMIT)
# Other API failures: they may pass on their own.
TIMEOUT, CONNECTION, OVERLOADED, SERVER_ERROR = "timeout", "connection", "overloaded", "server"
RATE_LIMITED, REQUEST_ERROR, OTHER = "rate_limited", "request", "other"

MEANINGS: dict[str, str] = {
    AUTH: "the API key was refused (HTTP 401, authentication_error: invalid, revoked or "
          "missing)",
    PERMISSION: "the API key is not allowed to make this request (HTTP 403, permission_error)",
    BILLING: "the account is out of credit or has a billing problem (HTTP 402, billing_error)",
    SPEND_LIMIT: "the account reached its spend limit (HTTP 429, enforced_spend_limit_reached)",
    TIMEOUT: "the request timed out",
    CONNECTION: "no connection to the API",
    OVERLOADED: "the API is overloaded (HTTP 529)",
    SERVER_ERROR: "the API had a server error (HTTP 5xx)",
    RATE_LIMITED: "rate limited (HTTP 429)",
    REQUEST_ERROR: "the API rejected the request (HTTP 4xx)",
    OTHER: "an unexpected API error",
}

SPEND_LIMIT_CODE = "enforced_spend_limit_reached"
WARN_AFTER = 2  # decisions in a row failed on other API errors: alert (high)
STOP_AFTER = 3  # ... and stop new decisions for the rest of the day
REPEAT_S = 15 * 60  # the warning repeats at most this often


def _body_prop(exc: BaseException, *path: str) -> str | None:
    """A string at `path` in the error's JSON body (older SDKs have no .type / .error_code)."""
    node: Any = getattr(exc, "body", None)
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node if isinstance(node, str) else None


def _is_anthropic(exc: BaseException) -> bool:
    return any(c.__module__.split(".")[0] == "anthropic" for c in type(exc).__mro__)


def failure_class(exc: BaseException) -> str | None:
    """The failure class of an Anthropic SDK error, or None for anything else (a cap reached,
    a bug). Decided by the status code, error.type and error.details.error_code only."""
    if not _is_anthropic(exc):
        return None
    status = getattr(exc, "status_code", None)
    status = status if isinstance(status, int) and not isinstance(status, bool) else None
    etype = getattr(exc, "type", None)
    etype = etype if isinstance(etype, str) else _body_prop(exc, "error", "type")
    code = getattr(exc, "error_code", None)
    code = code if isinstance(code, str) else _body_prop(exc, "error", "details", "error_code")
    if status == 401 or etype == "authentication_error":
        return AUTH
    if status == 403 or etype == "permission_error":
        return PERMISSION
    if status == 402 or etype == "billing_error":
        return BILLING
    if code == SPEND_LIMIT_CODE:
        return SPEND_LIMIT
    if status is None:  # no answer: a timeout is a kind of connection error in the SDK
        names = {c.__name__ for c in type(exc).__mro__}
        if "APITimeoutError" in names:
            return TIMEOUT
        if "APIConnectionError" in names:
            return CONNECTION
        return OTHER
    if status == 529 or etype == "overloaded_error":
        return OVERLOADED
    if status in (408, 504) or etype == "timeout_error":
        return TIMEOUT
    if status >= 500:
        return SERVER_ERROR
    if status == 429:
        return RATE_LIMITED
    if 400 <= status < 500:
        return REQUEST_ERROR
    return OTHER


def is_account(cls: str | None) -> bool:
    return cls in ACCOUNT_CLASSES


def account_alert(cls: str) -> str:
    """The alert for an account failure. Names the cause class, never the key."""
    return (f"Claude API: {MEANINGS.get(cls, cls)}. No new decisions today: every Claude call "
            "would fail the same way. The reconciler and the flat-by keep running. MANUAL "
            "ACTION NEEDED: fix the key or the account (ANTHROPIC_API_KEY in .env, or the "
            "Console's billing and limits), then check with python -m pipeline.check_anthropic")


def worst(classes: list[str]) -> str | None:
    """The class that names a decision's failure: an account class first, else the first."""
    for cls in classes:
        if is_account(cls):
            return cls
    return classes[0] if classes else None


class ApiHealth:
    """The day's record of failed Claude calls, shared by the metered client (any thread) and
    run_day (the main thread). `record` never raises."""

    def __init__(self, on_account: Callable[[str], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._window: list[str] = []
        self.account_failure: str | None = None  # the first account class seen today
        self.on_account = on_account

    def record(self, exc: BaseException) -> str | None:
        """Note one call's final failure; returns its class (None: not an API error). The
        first account failure of the day calls `on_account` at once (best effort)."""
        try:
            cls = failure_class(exc)
        except Exception:  # noqa: BLE001 - never into the agents' path
            return None
        if cls is None:
            return None
        first = False
        with self._lock:
            self._window.append(cls)
            if is_account(cls) and self.account_failure is None:
                self.account_failure = cls
                first = True
        if first and self.on_account is not None:
            try:
                self.on_account(cls)
            except Exception:  # noqa: BLE001 - a notification never touches a decision
                pass
        return cls

    def begin(self) -> None:
        """A decision starts: forget the last decision's failures."""
        with self._lock:
            self._window = []

    def end(self) -> list[str]:
        """The failure classes recorded since `begin`, in order."""
        with self._lock:
            out, self._window = self._window, []
        return out


@dataclass
class ApiStreak:
    """Decisions in a row that failed on API errors other than an account failure."""

    warn_after: int = WARN_AFTER
    stop_after: int = STOP_AFTER
    repeat: timedelta = field(default_factory=lambda: timedelta(seconds=REPEAT_S))
    count: int = 0
    warned_at: datetime | None = None

    def failed(self, now: datetime) -> tuple[bool, bool]:
        """One more failed decision. Returns (warn, stop): stop at stop_after in a row; else
        warn from warn_after in a row, at most once per `repeat`."""
        self.count += 1
        if self.count >= self.stop_after:
            return False, True
        if self.count >= self.warn_after and (
                self.warned_at is None or now - self.warned_at >= self.repeat):
            self.warned_at = now
            return True, False
        return False, False

    def succeeded(self) -> None:
        """A decision without an API failure: the count starts again."""
        self.count = 0
