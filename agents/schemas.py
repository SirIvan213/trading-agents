"""Structured outputs every agent must return. Validated with Pydantic."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Evidence(BaseModel):
    point: str = Field(description="One concrete observation")
    source: str = Field(description="Tool or data the point came from")


ReasonCode = Literal[
    "api_error", "timeout", "cancelled", "refusal", "max_tokens",
    "invalid_output", "tool_rounds", "config_error", "exception",
]


class Catalyst(BaseModel):
    name: str = Field(
        description=(
            "copied exactly from the cited tool's `catalysts` or `red_flags` list "
            "(e.g. earnings, officer_change, halt)"
        )
    )
    source: str = Field(description="The tool that returned it")


class AnalystReport(BaseModel):
    agent: Literal["technical", "sentiment", "fundamentals"]
    symbol: str
    stance: Literal["bullish", "bearish", "neutral"]
    confidence: float = Field(ge=0, le=1)
    evidence: list[Evidence] = Field(min_length=1)
    catalysts: list[Catalyst] = Field(
        default_factory=list, description="Events from tool output, e.g. earnings inside the trade"
    )


class BullCase(BaseModel):
    symbol: str
    plan_id: str | None = Field(
        default=None,
        description="the packet plan this case argues for, or null; must be one of "
        "packet.exit_plans",
    )
    argument: str
    key_points: list[str] = Field(min_length=1)


class BearCase(BaseModel):
    symbol: str
    plan_id: str | None = Field(
        default=None,
        description="the packet plan this case challenges, or null; must be one of "
        "packet.exit_plans",
    )
    objections: list[str] = Field(min_length=3, description="At least three concrete objections")
    fatal: bool = Field(description="True if any objection alone should stop the trade")


class TraderDecision(BaseModel):
    """The Trader's choice. Long only: BUY one tool-produced plan by id, or PASS.

    Deliberately has NO price, stop, target, size or setup field (issues #65, #85): the order
    is built only from the pipeline's plan ledger by plan_id. `confidence` and `reasoning` are
    advisory and never reach sizing or risk_check (CLAUDE.md rule 2).
    """

    model_config = ConfigDict(extra="forbid")

    symbol: str
    action: Literal["BUY", "PASS"]
    plan_id: str | None = Field(
        default=None, description="plan_id from the packet's exit_plans; required for BUY"
    )
    confidence: float = Field(ge=0, le=1)
    reasoning: str

    @model_validator(mode="after")
    def _buy_needs_plan(self) -> TraderDecision:
        if self.action == "BUY" and not (self.plan_id or "").strip():
            raise ValueError("BUY requires a plan_id")
        return self


class UsageRecord(BaseModel):
    """Token counts for one API response or one usage iteration."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0


class IterationRecord(BaseModel):
    """One entry of response.usage.iterations."""

    type: str
    model: str | None = None
    usage: UsageRecord


class CallRecord(BaseModel):
    """One API call: which model was asked, which actually served it, and what it cost."""

    requested_model: str
    serving_model: str
    fallback_ran: bool
    stop_reason: str | None = None
    refusal_category: str | None = None
    fallback_from: str | None = None  # model that declined, from the last fallback block
    usage: UsageRecord
    iterations: list[IterationRecord] = Field(default_factory=list)

    def billed_usage(self) -> UsageRecord:
        """The tokens this call processed, for cost reporting and the daily token cap (#58).

        The rule (Claude API docs, refusals and fallback: "usage.iterations is the per-attempt
        source of truth; top-level usage covers only the attempt that produced the returned
        message"): when `usage.iterations` is present, the call's tokens are the SUM of its
        iterations, every type included (message, fallback_message, compaction ...), so a
        declined hop's tokens are counted. Without iterations, the top-level usage. Each
        field is the larger of the two, so a response whose iterations under-report never
        counts less than its top-level usage (the cap fails toward counting more)."""
        top = self.usage
        if not self.iterations:
            return top
        keys = ("input_tokens", "output_tokens", "cache_creation_input_tokens",
                "cache_read_input_tokens")
        summed = {k: sum(getattr(i.usage, k) for i in self.iterations) for k in keys}
        return UsageRecord(**{k: max(summed[k], getattr(top, k)) for k in keys})


TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens",
              "cache_read_input_tokens")


