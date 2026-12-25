"""PASS scoring (#334's addition, Phase 6 PR 7): every plan the agents considered, replayed.

    python -m evals.passes --journal <copy of decisions.jsonl> [--records <copy>]
        [--cache evals/cache] [--json <file>]

Reads a journal copy, its decision records and the bar cache (no request here: python -m
evals.bars --journal <copy> --decisions --baseline fetches, after #362). Pre-registered
(fixed before any data, #334's comment of 2026-12-23):
  - decisions: one per run_id the agents journaled (a PASS, a no_order, an approval, a
    refusal at the re-check, a declined or timed-out ticket), as evals.weekly counts them.
    BUY or PASS is the Trader's action in the record (the journal's status without one).
    A PASS is grouped by its plan ledger first, then by the Trader's forced_pass code
    (evals.classify, #387): "no plan (tools)" when the technical run finished with an empty
    ledger, whatever the code; "every plan extended (tools)" when no plan's labels say
    extended false; otherwise "fatal Bear" for fatal_bear, "forced (other)" for any other
    code (analyst_failed, ...), else a chosen PASS. A PASS the plan gate decided before the
    analysts (#297: `pre_ai: true`) is its own group, "no plan, before the AI", and is not a
    decision (rule 6): it is left out of the decision count. A BUY's fate: sent; refused
    at the re-check ("price moved" apart); changed after approval; approved, not sent;
    timed out (a run_day_approval_timeout entry for the run); declined; no order (by stage,
    "price moved" apart);
  - the plan replayed: for a BUY, the plan the Trader chose (its plan_id in the record's plan
    ledger, exactly as the tools built it: the Trader picks no multiple). For a PASS, the
    plan B0's rule picks from that decision's ledger (evals.baseline.choose: none when every
    plan is extended or its extension unknown). A recorded plan is at its suggested
    multiple (plan_exit builds it so); one that is not is replayed as recorded and counted.
    No model text is read for any of it;
  - sent at the decision's end: the record's checked_at plus its analyst, debate and Trader
    timings (not the approval's or the send's; never before the plan's as_of), so a PASS's
    plan meets the price the agents' time left it, as a BUY's did. A sent BUY is replayed
    from there too, not from its recorded send (under manual approval that comes up to a
    ticket's wait later), so every decision is timed alike;
  - fills: evals.baseline.simulate, B0's 1-minute rules: the entry at the limit (entry + the
    slippage allowance, tools.slippage.minimum_allowance) if the next bar, within 60 s,
    trades at or below it; the stop at the stop price or a gap's open; the target only when
    traded through; stop before target in the same bar; else out at the flat-by bar's
    close (kept as pre-registered, #363; the report adds every score with the flat-by exits
    at the flat-by bar's open, a sensitivity line that no decision uses). Size from
    tools.size.size_position (for the fees); no risk_check or event gate:
    this scores the plan, not the day it fell on. R is the ledger's (evals.baseline.money).
    A group's mean R is over its FILLED plans; a no-fill is counted apart, never as 0R;
  - the agents vs B0, two ways, on each (day, symbol) both decided and whose bars are cached,
    0R for no trade on either side, both at the allowance fill; the mean of the
    per-candidate differences with its bootstrap intervals:
      as traded: each side under its own limits. B0 as evals.baseline runs it (its cycle
        time, its menu, risk_check on its own simulated day). The agents' BUY counts its
        replay only when the order was sent or refused because the price moved, at sizing or
        at the re-check (whether the limit fills is the replay's to say); a BUY a limit, the
        gate, a human, a timeout or an unsent approval (--send off, a send failure) stopped
        is 0R, as a refused B0 candidate is;
      same ledger: the agents' own decisions, at their send time, no limits on either side;
        only the choice differs: the agents' (the BUY's plan, or none for a PASS) against
        B0's rule over the same ledger, on the decisions where either side picked a plan.
A separate check (#387), pre-registered on #334 (issuecomment-8064011339, 2026-12-25, with
the ledger classification): B0's menu at the agents' decision time. For each
PASS in "no plan (tools)", "no plan, before the AI" or "every plan extended (tools)",
evals.baseline.menu runs on the cached 1-minute bars completed by the decision's time (the
packet's as_of, debate.as_of in the record; the plan gate's checked_at for a pre-AI PASS),
evals.baseline.choose picks, and the pick is replayed as above, sent at the decision's end.
The agents never saw these plans, so the check is in no group, BUY - PASS, as_traded or
same_ledger. Per record it gives B0's plan, its outcome, and whether plan_exit was asked for
that setup (the record's plan_attempts, #386, or the gate's attempts for a pre-AI PASS; from
a record before #386 only a ledger plan of that setup says yes, else "unknown").
Model output never sets a price here: the plans are the tools', the choice is a plan_id or
B0's rule.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from evals.barcache import CLOSE, DEFAULT_CACHE, NY, OPEN, BarCache, MissingBars, flat_by_time
from evals.baseline import choose, menu, money, simulate
from evals.baseline import run as b0_run
from evals.classify import (
    CHOSEN,
    EXTENDED,
    FATAL_BEAR,
    FORCED,
    NO_PLAN,
    PRE_AI,
    asked,
    is_pre_ai,
    pass_group,
    readable_plans,
)
from evals.costs import FeeSchedule, load_fees
from evals.source import EvalsError, aware, dec, load, to_json, write_text
from evals.stats import difference, summarize
from tools.config import Limits, load_limits
from tools.size import Plan, size_position
from tools.slippage import minimum_allowance

BUY_STATUSES = frozenset({"no_order", "approved_not_sent", "declined",
                          "refused_after_approval", "changed_after_approval"})
DECISIONS = BUY_STATUSES | {"pass"}
TIMEOUT = "run_day_approval_timeout"
TIMINGS = ("analysts", "debate", "trader")
GROUPS = ("BUY", CHOSEN, FATAL_BEAR, FORCED, NO_PLAN, EXTENDED, PRE_AI)
# the separate check of B0's menu at the decision time (#387)
MENU_CHECKED = (NO_PLAN, PRE_AI, EXTENDED)
NO_PLANS = (NO_PLAN, PRE_AI)
SETUP_KINDS = ("ORB", "VWAP", "session_low", "other levels")
# fewer filled plans than this: too few to conclude anything (#334 section 5: at least 40
# B0 samples before a rule applies, as evals.weekly RULE_SAMPLES)
MIN_SAMPLE = 40
REPLAYED_AS_TRADED = ("sent", "no order: price moved", "refused at the re-check: price moved")


_plans = readable_plans


def menu_time(record: Mapping[str, Any] | None, entries: Sequence[Mapping[str, Any]], *,
              pre_ai: bool) -> datetime | None:
    """The decision's time for B0's menu (#387): the packet's as_of (debate.as_of); for a
    pre-AI PASS, which has no packet, the plan gate's checked_at, else its pass entry's
    checked_at. A post-AI record without a debate has no decision time here (its plan_gate
    time is before the analysts ran)."""
    debate = record.get("debate") if isinstance(record, Mapping) else None
    if isinstance(debate, Mapping) and aware(debate.get("as_of")) is not None:
        return aware(debate.get("as_of"))
    if not pre_ai:
        return None
    gate = record.get("plan_gate") if isinstance(record, Mapping) else None
    if isinstance(gate, Mapping) and aware(gate.get("checked_at")) is not None:
        return aware(gate.get("checked_at"))
    return next((aware(e.get("checked_at")) for e in entries if e.get("pre_ai") is True
                 and aware(e.get("checked_at")) is not None), None)


def off_multiple(plan: Mapping[str, Any] | None) -> bool:
    """A plan not at its suggested multiple (plan_exit builds every plan at it)."""
    if not plan:
        return False
    return dec(plan.get("reward_to_risk")) != dec(plan["labels"].get("suggested_multiple"))


def decision_end(record: Mapping[str, Any] | None,
                 plan: Mapping[str, Any]) -> datetime | None:
    """When the decision ended: checked_at plus its timings, never before the plan's as_of."""
    as_of = aware(plan.get("as_of"))
    start = aware(record.get("checked_at")) if isinstance(record, Mapping) else None
    timings = record.get("timings_ms") if isinstance(record, Mapping) else None
    if start is None or not isinstance(timings, Mapping):
        return as_of
    ms = sum(v for k, v in timings.items()
             if k in TIMINGS and isinstance(v, int) and not isinstance(v, bool) and v > 0)
    end = start + timedelta(milliseconds=ms)
    return max(end, as_of) if as_of else end


def fate(statuses: Sequence[Mapping[str, Any]], *, sent: bool, timed_out: bool) -> str:
    """What became of a BUY, from its journal entries."""
    by = {e.get("status"): e for e in statuses}
    if sent:
        return "sent"
    if "refused_after_approval" in by:
        why = str(by["refused_after_approval"].get("reason") or "")
        return "refused at the re-check: price moved" if "price moved" in why \
            else "refused at the re-check"
    for status, name in (("changed_after_approval", "changed after approval"),
                         ("approved_not_sent", "approved, not sent")):
        if status in by:
            return name
    if "declined" in by:
        return "timed out" if timed_out else "declined"
    if "no_order" in by:
        stage = by["no_order"].get("stage")
        why = str(by["no_order"].get("reason") or "")
        return "no order: price moved" if why.startswith("price moved") \
            else f"no order ({stage or 'unknown stage'})"
    return "unknown"


def decisions(entries: Iterable[dict], records: Mapping[str, dict]) -> list[dict]:
    """One row per decision (module docstring), oldest first, with the plan it replays and
    the plan B0's rule picks from the same ledger."""
    entries = list(entries)
    by_run: dict[str, list[dict]] = {}
    for e in entries:
        if e.get("status") in DECISIONS and isinstance(e.get("run_id"), str) \
                and aware(e.get("checked_at")) is not None:
            by_run.setdefault(e["run_id"], []).append(e)
    submitted = {e.get("client_order_id") for e in entries
                 if e.get("status") in ("submitting", "submitted")}
    timeouts = {e.get("run_id") for e in entries if e.get("status") == TIMEOUT}
    rows = []
    for rid, es in by_run.items():
        first = min(es, key=lambda e: aware(e["checked_at"]))
        when = aware(first["checked_at"])
        rec = records.get(rid)
        trader = rec.get("trader") if isinstance(rec, Mapping) else None
        trader = trader if isinstance(trader, Mapping) else {}
        action = trader.get("action")
        if action not in ("BUY", "PASS"):
            action = "PASS" if any(e["status"] == "pass" for e in es) else "BUY"
        code = trader.get("forced_pass") or next(
            (e.get("forced_pass") for e in es if e.get("forced_pass")), None)
        plans = _plans(rec)
        rule_plan, rule_why = choose(plans) if plans else (
            None, "no record" if rec is None else "no valid plan")
        pre_ai = action == "PASS" and is_pre_ai(es, rec)
        at = menu_time(rec, es, pre_ai=pre_ai)
        if action == "BUY":
            group = "BUY"
            sent = any(e.get("client_order_id") in submitted for e in es
                       if e.get("client_order_id"))
            kind = fate(es, sent=sent, timed_out=rid in timeouts)
            pid = trader.get("plan_id") or first.get("plan_id")
            plan = next((p for p in plans if p.get("plan_id") == pid), None)
            why = None if plan else ("no record" if rec is None else "the chosen plan is "
                                     "not in the record's ledger")
        else:
            group = pass_group(rec, code, pre_ai=pre_ai)
            kind, plan, why = group, rule_plan, rule_why
        rows.append({"run_id": rid, "day": when.astimezone(NY).date(), "at": when,
                     "symbol": str(first.get("symbol") or "").strip().upper(),
                     "action": action, "group": group, "kind": kind, "forced_pass": code,
                     "decision": not pre_ai, "menu_at": at,
                     "menu_sent_at": decision_end(rec, {"as_of": at.isoformat()})
                     if at else None,
                     "plan": plan, "no_plan": why, "rule_plan": rule_plan,
                     "rule_no_plan": rule_why, "has_record": rec is not None,
                     "off_multiple": off_multiple(plan),
                     "sent_at": decision_end(rec, plan) if plan else None,
                     "rule_sent_at": decision_end(rec, rule_plan) if rule_plan else None})
    return sorted(rows, key=lambda r: (r["at"], r["run_id"]))


def replay(plan: Mapping[str, Any] | None, why: str | None, sent_at: datetime | None,
           symbol: str, day: date, cache: BarCache, limits: Limits,
           fees: FeeSchedule, basis: str = CLOSE) -> dict:
    """A plan on the 1-minute bars (module docstring); `basis` prices a flat-by exit."""
    if plan is None:
        return {"outcome": "no plan", "why": why}
    if sent_at is None:
        return {"outcome": "no plan", "why": NO_TIME}
    entry, stop, target = (Decimal(str(plan[k])) for k in ("entry", "stop", "target"))
    allowance = minimum_allowance(entry, limits)
    sized = size_position(Plan(symbol, entry, stop, target), limits, slippage=allowance)
    if sized.get("ok") is not True:
        return {"outcome": "size refused", "why": str(sized.get("reason"))[:120]}
    try:
        bars = cache.minute(symbol, day)
    except MissingBars as exc:
        return {"outcome": "bars missing", "missing": (exc.timeframe, exc.symbol, exc.day)}
    fill_bar, out = simulate(bars, sent_at, entry + allowance, stop, target, day, limits,
                             basis)
    base = {"setup": plan.get("setup"), "plan_id": plan.get("plan_id"), "entry": entry,
            "stop": stop, "target": target, "shares": int(sized["shares"])}
    if fill_bar is None:
        return {**base, "outcome": "no fill"}
    if out is None:
        return {**base, "outcome": "no flat-by exit"}
    gross, net, r_net = money(int(sized["shares"]), entry, stop, entry + allowance,
                              out.price, day, fees)
    return {**base, "outcome": "filled", "filled_at": fill_bar.ts, "exit": out.price,
            "exit_reason": out.reason, "exited_at": out.at, "gross_pnl": gross,
            "net_pnl": net, "r_net": r_net}


def _intervals(s: Any) -> list[dict]:
    return [{"level": i.level, "low": i.low, "high": i.high} for i in s.intervals]


def _group_stats(rows: Sequence[dict], **kw) -> dict:
    rs = [r["replay"]["r_net"] for r in rows if r["replay"].get("outcome") == "filled"]
    s = summarize(rs, **kw)
    outcomes: dict[str, int] = {}
    for r in rows:
        outcomes[r["replay"]["outcome"]] = outcomes.get(r["replay"]["outcome"], 0) + 1
    return {"decisions": len(rows), "filled": s.n, "mean_r": s.mean, "win_rate": s.win_rate,
            "intervals": _intervals(s), "outcomes": dict(sorted(outcomes.items()))}


# value of one side for one candidate: an R (0 for no trade), or None when it is unknown
Side = Decimal | None
UNKNOWN = ("bars missing", "no flat-by exit")
NO_TIME = "no decision time"


def _r(rp: Mapping[str, Any]) -> Side:
    if rp.get("outcome") == "filled":
        return rp["r_net"]
    if rp.get("outcome") in UNKNOWN or rp.get("why") == NO_TIME:
        return None
    return Decimal(0)


def _paired(pairs: Mapping[tuple[date, str], tuple[Decimal, Decimal]], **kw) -> dict:
    keys = sorted(pairs)
    diff = summarize([pairs[k][0] - pairs[k][1] for k in keys], **kw)
    a = summarize([pairs[k][0] for k in keys], **kw)
    b = summarize([pairs[k][1] for k in keys], **kw)
    return {"candidates": len(keys), "agent_mean_r": a.mean, "b0_mean_r": b.mean,
            "mean_difference": diff.mean, "intervals": _intervals(diff)}


def as_traded(rows: Sequence[dict], entries: list[dict], cache: BarCache, limits: Limits,
              fees: FeeSchedule, basis: str = CLOSE, **kw) -> dict:
    """The agents vs B0 as each side would have traded (module docstring); `basis` prices
    B0's flat-by exits, as the rows' replays were priced."""
    b0 = b0_run(entries, cache, limits, fees, basis=basis)
    missing = {(d, s) for _tf, s, d in b0.missing}
    b0_r = {(t["day"], t["symbol"]): t["r_net"] for t in b0.trades}
    pairs: dict[tuple[date, str], tuple[Decimal, Decimal]] = {}
    seen: set[tuple[date, str]] = set()
    unknown = agent_trades = 0
    for r in rows:
        key = (r["day"], r["symbol"])
        if key in seen or key not in b0.evaluated or key in missing:
            continue
        seen.add(key)
        if r["action"] == "BUY" and r["kind"] in REPLAYED_AS_TRADED:
            mine = _r(r["replay"]) if r["plan"] is not None else None
        else:
            mine = Decimal(0)
        if mine is None:
            unknown += 1
            continue
        agent_trades += r["action"] == "BUY" and r["replay"].get("outcome") == "filled" \
            and r["kind"] in REPLAYED_AS_TRADED
        pairs[key] = (mine, b0_r.get(key, Decimal(0)))
    return {**_paired(pairs, **kw), "agent_trades": agent_trades,
            "b0_trades": sum(1 for k in pairs if k in b0_r), "not_known": unknown,
            "b0_assumed_gates": b0.assumed_gates, "missing": sorted(b0.missing)}


def same_ledger(rows: Sequence[dict], **kw) -> dict:
    """The agents' choice vs B0's rule over the same ledger at the same time, no limits."""
    pairs: dict[tuple[date, str], tuple[Decimal, Decimal]] = {}
    unknown = same = 0
    for r in rows:  # per decision: a run_id is decided once
        key = (r["day"], r["run_id"])
        if not r["has_record"] or (r["plan"] is None and r["rule_plan"] is None):
            continue  # neither side picked a plan: 0R both ways, nothing to compare
        if r["action"] == "BUY" and r["plan"] is None:
            unknown += 1
            continue
        mine = _r(r["replay"]) if r["action"] == "BUY" else Decimal(0)
        rule = _r(r["rule_replay"])
        if mine is None or rule is None:
            unknown += 1
            continue
        pairs[key] = (mine, rule)
        same += r["action"] == "BUY" and r["rule_plan"] is not None \
            and r["plan"].get("plan_id") == r["rule_plan"].get("plan_id")
    return {**_paired(pairs, **kw), "not_known": unknown, "buys_matching_rule": same}


def _replays(rows: Sequence[dict], cache: BarCache, limits: Limits, fees: FeeSchedule,
             basis: str) -> list[dict]:
    """The rows with their replay and their rule's replay, flat-by exits priced on `basis`."""
    out = []
    for r in rows:
        mine = replay(r["plan"], r["no_plan"], r["sent_at"], r["symbol"], r["day"], cache,
                      limits, fees, basis)
        rule = mine if r["action"] == "PASS" else replay(
            r["rule_plan"], r["rule_no_plan"], r["rule_sent_at"], r["symbol"], r["day"],
            cache, limits, fees, basis)
        out.append({**r, "replay": mine, "rule_replay": rule})
    return out


def _buy_vs_pass(rows: Sequence[dict], **kw) -> dict:
    buy_r = [r["replay"]["r_net"] for r in rows
             if r["action"] == "BUY" and r["replay"].get("outcome") == "filled"]
    pass_r = [r["replay"]["r_net"] for r in rows
              if r["action"] == "PASS" and r["replay"].get("outcome") == "filled"]
    d = difference(buy_r, pass_r, **kw)
    return {"buy_n": d.n, "pass_n": d.benchmark_n, "difference": d.mean,
            "intervals": _intervals(d)}


def sensitivity(rows: Sequence[dict], entries: list[dict], cache: BarCache, limits: Limits,
                fees: FeeSchedule, **kw) -> dict:
    """The sensitivity line (#363): the headline scores with every flat-by exit, the
    decisions' and B0's, at the flat-by bar's open. No decision uses it."""
    rows = _replays(rows, cache, limits, fees, OPEN)
    groups = {g: _group_stats([r for r in rows if r["group"] == g], **kw) for g in GROUPS}
    traded = as_traded(rows, entries, cache, limits, fees, basis=OPEN, **kw)
    ledger = same_ledger(rows, **kw)
    return {"groups": {g: {"filled": s["filled"], "mean_r": s["mean_r"]}
                       for g, s in groups.items()},
            "buy_vs_pass": _buy_vs_pass(rows, **kw)["difference"],
            "as_traded": traded["mean_difference"], "same_ledger": ledger["mean_difference"],
            "flatten_exits": sum(1 for r in rows if r["replay"].get("exited_at")
                                 == flat_by_time(r["day"], limits))}


# ---- B0's menu at the agents' decision time (#387): a separate check ------------------

def setup_kind(plan: Mapping[str, Any]) -> str:
    """ORB, VWAP, session_low, or other levels (the level's price_levels name)."""
    if plan.get("setup") == "orb":
        return "ORB"
    structure = str(plan.get("structure") or "")
    return "VWAP" if structure == "vwap" else structure if structure == "session_low" \
        else "other levels"


def menu_pick(row: Mapping[str, Any], record: Mapping[str, Any] | None, cache: BarCache,
              limits: Limits, fees: FeeSchedule) -> dict:
    """One PASS: B0's menu on the bars completed by the decision's time, its pick, and the
    pick replayed from the decision's end (module docstring)."""
    out: dict[str, Any] = {"run_id": row["run_id"], "day": row["day"],
                           "symbol": row["symbol"], "group": row["group"],
                           "at": row["menu_at"], "found": None, "plans": 0}
    if row["menu_at"] is None:
        return {**out, "replay": {"outcome": "no plan", "why": NO_TIME}}
    try:
        bars = cache.minute(row["symbol"], row["day"])
    except MissingBars as exc:
        return {**out, "replay": {"outcome": "bars missing",
                                  "missing": (exc.timeframe, exc.symbol, exc.day)}}
    plans, why = menu(row["symbol"], bars, row["menu_at"], limits)
    pick, why = choose(plans) if plans else (None, why)
    out["plans"] = len(plans)
    if pick is None:
        return {**out, "replay": {"outcome": "no plan", "why": why}}
    found = {"setup": pick["setup"], "structure": pick["structure"],
             "kind": setup_kind(pick), "entry": dec(pick["entry"]),
             "stop": dec(pick["stop"]), "target": dec(pick["target"]),
             "risk_per_share": dec(pick["risk_per_share"]),
             "multiple": dec(pick["reward_to_risk"])}
    return {**out, "found": found,
            "asked": asked(record, pick["setup"], pick["structure"],
                           pre_ai=row["group"] == PRE_AI),
            "replay": replay(pick, None, row["menu_sent_at"], row["symbol"], row["day"],
                             cache, limits, fees)}


def _menu_summary(items: Sequence[dict], **kw) -> dict:
    found = [i for i in items if i["found"] is not None]
    stats = _group_stats(found, **kw)
    counts: dict[str, int] = {}
    for i in found:
        counts[i["asked"]] = counts.get(i["asked"], 0) + 1
    return {"passes": len(items),
            "by_group": {g: sum(1 for i in items if i["group"] == g)
                         for g in dict.fromkeys(i["group"] for i in items)},
            "with_b0_plan": len(found),
            "not_known": sum(1 for i in items if i["replay"]["outcome"] in UNKNOWN
                             or i["replay"].get("why") == NO_TIME),
            "group_stats": {g: {k: v for k, v in _group_stats(
                [i for i in found if i["group"] == g], **kw).items()
                if k in ("decisions", "filled", "mean_r")}
                for g in dict.fromkeys(i["group"] for i in items)},
            **{k: stats[k] for k in ("filled", "mean_r", "win_rate", "intervals",
                                     "outcomes")},
            "by_setup": {k: _group_stats([i for i in found if i["found"]["kind"] == k], **kw)
                         for k in SETUP_KINDS},
            "asked": dict(sorted(counts.items())),
            "too_small": stats["filled"] < MIN_SAMPLE}


def menu_check(rows: Sequence[dict], records: Mapping[str, dict], cache: BarCache,
               limits: Limits, fees: FeeSchedule, **kw) -> dict:
    """B0's menu at the decision time for each PASS the tools settled (module docstring):
    the no-plan PASSes (after or before the AI) and the every-plan-extended ones apart."""
    items = [menu_pick(r, records.get(r["run_id"]), cache, limits, fees)
             for r in rows if r["group"] in MENU_CHECKED]
    return {"no_plan": _menu_summary([i for i in items if i["group"] in NO_PLANS], **kw),
            "extended": _menu_summary([i for i in items if i["group"] == EXTENDED], **kw),
            "min_sample": MIN_SAMPLE, "rows": items,
            "missing": sorted({i["replay"]["missing"] for i in items
                               if i["replay"]["outcome"] == "bars missing"})}


def report(entries: list[dict], records: Mapping[str, dict], cache: BarCache,
           limits: Limits, fees: FeeSchedule, **kw) -> dict:
    rows = _replays(decisions(entries, records), cache, limits, fees, CLOSE)
    groups = {g: _group_stats([r for r in rows if r["group"] == g], **kw) for g in GROUPS}
    kinds = {k: _group_stats([r for r in rows if r["action"] == "BUY" and r["kind"] == k],
                             **kw)
             for k in sorted({r["kind"] for r in rows if r["action"] == "BUY"})}
    own_missing = sorted({rp["missing"] for r in rows for rp in (r["replay"], r["rule_replay"])
                          if rp.get("outcome") == "bars missing"})
    traded = as_traded(rows, entries, cache, limits, fees, **kw)
    check = menu_check(rows, records, cache, limits, fees, **kw)
    decided = [r for r in rows if r["decision"]]
    return {"decisions": len(decided), "pre_ai": len(rows) - len(decided),
            "without_record": sum(1 for r in decided if not r["has_record"]),
            "off_multiple": sum(1 for r in rows if r["off_multiple"]),
            "groups": groups, "buy_by_fate": kinds,
            "buy_vs_pass": _buy_vs_pass(rows, **kw),
            "as_traded": traded, "same_ledger": same_ledger(rows, **kw),
            "flat_by_open": sensitivity(rows, entries, cache, limits, fees, **kw),
            "rows": [{k: v for k, v in r.items() if k not in ("plan", "rule_plan")}
                     for r in rows],
            "menu_check": check,
            "decisions_missing": own_missing, "b0_missing": traded["missing"],
            "menu_missing": check["missing"],
            "missing": sorted(set(own_missing) | set(traded["missing"])
                              | set(check["missing"]))}


def _c(v: object) -> str:
    return "-" if v is None else str(v)


def _ci(intervals: Sequence[Mapping]) -> str:
    return "; ".join(f"{int(Decimal(str(i['level'])) * 100)}% [{i['low']}, {i['high']}]"
                     for i in intervals) or "-"


def render(rep: Mapping[str, Any]) -> str:
    lines = [f"PASS scoring: {rep['decisions']} decisions ({rep['without_record']} without a "
             "record), each decision's plan replayed on 1-minute bars (B0's fill rules, "
             "sent at the decision's end, filled at the allowance)."
             + (f" Also {rep['pre_ai']} PASSes the plan gate decided before the AI (#297): "
                "not decisions, shown as their own group." if rep["pre_ai"] else ""), ""]
    if rep["missing"]:
        lines += [f"Bar files missing from the cache: {len(rep['decisions_missing'])} for the "
                  f"decisions' plans (those are not replayed), {len(rep['b0_missing'])} for "
                  f"B0, {len(rep['menu_missing'])} for B0's menu at the decision time. Fetch "
                  "with python -m evals.bars --journal <copy> --decisions --baseline --fetch "
                  "(after Ivan's rule 6 approval, #362):"]
        lines += [f"  {tf} {sym} {day}" for tf, sym, day in rep["missing"]]
        lines.append("")
    if rep["off_multiple"]:
        lines += [f"{rep['off_multiple']} replayed plans were not at their suggested "
                  "multiple: replayed as recorded.", ""]
    lines.append(f"{'Group (mean R over filled plans)':<37}  rows  filled  mean R    win rate  "
                 "intervals")
    for name, g in rep["groups"].items():
        lines.append(f"  {name:<35}{g['decisions']:>6}{g['filled']:>8}  {_c(g['mean_r']):<9} "
                     f"{_c(g['win_rate']):<9} {_ci(g['intervals'])}")
    lines.append("")
    for name, g in rep["groups"].items():
        if g["decisions"]:
            lines.append(f"  {name}: " + ", ".join(f"{k} {v}" for k, v in
                                                   g["outcomes"].items()))
    bp = rep["buy_vs_pass"]
    lines += ["", f"BUY - PASS mean R: {_c(bp['difference'])} (BUY n {bp['buy_n']}, PASS n "
              f"{bp['pass_n']}; {_ci(bp['intervals'])}). A positive difference: the "
              "agents' BUYs did better than the plans they passed on.", "",
              "BUYs by what became of them:"]
    for kind, g in rep["buy_by_fate"].items():
        lines.append(f"  {kind}: {g['decisions']} decisions, {g['filled']} filled, mean R "
                     f"{_c(g['mean_r'])}")
    t, s = rep["as_traded"], rep["same_ledger"]
    lines += ["", f"The agents vs B0 as traded, on the same {t['candidates']} candidates (0R "
              f"for no trade, each side under its own limits): agents mean R "
              f"{_c(t['agent_mean_r'])} ({t['agent_trades']} trades), B0 "
              f"{_c(t['b0_mean_r'])} ({t['b0_trades']} trades); per-candidate difference "
              f"{_c(t['mean_difference'])} ({_ci(t['intervals'])}). B0 assumed the event gate "
              f"CLEAR {t['b0_assumed_gates']} times; {t['not_known']} candidates left out "
              "(the agents' side unknown).",
              "The agents' choice vs B0's rule over the same ledgers, same time, no limits, "
              f"on the {s['candidates']} decisions where either picked a plan: agents "
              f"{_c(s['agent_mean_r'])}, rule "
              f"{_c(s['b0_mean_r'])}; difference {_c(s['mean_difference'])} "
              f"({_ci(s['intervals'])}). Of their BUYs, {s['buys_matching_rule']} chose the "
              f"rule's own plan; {s['not_known']} decisions left out (a side unknown).", ""]
    fo = rep["flat_by_open"]
    lines += ["Sensitivity (#363, not used by any decision): every exit on the flat-by bar "
              f"(the decisions' replays had {fo['flatten_exits']}; B0's and the rule's too) at "
              "its open instead of its close: "
              + ", ".join(f"{g} mean R {_c(s['mean_r'])}" for g, s in fo["groups"].items())
              + f"; BUY - PASS {_c(fo['buy_vs_pass'])}; agents - B0 as traded "
              f"{_c(fo['as_traded'])}, same ledger {_c(fo['same_ledger'])}.", ""]
    lines += render_menu_check(rep["menu_check"])
    lines += ["", "Replayed plans (day, symbol, group, plan, outcome, R):"]
    for r in rep["rows"]:
        rp = r["replay"]
        what = rp.get("why") or rp.get("exit_reason") or ""
        lines.append(f"  {r['day']} {r['symbol']:<6} {r['kind']:<33} "
                     f"{_c(rp.get('plan_id')):<7} {rp['outcome']:<14} "
                     f"{_c(rp.get('r_net')):<8} {what}"[:160].rstrip())
    return "\n".join(lines) + "\n"


def _menu_lines(name: str, m: Mapping[str, Any], min_sample: int) -> list[str]:
    groups = ", ".join(f"{g} {n}" for g, n in m["by_group"].items()) or "none"
    lines = [f"  {name}: {m['passes']} ({groups}). B0's menu found a plan in "
             f"{m['with_b0_plan']}; {m['not_known']} not known (bars missing, no flat-by "
             f"exit or no decision time). Filled {m['filled']}, mean R {_c(m['mean_r'])}, "
             f"win rate {_c(m['win_rate'])}, {_ci(m['intervals'])}."]
    if len(m["group_stats"]) > 1:
        lines.append("    by group: " + "; ".join(
            f"{g} {s['decisions']} plans (filled {s['filled']}, mean R {_c(s['mean_r'])})"
            for g, s in m["group_stats"].items()))
    if m["with_b0_plan"]:
        lines.append("    outcomes: " + ", ".join(f"{k} {v}" for k, v in
                                                  m["outcomes"].items()))
        lines.append("    by setup: " + "; ".join(
            f"{k} {g['decisions']} (filled {g['filled']}, mean R {_c(g['mean_r'])})"
            for k, g in m["by_setup"].items()))
        lines.append("    plan_exit asked for B0's setup: " + ", ".join(
            f"{k} {v}" for k, v in m["asked"].items()))
    if m["passes"] and m["too_small"]:
        lines.append(f"    Too small to conclude anything: {m['filled']} filled plans, "
                     f"fewer than {min_sample}.")
    return lines


def render_menu_check(mc: Mapping[str, Any]) -> list[str]:
    """The separate check of B0's menu at the decision time (#387)."""
    lines = ["B0's menu at the agents' decision time (#387, a separate check: the agents "
             "never saw these plans, so they are in no group above, nor in BUY - PASS, as "
             "traded or same ledger). Each PASS the tools settled, B0's menu on the bars "
             "completed by the decision's time, its pick replayed from the decision's end:"]
    lines += _menu_lines("No-plan PASSes", mc["no_plan"], mc["min_sample"])
    lines += _menu_lines("Every-plan-extended PASSes", mc["extended"], mc["min_sample"])
    if any(i["group"] == PRE_AI for i in mc["rows"]):
        lines.append("  A pre-AI PASS is checked at the plan gate's time, sent with no "
                     "analyst or debate latency, and the gate already asked plan_exit for the "
                     "whole menu: a plan found there measures the live feed against the "
                     "cached bars, not the AI.")
    if any(i["found"] is not None and i["asked"] == "unknown" for i in mc["rows"]):
        lines.append("  \"unknown\": the record is from before #386, so no plan_exit attempt is "
                     "recorded (the technical report's text is not read).")
    lines.append("  Per PASS (day, symbol, group, B0's plan: setup entry stop risk/share "
                 "x multiple, asked, outcome, R):")
    for i in mc["rows"]:
        f, rp = i["found"], i["replay"]
        plan = (f"{f['setup']}/{f['structure']} {f['entry']} {f['stop']} "
                f"{f['risk_per_share']} x{f['multiple']} asked {i['asked']}"
                if f else f"none ({rp.get('why') or rp['outcome']})")
        tail = f" {rp['outcome']} {_c(rp.get('r_net'))} {rp.get('exit_reason') or ''}" \
            if f else (" bars missing" if rp["outcome"] == "bars missing" else "")
        lines.append(f"    {i['day']} {i['symbol']:<6} {i['group'][6:]:<28} {plan}"
                     f"{tail}".rstrip())
    return lines


def main(argv: list[str] | None = None) -> int:
    """Exit codes: 0 done, 2 bad input, 3 done but bars were missing from the cache."""
    p = argparse.ArgumentParser(prog="python -m evals.passes",
                                description="Every plan the agents considered, replayed on "
                                            "1-minute bars, from a journal copy.")
    p.add_argument("--journal", type=Path, required=True,
                   help="a COPY of decisions.jsonl (never the live journal/)")
    p.add_argument("--records", type=Path, default=None)
    p.add_argument("--config", type=Path, default=None, help="evals config (fee rates)")
    p.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    p.add_argument("--feed", choices=("sip", "iex"), default="sip")
    p.add_argument("--json", type=Path, default=None)
    args = p.parse_args(argv)
    try:
        limits = load_limits()
    except (OSError, ValueError) as exc:
        print(f"evals.passes: the limits cannot be read ({type(exc).__name__})",
              file=sys.stderr)
        return 2
    if limits.trading_enabled is not True or limits.paper is not True:
        print("evals.passes: the limits say trading_enabled is not true (or config/STOP is "
              "set) or paper is not true: B0's risk_check would refuse every candidate. Run "
              "it where the limits allow paper trading.", file=sys.stderr)
        return 2
    try:
        fees, _ = load_fees(args.config)
        source = load(args.journal, args.records)
        rep = report(source.entries, source.records, BarCache(args.cache, args.feed),
                     limits, fees)
        if args.json:
            write_text(args.json, to_json(rep))
    except EvalsError as exc:
        print(f"evals.passes: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(render(rep))
    return 3 if rep["missing"] else 0


if __name__ == "__main__":
    sys.exit(main())
