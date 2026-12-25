"""One decision end to end: analysts -> debate -> Trader -> order flow (Phase 4).

The only thing that crosses from the LLM side to the money side is the Trader's `plan_id`
string (issues #65, #85). The order flow gets that id, the pipeline's PlanLedger (filled by
plan_exit as plans were made, #64), the journal and the clock. It never sees the packet,
the debate, the Trader's text or any confidence.

`now` comes from the clock (the wall clock by default), never from packet.as_of or a plan's
as_of.

Before any billed call (#230), the event gate runs once as a pre-check
(pipeline.events.event_precheck), after the free SEC check: anything but CLEAR (EVENT, UNKNOWN,
or a pre-check that failed) skips the symbol with SymbolSkipped, journaled as `skipped` with
skip "event_gate", not counted and not retried that day. When today's calendar itself cannot
prove any symbol clear, every candidate is skipped this way (gate_scope "calendar"). The gates
at the ticket and at the approval re-check are unchanged.

Then, still before any billed call (#297), the plan gate (pipeline/plan_gate.py) asks
plan_exit, with no model, for every setup the Technical Analyst could request. If every one
is refused, the decision ends there as a forced PASS "no_plans": no analyst, no debate, no
Trader, and not counted (before_analysts is not called). The gate's plans are thrown away;
when it finds one, the analysts run as before and make their own plans, which alone reach the
PlanLedger.

Latency budget (#65): a plan older than limits.max_plan_age_s is refused, so the analysts,
the debate, the Trader and the human together must fit inside it. Therefore:
  - the analysts' timeout must be below max_plan_age_s (default: half of it);
  - every agent config, the debate rounds and the limits are checked BEFORE any API call;
  - before the (billed) Trader call, the time elapsed since the analysts started is
    compared with max_plan_age_s; if less than MIN_APPROVAL_S (30 s) would be left for the
    human, the Trader is not called and the decision is a forced PASS
    ("stale_before_trader");
  - the ticket says when the plan expires, and the re-check after approval refuses a plan
    that went stale while the human read it.
Elapsed time is measured from the analysts' start, which is no later than any plan's as_of,
so the check is conservative. `DecisionResult.budget` records the ages at each step.

Sending (Phase 5 PR 3): only when the caller passes a `broker` (tools.broker's paper client).
The ticket then says the approved order is SENT to the Alpaca paper account, and an approval
goes to pipeline.send.send_approved (re-check under the lock, write-ahead "submitting", one
POST, never resent). Without a broker nothing is sent, as in Phase 4.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from agents.debate import resolve_rounds, run_debate
from agents.llm import AgentConfig, config_for
from agents.orchestrator import AGENTS, load_checked_limits, run_analysts
from agents.schemas import DebateRecord, DecisionPacket
from agents.trader import TraderRun, forced_pass, run_trader
from journal.log import Journal, JournalError, JournalLockTimeout
from journal.orders import APPROVED
from pipeline.events import event_precheck, events_from, reporting_check
from pipeline.ledger import PlanLedger
from pipeline.market import NY
from pipeline.order_flow import (
    Ask,
    AutoPaperApprover,
    Clock,
    Outcome,
    Proposal,
    approve,
    gate_window_end,
    is_yes,
    propose,
    quotes_from,
    render_ticket,
    wall_clock,
)
from pipeline.plan_gate import PlanGate, check_plans
from pipeline.records import build_record, records_dir, write_record
from pipeline.send import SendResult, send_approved
from tools.event_gate import CLEAR, UNKNOWN
from tools.scan import validate_symbols

ALL_AGENTS = (*AGENTS, "bull", "bear", "trader")
# Seconds the human must have left to read the ticket; with less, the Trader is not called.
MIN_APPROVAL_S = 30


@dataclass
class DecisionResult:
    """Everything one decision produced. `outcome` is None when no approval was asked.

    `packet` and `debate` are None only for a PASS the plan gate decided before the analysts
    (#297: `pre_ai` true, forced_pass "no_plans", no model called)."""

    packet: DecisionPacket | None
    debate: DebateRecord | None
    trader: TraderRun
    ledger_run_id: str
    proposal: Proposal | None
    outcome: Outcome | None
    timings_ms: dict[str, int] = field(default_factory=dict)
    budget: dict[str, float | int | None] = field(default_factory=dict)
    record_error: str | None = None  # a PASS that could not be journaled (#190)
    sends: bool = False  # a broker was given: an approval is sent to the paper account
    sent: SendResult | None = None  # what happened at the broker (None: nothing sent)
    plan_gate: PlanGate | None = None  # #297: the pre-AI plan gate's verdict

    @property
    def pre_ai(self) -> bool:
        """The plan gate passed before any analyst ran: no billed call, not a decision."""
        return self.packet is None and self.plan_gate is not None and self.plan_gate.no_plans

    @property
    def ticket(self) -> str | None:
        return (render_ticket(self.proposal, sends=self.sends)
                if self.proposal is not None else None)


def _client_for(clients: dict[str, Any] | Any, agent: str) -> Any:
    return clients.get(agent) if isinstance(clients, dict) else clients


def _elapsed_s(start: datetime, now: datetime) -> float:
    return round((now - start).total_seconds(), 3)


REPORTING_SKIP = "reporting"  # #170: quarterly reporting not proven
EVENT_GATE_SKIP = "event_gate"  # #230: the event gate did not say CLEAR


class SymbolSkipped(ValueError):  # noqa: N818 - a skip, not an error
    """The symbol was skipped before any billed call, so no decision was spent. `kind` says
    which check: REPORTING_SKIP (#170: no 8-K item 2.02 in the last 100 days, so the event
    gate could only block it) or EVENT_GATE_SKIP (#230: the event gate said EVENT or
    UNKNOWN, so no order could be sent; `gate` holds the pre-check's result). `reason` says
    why."""

    def __init__(self, symbol: str, reason: str, *, kind: str = REPORTING_SKIP,
                 gate: dict | None = None) -> None:
        super().__init__(f"{symbol} skipped before any billed call: {reason}")
        self.symbol = symbol
        self.reason = reason
        self.kind = kind
        self.gate = gate


JOURNAL_LOCKED = "journal_locked"
JOURNAL_ERROR = "journal_error"
RECORD_ATTEMPTS = 2  # the record of a failed approval is written with one retry (#129)
MAX_SKIP_REASON = 500  # an event-gate skip's journaled reason, cut (its record keeps it whole)


def _append_with_retry(journal: Journal, entry: dict) -> JournalError | None:
    """Append `entry`, retried once (#129, #190). None when written, else the last error."""
    last: JournalError | None = None
    for _ in range(RECORD_ATTEMPTS):
        try:
            journal.append(entry)
            return None
        except JournalError as exc:
            last = exc
    return last


def _journal_pass(journal: Journal, clock: Clock | None, run_id: str, symbol: str,
                  forced: str | None, *, at: str | None = None, **extra: Any) -> str | None:
    """Journal a PASS, retried once (#190), checked_at from `clock` (or `at` without one).
    Never raises: returns the record_error text when it could not be written, else None."""
    checked_at: str | None = at
    if clock is not None:
        try:
            checked_at = clock().astimezone(NY).isoformat()
        except Exception:  # noqa: BLE001 - the record must not fail on the clock
            checked_at = None
    failed = _append_with_retry(journal, {
        "status": "pass", "run_id": run_id, "symbol": symbol, "forced_pass": forced,
        "checked_at": checked_at, **extra,
    })
    return None if failed is None else f"the PASS could not be journaled: {failed}"


def _event_precheck(data: Any, symbol: str, now: datetime, limits: Any) -> dict:
    """pipeline.events.event_precheck at `now`, for the ticket's window
    (order_flow.gate_window_end: today's flat-by). Never raises: a window that cannot be
    computed is UNKNOWN (scope "error"), a skip."""
    try:
        end = gate_window_end(now, limits)
    except Exception as exc:  # noqa: BLE001 - a pre-check that errors is a skip, not a pass
        return {"status": UNKNOWN, "scope": "error", "findings": [], "checked_at": None,
                "window_end": None,
                "reason": f"UNKNOWN (gate): pre-check failed ({type(exc).__name__})"}
    return event_precheck(data, symbol, now, end)


def _journal_failed(proposal: Proposal, journal: Journal, exc: JournalError,
                    clock: Clock, *, said_yes: bool) -> Outcome:
    """The outcome when approve() raised JournalError (#129): "journal_locked" for a lock
    timeout, else "journal_error". Nothing is approved. The attempt is journaled, retried
    once; if both writes fail, the outcome's reason says it was not recorded. The reason says
    whether the human approved or declined (#192)."""
    status = JOURNAL_LOCKED if isinstance(exc, JournalLockTimeout) else JOURNAL_ERROR
    answer = "after a yes" if said_yes else "recording a decline"
    reason = f"journal unavailable {answer}, nothing approved: {exc}"
    try:
        at = clock().astimezone(NY).isoformat()
    except Exception:  # noqa: BLE001 - the record must not fail on the clock
        at = None
    entry = {"status": status, "reason": reason, "run_id": proposal.run_id,
             "plan_id": proposal.plan_id,
             "symbol": proposal.plan.symbol if proposal.plan else None,
             "proposal_checked_at": proposal.checked_at, "checked_at": at,
             "answer": "yes" if said_yes else "declined"}
    if _append_with_retry(journal, entry) is not None:
        reason += " (and the attempt could not be journaled)"
    return Outcome(status, reason, proposal)


def _recording(ask: Ask, answers: list[object]) -> Ask:
    """`ask`, also keeping each answer in `answers` (an EOFError keeps none: a decline)."""
    def recorded(prompt: str) -> str:
        answer = ask(prompt)
        answers.append(answer)
        return answer
    return recorded


def run_decision(
    symbol: str,
    *,
    data: Any,
    clients: dict[str, Any] | Any,
    configs: dict[str, AgentConfig] | None = None,
    rounds: int | None = None,
    journal: Journal | None = None,
    clock: Clock = wall_clock,
    ask: Ask | None = input,
    timeout_s: float | None = None,
    broker: Any | None = None,
    before_analysts: Callable[[], object] | None = None,
    approver: AutoPaperApprover | None = None,
) -> DecisionResult:
    """Run one decision. `ask=None` stops after the ticket (no approval, nothing journaled
    as approved). A PASS, or a BUY that cannot be sized or fails the risk check, ends with
    no order. If the journal cannot be locked or written during approval (#129), the outcome
    is "journal_locked" (or "journal_error"), nothing is approved, and the attempt is
    journaled (one retry).

    `approver` (#285): run_day's AutoPaperApprover in approval_mode auto_paper, passed to
    approve(); None (every other caller) means a human answers `ask`.

    With a `broker` (the Alpaca paper client), an approved order is sent once through
    pipeline.send.send_approved; `result.sent` says what happened. Without one nothing is
    sent.

    Raises ValueError before any API call for: a bad symbol, an invalid limits config, a bad
    agent config or debate rounds, a naive clock, or `timeout_s` not below
    limits.max_plan_age_s. `timeout_s` defaults to half of max_plan_age_s.

    Raises SymbolSkipped (a ValueError) before any billed call when `data`'s SEC filings do
    not show an 8-K item 2.02 in the last 100 days (#170): a foreign private issuer, no SEC
    filer, or SEC unavailable. The event gate could only call it UNKNOWN, so no decision is
    spent on it. The skip is journaled (best effort).

    However the decision ends, a display-only record is written to
    journal/records/YYYY-MM-DD/<run_id>.json next to the journal (pipeline/records.py, #211):
    best effort, after the approval flow, and never able to change the outcome.

    Then the event gate as a pre-check (#230, pipeline.events.event_precheck), at the SEC
    check's clock reading and for the ticket's window: if it does not say CLEAR,
    SymbolSkipped (kind EVENT_GATE_SKIP, `gate` the pre-check's result) is raised before any
    billed call, and the skip is journaled (best effort) with skip "event_gate", gate_status
    and gate_scope. It reads the same per-day calendar caches as the ticket and never reads
    FMP, so it adds no FMP request. The gates at the ticket and at the approval re-check
    still run as before.

    Then the plan gate (#297, pipeline/plan_gate.py): plan_exit is asked, with no model, for
    every setup the Technical Analyst could request. If it refuses them all, the result is a
    forced PASS "no_plans" (`result.pre_ai`, packet and debate None): journaled as a PASS with
    `pre_ai: true`, recorded, and returned without calling `before_analysts` or any model. If
    the gate finds a plan, or cannot tell, the decision goes on as before.

    `before_analysts` (run_day, #156) is called after those checks and before the first
    billed call: the moment a decision starts and counts toward the day's cap. If it raises
    (a cap is reached), the exception propagates and no billed call is made.
    """
    try:
        validate_symbols([symbol])
    except (ValueError, AttributeError, TypeError):
        raise ValueError("symbol must be a valid ticker") from None
    limits = load_checked_limits()
    max_age = limits.max_plan_age_s
    analyst_timeout = max_age / 2 if timeout_s is None else timeout_s
    if not 0 < analyst_timeout < max_age:
        raise ValueError(
            f"timeout_s must be above 0 and below limits.max_plan_age_s ({max_age} s), "
            "leaving time for the debate, the Trader and approval")
    cfgs = {a: (configs or {}).get(a) or config_for(a) for a in ALL_AGENTS}
    rounds = resolve_rounds(rounds)
    journal = journal if journal is not None else Journal()
    sym = symbol.strip().upper()
    ledger = PlanLedger(sym)
    timings: dict[str, int] = {}
    budget: dict[str, float | int | None] = {
        "max_plan_age_s": max_age, "analyst_timeout_s": analyst_timeout}

    # #170: free SEC check before the first billed call. It reads its own clock, BEFORE
    # `started`: SEC latency must never eat into the plan's age budget (max_plan_age_s).
    checked = clock()
    if not isinstance(checked, datetime) or checked.tzinfo is None or \
            checked.utcoffset() is None:
        raise ValueError("clock must be timezone-aware")  # before any request, free or billed
    # P5-UI-1 (#211): a display-only record of this decision, written however it ends (a
    # finally), best effort: it never changes the outcome, the journal, timing or approval.
    rec: dict[str, Any] = {"coverage": None, "packet": None, "debate": None, "trader": None,
                           "result": None, "error": None, "started": False, "plan_gate": None,
                           "event_gate": None}
    try:
        coverage = reporting_check(data, sym, checked)
        rec["coverage"] = coverage
        if coverage.get("covered") is not True:
            reason = str(coverage.get("reason") or "quarterly reporting not proven")
            # best effort: a journal that cannot record the skip never turns it into a decision
            _append_with_retry(journal, {
                "status": "skipped", "symbol": sym, "run_id": ledger.run_id, "reason": reason,
                "checked_at": checked.astimezone(NY).isoformat(),
            })
            raise SymbolSkipped(sym, reason)

        # #230: the event gate, free, before the plan gate and the first billed call, at the
        # SEC check's clock reading (no new one: the plan-age clock has not started) and for
        # the ticket's window. Anything but CLEAR is a skip: no decision, nothing counted. The
        # gates at the ticket and at the approval re-check are unchanged and read every source
        # again, so a CLEAR here proves nothing later.
        pre = _event_precheck(data, sym, checked, limits)
        rec["event_gate"] = pre
        if pre["status"] != CLEAR:
            reason = f"event gate {pre['status']}: {pre['reason']}"
            _append_with_retry(journal, {  # best effort, like the #170 skip
                "status": "skipped", "symbol": sym, "run_id": ledger.run_id,
                "reason": reason[:MAX_SKIP_REASON], "checked_at": pre["checked_at"]
                or checked.astimezone(NY).isoformat(), "skip": EVENT_GATE_SKIP,
                "gate_status": pre["status"], "gate_scope": pre["scope"],
            })
            raise SymbolSkipped(sym, reason, kind=EVENT_GATE_SKIP, gate=pre)

        # #297: the plan gate, free, before the first billed call. When plan_exit refuses every
        # setup the Technical Analyst could ask for, the PASS is the tools' verdict: forced PASS
        # "no_plans", no model called, and not counted as a decision (before_analysts is not
        # called). Its plans are discarded; the analysts make their own (PlanLedger, #64).
        gate = check_plans(sym, checked, data, limits)  # the SEC check's reading: no new one
        rec["plan_gate"] = gate
        if gate.no_plans:
            trader = forced_pass(sym, "no_plans", cfgs["trader"])
            rec["trader"] = trader
            result = DecisionResult(None, None, trader, ledger.run_id, None, None, timings,
                                    budget, sends=broker is not None, plan_gate=gate)
            rec["result"] = result
            result.record_error = _journal_pass(journal, None, ledger.run_id, sym, "no_plans",
                                                at=gate.checked_at, pre_ai=True)
            return result

        if before_analysts is not None:
            before_analysts()  # the decision starts here (run_day counts it); raise = no call
        rec["started"] = True

        started = clock()  # the plan-age clock starts here, after the SEC check
        t0 = time.monotonic()
        packet = asyncio.run(run_analysts(
            sym, started, data=data, clients=clients, configs={a: cfgs[a] for a in AGENTS},
            timeout_s=analyst_timeout, limits=limits, ledger=ledger,
        ))
        rec["packet"] = packet
        timings["analysts"] = int((time.monotonic() - t0) * 1000)

        t0 = time.monotonic()
        debate = run_debate(packet, clients=clients,
                            configs={a: cfgs[a] for a in ("bull", "bear")}, rounds=rounds)
        rec["debate"] = debate
        timings["debate"] = int((time.monotonic() - t0) * 1000)

        age = _elapsed_s(started, clock())
        budget["age_before_trader_s"] = age
        t0 = time.monotonic()
        if age > max_age - MIN_APPROVAL_S:  # no time left to approve: skip the billed call
            trader = forced_pass(packet.symbol, "stale_before_trader", cfgs["trader"])
        else:
            trader = run_trader(packet, debate, client=_client_for(clients, "trader"),
                                config=cfgs["trader"])
        timings["trader"] = int((time.monotonic() - t0) * 1000)
        rec["trader"] = trader

        decision = trader.decision
        result = DecisionResult(packet, debate, trader, ledger.run_id, None, None, timings, budget,
                                sends=broker is not None, plan_gate=gate)
        rec["result"] = result  # the same object: later fields are read at write time
        if decision.action != "BUY" or not decision.plan_id:
            # #190: a PASS record that cannot be written (lock timeout, cut-off journal) is
            # retried once and reported in the result; it never raises out of the decision.
            result.record_error = _journal_pass(journal, clock, ledger.run_id, packet.symbol,
                                                trader.forced_pass)
            return result

        plan_id: str = decision.plan_id  # the ONLY value that crosses to the order path
        quotes = quotes_from(data)  # live quote, read again in the approval re-check (#68)
        events = events_from(data)  # earnings and halt gate, read again at the re-check (#112)
        result.proposal = propose(ledger, plan_id, journal=journal, clock=clock, quotes=quotes,
                                  events=events)
        budget["age_at_proposal_s"] = _elapsed_s(
            started, datetime.fromisoformat(result.proposal.checked_at))
        if ask is None:
            return result
        t0 = time.monotonic()
        answers: list[object] = []
        ask = _recording(ask, answers)  # #192: tells a yes from a decline if the journal fails
        try:
            result.outcome = approve(result.proposal, ledger, journal=journal, ask=ask,
                                     clock=clock, quotes=quotes, events=events,
                                     sends=broker is not None, approver=approver)
        except JournalError as exc:
            # #129: the journal lock timed out (or a write failed) after the answer. Nothing is
            # approved, since an approval exists only once its entry is written, but the attempt
            # must still leave a record: one entry, written with one retry.
            said_yes = ((bool(answers) and is_yes(answers[-1]))
                        or (approver is not None and is_yes(approver.last_answer)))
            result.outcome = _journal_failed(result.proposal, journal, exc, clock,
                                             said_yes=said_yes)
        timings["approval"] = int((time.monotonic() - t0) * 1000)
        budget["plan_age_at_approval_s"] = result.outcome.plan_age_s
        if broker is not None and result.outcome.status == APPROVED:
            t0 = time.monotonic()
            result.sent = send_approved(result.outcome, journal=journal, broker=broker, clock=clock)
            timings["send"] = int((time.monotonic() - t0) * 1000)
        return result

    except BaseException as exc:
        rec["error"] = exc
        raise
    finally:
        _write_record(journal, sym, ledger.run_id, checked, rec)
        rec.clear()  # drop the exception -> frame -> rec cycle at once


def _write_record(journal: Journal, symbol: str, run_id: str, started: datetime,
                  rec: dict[str, Any]) -> None:
    """Write the decision record (pipeline/records.py). Never raises: a record that cannot be
    built or written is logged by exception type and dropped."""
    try:
        day = started.astimezone(NY).date().isoformat()
        write_record(records_dir(journal.path), day, run_id, lambda: build_record(
            run_id=run_id, symbol=symbol, checked_at=started.astimezone(NY),
            coverage=rec["coverage"], packet=rec["packet"], debate=rec["debate"],
            trader=rec["trader"], result=rec["result"], error=rec["error"],
            started=rec["started"], plan_gate=rec["plan_gate"],
            event_gate=rec["event_gate"]))
    except Exception:  # noqa: BLE001 - a record never changes the decision
        pass