def token_totals(calls: list[CallRecord]) -> dict[str, int]:
    """Tokens processed across `calls`, per kind: each call's billed_usage(), which sums
    usage.iterations when present (a fallback's declined hop included, #58). The daily token
    cap (run_day, Phase 5 PR 6) counts the sum of all four kinds."""
    totals = dict.fromkeys(TOKEN_KEYS, 0)
    for c in calls:
        billed = c.billed_usage()
        for k in TOKEN_KEYS:
            totals[k] += getattr(billed, k)
    return totals


class RetryRecord(BaseModel):
    """Why one attempt was rejected and retried (issue #87).

    `reason` is the stored reason, the same text a final failure would store. For the debate
    money check it is count-only and never quotes a rejected value (the detailed hint goes
    only to the model); an analyst reason may name the source or catalyst it rejected.
    """

    attempt: int = Field(description="1-based attempt that failed and was retried")
    reason: str
    reason_code: ReasonCode


class AgentRunRecord(BaseModel):
    """Audit record of one analyst run (all of its API calls)."""

    agent: str
    requested_model: str
    effort: str
    ok: bool
    reason: str | None = None
    reason_code: ReasonCode | None = None  # None when ok
    duration_ms: int
    calls: list[CallRecord] = Field(default_factory=list)
    retries: list[RetryRecord] = Field(
        default_factory=list, description="attempts rejected before the final one"
    )


