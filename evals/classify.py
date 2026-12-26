"""How a PASS is classified (#387): by the plan ledger, not the forced-pass code.

Shared by evals.passes, evals.funnel and evals.weekly. It reads a decision record's
code-written fields only (the ledger, the runs' ok flags, the plan gate and the plan
attempts), never model text, and imports nothing that reaches a network client.

The groups, first match wins:
  - PRE_AI, "PASS: no plan, before the AI": the plan gate (#297, #396) found no setup it
    could plan, so no model ran. Journaled as a PASS with `pre_ai: true`; its record has
    `plan_gate.status` "no_plans", no analysts and no debate. Not a decision under rule 6:
    the reports keep it out of their decision counts and show it on its own line;
  - NO_PLAN, "PASS: no plan (tools)": the record says the technical run finished (its
    run's ok is true) and the ledger (`exit_plans`) is empty, whatever the forced_pass code
    (fatal_bear, no_plans or none). plan_exit refused every setup the analyst asked for, so
    the tools settled it;
  - EXTENDED, "PASS: every plan extended (tools)": the technical run finished and the ledger
    holds plans, but no plan B0's rule (evals.baseline.choose) can take: every one's labels
    say extended true or null (trader.md's mandatory PASS), or cannot be read;
  - otherwise by the code: FATAL_BEAR (fatal_bear), FORCED (any other code, such as
    analyst_failed) or CHOSEN (no code: the Trader chose to PASS on a plan it could buy).
A technical run that did not finish (`ok` false), or that the record does not show, leaves a
ledger that says nothing about the tools: those PASSes keep their code's group, and so does a
PASS without a record.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from evals.source import dec

PRE_AI = "PASS: no plan, before the AI"
NO_PLAN = "PASS: no plan (tools)"
EXTENDED = "PASS: every plan extended (tools)"
FATAL_BEAR = "PASS: fatal Bear"
FORCED = "PASS: forced (other)"
CHOSEN = "PASS"
SETUPS = ("orb", "level")
GATE_NO_PLANS = "no_plans"  # pipeline/plan_gate.py NO_PLANS


def readable_plans(record: Mapping[str, Any] | None) -> list[dict]:
    """The record's plan ledger, each plan as evals.baseline.choose reads it; a plan it
    could not read (another setup, no suggested multiple, a missing price) is left out."""
    plans = record.get("exit_plans") if isinstance(record, Mapping) else None
    out = []
    for p in plans if isinstance(plans, list) else []:
        if isinstance(p, Mapping) and p.get("setup") in SETUPS \
                and isinstance(p.get("labels"), Mapping) \
                and dec(p["labels"].get("suggested_multiple")) is not None \
                and all(dec(p.get(k)) is not None for k in ("entry", "stop", "target",
                                                           "risk_per_share")):
            out.append({**p, "structure": str(p.get("structure_level") or "")})
    return out


def technical_ok(record: Mapping[str, Any] | None) -> bool | None:
    """The technical run's ok flag as the record gives it: True (it finished), False (it
    did not: its ledger is empty because the report did not validate, not because the tools
    refused), or None (the record does not show the run)."""
    if not isinstance(record, Mapping):
        return None
    analysts = record.get("analysts")
    tech = analysts.get("technical") if isinstance(analysts, Mapping) else None
    run = tech.get("run") if isinstance(tech, Mapping) else None
    ok = run.get("ok") if isinstance(run, Mapping) else None
    return ok if isinstance(ok, bool) else None


def gate_no_plans(record: Mapping[str, Any] | None) -> bool:
    """The record of a PASS the plan gate decided before the analysts (#297)."""
    if not isinstance(record, Mapping):
        return False
    gate, trader = record.get("plan_gate"), record.get("trader")
    analysts = record.get("analysts")
    return isinstance(gate, Mapping) and gate.get("status") == GATE_NO_PLANS \
        and isinstance(trader, Mapping) and trader.get("forced_pass") == GATE_NO_PLANS \
        and not analysts and not record.get("debate")


def is_pre_ai(entries: Iterable[Mapping[str, Any]], record: Mapping[str, Any] | None) -> bool:
    """A pre-AI PASS: a `pass` entry with `pre_ai: true`, or a record the gate decided."""
    return any(e.get("status") == "pass" and e.get("pre_ai") is True for e in entries) \
        or gate_no_plans(record)


def pass_group(record: Mapping[str, Any] | None, code: object, *, pre_ai: bool) -> str:
    """The PASS's group (module docstring)."""
    if pre_ai:
        return PRE_AI
    if isinstance(record, Mapping) and technical_ok(record) is True:
        ledger = record.get("exit_plans")
        if not ledger:
            return NO_PLAN
        if not any(p["labels"].get("extended") is False for p in readable_plans(record)):
            return EXTENDED
    return FATAL_BEAR if code == "fatal_bear" else FORCED if code else CHOSEN


def attempts(record: Mapping[str, Any] | None, *, pre_ai: bool) -> list[dict] | None:
    """The plan_exit attempts that say which setups were asked for: the gate's for a pre-AI
    PASS, else the technical analyst's (#386). None when the record has none (a record from
    before #386, or no record)."""
    if not isinstance(record, Mapping):
        return None
    if pre_ai:
        gate = record.get("plan_gate")
        raw = gate.get("attempts") if isinstance(gate, Mapping) else None
    else:
        raw = record.get("plan_attempts")
    return [a for a in raw if isinstance(a, Mapping)] if isinstance(raw, list) else None


def asked(record: Mapping[str, Any] | None, setup: str, structure: str, *,
          pre_ai: bool) -> str:
    """Whether the setup (orb, or a level by its price_levels name) was asked of plan_exit:
    "yes", "no", or "unknown" when nothing code-written says (a record from before #386 with
    no ledger plan of that setup). For a pre-AI PASS the asker is the plan gate. An attempt
    refused as a bad request (`error` true) was never planned, so it does not count."""
    def same(setup_: object, structure_: object) -> bool:
        return setup_ == setup and (setup == "orb" or structure_ == structure)
    tries = attempts(record, pre_ai=pre_ai)
    if any(same(p.get("setup"), p.get("structure_level"))
           for p in readable_plans(record)):
        return "yes"
    if tries is None:
        return "unknown"
    return "yes" if any(same(a.get("setup"), a.get("structure_level")) for a in tries
                        if a.get("error") is not True) else "no"
