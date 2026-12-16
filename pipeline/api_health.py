"""Claude API health for run_day: which kind of failure a billed Claude call ended in,
and what run_day does about it. Off the order path: nothing here sizes, checks, approves,
sends, reconciles or flattens anything; it only tells run_day to start no new decision.

On 2026-12-14 and 12-15 every decision on the server failed because the Anthropic key was
invalid (HTTP 401): the analysts ended in api_error, the Trader was a forced PASS, no token was
billed, and nothing told Ivan. So:

  - every Claude call run_day makes goes through pipeline.metering.MeteredClient, which tells
    the day's ApiHealth when the call starts and how it ended (after its one retry). Each call
    belongs to the decision it started in: a late answer of an abandoned call never counts
    toward a later decision;
  - a decision that ends without a model decision while its calls are still waiting on the
    API (the analysts were given up at their timeout before the call's own timeout and retry
    ran out) failed as HANGING: a hanging API is caught, not passed off as a PASS. (A slow
    API, or analysts whose tools used up their time, look the same: the alert says so.)
  - `failure_class` names the failure from the HTTP status, the API's error type and its
    error code, never from the message text, and never from anything holding the key;
  - an ACCOUNT failure (the key refused, no permission, out of credit, over the spend limit)
    fails every later call too. The first one calls ApiHealth's listener at once (run_day posts
    an urgent phone alert from it), and run_day starts no new decision for the rest of the day;
  - any other API failure (a timeout, a lost connection, 5xx, overloaded, a rate limit, a
    rejected request) counts toward ApiStreak: WARN_AFTER decisions in a row that failed that
    way alert (high, at most every REPEAT_S), STOP_AFTER in a row stop new decisions for the
    day. One decision without such a failure that got at least one API reply resets the
    count.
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
ON_HOLD = "on_hold"
ACCOUNT_CLASSES = (AUTH, PERMISSION, BILLING, SPEND_LIMIT, ON_HOLD)
# Other API failures: they may pass on their own.
TIMEOUT, CONNECTION, OVERLOADED, SERVER_ERROR = "timeout", "connection", "overloaded", "server"
RATE_LIMITED, REQUEST_ERROR, OTHER = "rate_limited", "request", "other"
HANGING = "hanging"  # run_day: calls still waiting when an undecided decision ended

MEANINGS: dict[str, str] = {
    AUTH: "the API key was refused (HTTP 401, authentication_error: invalid, revoked or "
          "missing)",
    PERMISSION: "the API key is not allowed to make this request (HTTP 403, permission_error)",
    BILLING: "the account is out of credit or has a billing problem (HTTP 402, billing_error)",
    SPEND_LIMIT: "the account reached a spend limit (error code ..._spend_limit_reached)",
    ON_HOLD: "the organization is on hold (error code organization_on_hold)",
    TIMEOUT: "the request timed out",
    CONNECTION: "no connection to the API",
    OVERLOADED: "the API is overloaded (HTTP 529)",
    SERVER_ERROR: "the API had a server error (HTTP 5xx)",
    RATE_LIMITED: "rate limited (HTTP 429)",
    REQUEST_ERROR: "the API rejected the request (HTTP 4xx)",
    OTHER: "an unexpected API error",
    HANGING: "Claude calls were still waiting when the analysts' time ran out (a hanging or "
             "slow API, or analysts out of time)",
}

SPEND_LIMIT_CODE = "enforced_spend_limit_reached"
# error.details.error_code values that are account failures whatever the status (anthropic
# 2.18's ErrorDetails): the enforced, contract and linked-organization spend limits end in
# SPEND_LIMIT_SUFFIX; these name billing that cannot go through.
SPEND_LIMIT_SUFFIX = "spend_limit_reached"
BILLING_CODES = frozenset({"linked_organization_billing_unavailable", "user_profile_not_billable",
                           "user_profile_billing_not_authorized"})
ON_HOLD_CODE = "organization_on_hold"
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
    if isinstance(code, str):  # the most specific: it names the cause
        if code.endswith(SPEND_LIMIT_SUFFIX):
            return SPEND_LIMIT
        if code in BILLING_CODES:
            return BILLING
        if code == ON_HOLD_CODE:
            return ON_HOLD
    if status == 401 or etype == "authentication_error":
        return AUTH
    if status == 403 or etype == "permission_error":
        return PERMISSION
    if status == 402 or etype == "billing_error":
        return BILLING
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


@dataclass(frozen=True)
class DecisionApi:
    """What a decision's Claude calls did: the failure classes of the calls that started in it
    (in order), how many got a reply, and how many were still waiting when it ended."""

    classes: tuple[str, ...] = ()
    replies: int = 0
    in_flight: int = 0


class ApiHealth:
    """The day's record of Claude calls, shared by the metered client (any thread) and run_day
    (the main thread). Every method is thread-safe and never raises."""

    def __init__(self, on_account: Callable[[str], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._generation = 0  # the current decision; begin() starts the next one
        self._window: list[str] = []
        self._replies = 0
        self._in_flight: dict[int, int] = {}  # generation -> calls not ended yet
        self.account_failure: str | None = None  # the first account class seen today
        self.on_account = on_account

    def call_started(self) -> int:
        """A call starts: returns its generation, to pass to call_ended."""
        with self._lock:
            gen = self._generation
            self._in_flight[gen] = self._in_flight.get(gen, 0) + 1
            return gen

    def call_ended(self, generation: int, exc: BaseException | None = None) -> str | None:
        """The call of `generation` ended: a reply (exc None) or its final failure. Returns
        the failure class (None: a reply, or not an API failure such as a cap reached). Only a
        call of the current decision counts toward it; an account failure counts whenever it
        comes, and the first one of the day calls `on_account` at once (best effort)."""
        try:
            cls = failure_class(exc) if exc is not None else None
        except Exception:  # noqa: BLE001 - never into the agents' path
            cls = None
        first = False
        with self._lock:
            left = self._in_flight.get(generation, 0) - 1
            if left > 0:
                self._in_flight[generation] = left
            else:
                self._in_flight.pop(generation, None)
            if generation == self._generation:
                if exc is None:
                    self._replies += 1
                elif cls is not None:
                    self._window.append(cls)
            if is_account(cls) and self.account_failure is None:
                self.account_failure = cls
                first = True
        if first and self.on_account is not None:
            try:
                self.on_account(cls)  # type: ignore[arg-type]
            except Exception:  # noqa: BLE001 - a notification never touches a decision
                pass
        return cls

    def record(self, exc: BaseException) -> str | None:
        """One failed call of the current decision (started and ended now)."""
        return self.call_ended(self.call_started(), exc)

    def begin(self) -> None:
        """A decision starts: a new generation, with nothing recorded yet."""
        with self._lock:
            self._generation += 1
            self._window, self._replies = [], 0

    def end(self) -> DecisionApi:
        """What the current decision's calls did, and close it: a call of this decision that
        ends later (an abandoned analyst's) never counts toward any decision. Calls made
        between decisions belong to no decision either."""
        with self._lock:
            out = DecisionApi(tuple(self._window), self._replies,
                              self._in_flight.get(self._generation, 0))
            self._generation += 1
            self._window, self._replies = [], 0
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
        """A decision without an API failure that got an API reply: the count starts again."""
        self.count = 0