class PlanLabels(BaseModel):
    """Tool-computed labels for one plan (tools/plan_labels.py). Context only: they never
    feed sizing, stops, targets or risk_check."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    extended: bool | None = Field(
        description="entry more than max_extension_atr_5m 5-minute ATRs above VWAP; null = unknown"
    )
    stop_within_max_width: bool | None = Field(
        description="the stop is no wider than max_stop_atr_5m 5-minute ATRs (good, not 'too "
                    "tight'); null = unknown"
    )
    suggested_multiple: str = Field(
        description="highest reward multiple plan_exit allowed for this plan"
    )
    atr_5m_provisional: bool = Field(
        description="the 5-minute ATR came from fewer than 14 bars (early session)"
    )


class PlanContext(BaseModel):
    """plan_exit's structural context, stored on the record so the Bull, Bear and Trader can
    tell two plans with the same entry and stop apart (#113). Tool output; it never feeds
    sizing, stops, targets or risk_check."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    target_vs_session_high: Literal["below", "at_or_above", "unknown"]
    risk_atr_5m: str | None = Field(description="risk per share in 5-minute ATRs")
    entry_vs_vwap_atr_5m: str | None = Field(description="entry minus VWAP in 5-minute ATRs")
    session_high_vs_entry_atr_5m: str | None = Field(
        description="session high minus entry in 5-minute ATRs")
    atr_5m: str | None = Field(description="the 5-minute ATR used (may be provisional)")


class ExitPlanRecord(BaseModel):
    """One successful exit_plan result, stored by the plan_exit executor.

    The ONLY sanctioned source of order prices. Produced by the plan_exit executor from tool
    output, never by a model and never parsed from report text.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    plan_id: str
    symbol: str
    setup: Literal["orb", "level"]
    entry: str
    stop: str
    target: str
    risk_per_share: str
    reward_to_risk: str
    time_exit: str
    entry_level: str = Field(description="price_levels name that entry matched")
    structure_level: str | None = Field(
        description='price_levels name used as level, or "or_low" for orb'
    )
    as_of: str = Field(description="New York ISO timestamp")
    # Issue #118: orders are market orders, so the entry must be the session's last close when
    # the plan was made. None (a record not built by plan_exit) is refused by build_order.
    last_close: str | None = Field(
        default=None, description="get_bars last_close price level when the plan was made"
    )
    labels: PlanLabels | None = Field(
        default=None, description="tool-computed plan labels (context only)"
    )
    context: PlanContext | None = Field(
        default=None, description="plan_exit's structural context (context only, #113)"
    )


PLAN_ATTEMPT_REASON_MAX = 200  # characters of plan_exit's own refusal text kept per attempt


class PlanAttempt(BaseModel):
    """One plan_exit call as the executor saw it (#386): written by code, never by a model.

    Context only, like PlanContext: nothing in the order path reads it, and an order is built
    only from the PlanLedger. `reason` is the refusal text plan_exit (tools.exit_plan or the
    executor) constructed, cut to PLAN_ATTEMPT_REASON_MAX characters; `error` is true when the
    call was refused as a bad request (e.g. "call get_bars first") rather than planned and
    refused. `structure_level` is the price_levels name the executor resolved ("or_low" for
    orb), never the model's raw price. `plan_id` is set only when a plan was made.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    setup: Literal["orb", "level"] | None
    structure_level: str | None
    reward_multiple: str | None = Field(description="the menu value asked for; None = default")
    ok: bool
    error: bool
    reason: str | None = Field(default=None, max_length=PLAN_ATTEMPT_REASON_MAX)
    plan_id: str | None = None


class DecisionPacket(BaseModel):
    """The three analyst reports for one symbol plus their run records."""

    symbol: str
    as_of: str = Field(description="New York ISO timestamp")
    reports: dict[str, AnalystReport] = Field(
        description="keys: technical, sentiment, fundamentals"
    )
    runs: dict[str, AgentRunRecord]
    all_ok: bool
    exit_plans: list[ExitPlanRecord] = Field(
        default_factory=list,
        description="Technical run's plans; only when that run's report validated",
    )
    # #386: every plan_exit call of the technical run, refused or not, in order. Context only:
    # the debate and Trader payloads do not include it, and no order path reads it.
    plan_attempts: list[PlanAttempt] = Field(default_factory=list)


class DebateTurn(BaseModel):
    """One side's turn in the debate, with its audit record."""

    round: int
    side: Literal["bull", "bear"]
    case: BullCase | BearCase
    run: AgentRunRecord

    @model_validator(mode="after")
    def _side_matches_case(self) -> DebateTurn:
        """A bull turn holds a BullCase and a bear turn a BearCase."""
        expected = BullCase if self.side == "bull" else BearCase
        if not isinstance(self.case, expected):
            raise ValueError(f"side {self.side!r} requires a {expected.__name__}")
        return self


class DebateRecord(BaseModel):
    """Outcome of the bull/bear debate. Advisory text only; never feeds sizing or orders."""

    symbol: str
    as_of: str
    rounds_planned: int
    rounds_run: int
    turns: list[DebateTurn]
    stopped_early: bool
    fatal: bool
    requested_same_model: bool = Field(description="bull and bear were configured with one model")
    same_model: bool = Field(
        description="both sides requested and were served by the same model"
    )
    final_bull: BullCase | None
    final_bear: BearCase | None
    all_ok: bool
    # #163: the debate was not run (no Bull or Bear call), e.g. because an analyst failed and
    # the Trader's PASS is already fixed. A skipped debate has no turns and no final cases.
    skipped: bool = False
    skip_reason: str | None = None

    @model_validator(mode="after")
    def _skipped_has_no_debate(self) -> DebateRecord:
        """A skipped record (#163) carries nothing a debate would: no turns, no final cases,
        not ok, not fatal, and a reason. Its shape cannot drift into a clean-looking run."""
        if self.skipped and (self.turns or self.final_bull is not None
                             or self.final_bear is not None or self.all_ok or self.fatal
                             or self.rounds_run != 0 or self.stopped_early
                             or not self.skip_reason):
            raise ValueError("a skipped debate has no turns, no final cases and a reason")
        return self
