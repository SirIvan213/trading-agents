"""The pre-AI plan gate (#297): is there any plan to buy before a billed call is made?

Before the analysts, run_decision asks plan_exit for every setup the Technical Analyst could
request, through the analyst's own executor (agents.tool_registry.ToolSession), so the gate
and the analyst see the same summary, levels, refusals and labels:
  - "orb" (structure or_low);
  - "level" with each distinct price in get_bars' price_levels other than the entry
    (last_close), named as plan_exit names a level: the first name with that price
    (session_low, session_high, or_low, or_high, vwap). Orders are market orders, so the
    entry is always last_close.
The reward multiple is left at its default: whether a plan exists does not depend on it.

Verdicts:
  - PLANS: at least one setup gave a plan. The decision goes on to the analysts as before;
    the analyst still makes its own plans, and only those reach the PlanLedger.
  - NO_PLANS: plan_exit refused every setup. The decision is a forced PASS ("no_plans")
    with no model call.
  - UNCHECKED: the gate could not tell (get_bars failed or returned no last_close, which
    may be a passing feed problem for a symbol the scan just saw trading; a call was refused
    as a bad request; an exception). The decision goes on to the analysts as before (the
    gate only saves calls; it never decides on a doubt).

The gate's plans are thrown away: its ToolSession has no ledger, the plans never leave this
module, and its attempts are recorded without plan ids. Nothing here sizes, limits or orders.
The gate makes no billed call: get_bars reads Alpaca market data (flat fee, rule 6).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from agents.tool_registry import ToolSession
from pipeline.market import NY
from tools.config import Limits
from tools.scan import ScanCriteria

PLANS, NO_PLANS, UNCHECKED = "plans", "no_plans", "unchecked"
# fixed texts, never built from data
EVERY_SETUP_REFUSED = "plan_exit refused every setup"
NO_LAST_CLOSE = "get_bars has no last_close: no bar this session"
GET_BARS_FAILED = "get_bars failed"
BAD_REQUEST = "a plan_exit call was refused as a bad request"
FAILED = "the gate failed"
FOUND = "plan_exit made a plan"


@dataclass(frozen=True)
class PlanGate:
    """The gate's verdict. `attempts` are plan_exit's own results, without plan ids."""

    status: str
    reason: str
    checked_at: str | None
    attempts: tuple[dict, ...] = field(default_factory=tuple)

    @property
    def no_plans(self) -> bool:
        """True only for a positive finding: no setup can be planned. Never on a doubt."""
        return self.status == NO_PLANS

    def to_record(self) -> dict:
        """JSON types only, for the decision record."""
        return {"status": self.status, "reason": self.reason, "checked_at": self.checked_at,
                "attempts": [dict(a) for a in self.attempts]}


def setup_menu(levels: dict[str, str]) -> list[dict[str, str]]:
    """The plan_exit inputs the Technical Analyst can send for these price_levels: orb, then
    a level setup for each distinct price other than last_close, in price_levels order (the
    first name with a price is the one plan_exit reports). Empty without a last_close."""
    entry = levels.get("last_close")
    if entry is None:
        return []
    menu = [{"setup": "orb", "entry": entry}]
    seen = {Decimal(entry)}
    for text in levels.values():
        price = Decimal(text)
        if price not in seen:
            seen.add(price)
            menu.append({"setup": "level", "entry": entry, "level": text})
    return menu


def check_plans(symbol: str, now: datetime, data: Any, limits: Limits) -> PlanGate:
    """Run the gate for `symbol` at `now` (aware). Never raises: any failure is UNCHECKED."""
    try:
        at = now.astimezone(NY).isoformat()
    except Exception:  # noqa: BLE001 - a bad clock reading is a doubt, never a PASS
        return PlanGate(UNCHECKED, FAILED, None)
    try:
        session = ToolSession(symbol=symbol, now=now, data=data, limits=limits,
                              criteria=ScanCriteria(), ledger=None)
        summary, is_error = session.execute("get_bars", {"symbol": symbol})
        if is_error or not isinstance(summary, dict):
            return PlanGate(UNCHECKED, GET_BARS_FAILED, at)
        levels = summary.get("price_levels")
        levels = levels if isinstance(levels, dict) else {}
        menu = setup_menu(levels)
        if not menu:
            return PlanGate(UNCHECKED, NO_LAST_CLOSE, at)  # no bar: a doubt, not a finding
        for inp in menu:
            session.execute("plan_exit", inp)
        attempts = tuple({**a.model_dump(mode="json"), "plan_id": None}
                         for a in session.plan_attempts)
        if len(attempts) != len(menu):  # an attempt that could not be recorded: a doubt
            return PlanGate(UNCHECKED, FAILED, at, attempts)
        if any(a["ok"] for a in attempts):
            return PlanGate(PLANS, FOUND, at, attempts)
        if any(a["error"] for a in attempts):
            return PlanGate(UNCHECKED, BAD_REQUEST, at, attempts)
        return PlanGate(NO_PLANS, EVERY_SETUP_REFUSED, at, attempts)
    except Exception:  # noqa: BLE001 - the gate never stops a decision; it only saves calls
        return PlanGate(UNCHECKED, FAILED, at)
