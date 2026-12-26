"""The funnel (#334's addition, Phase 6 PR 8): scanned -> candidates -> decisions -> BUY ->
sent -> filled -> closed, with the reasons lost at each step.

    python -m evals.funnel --journal <copy of decisions.jsonl> [--records <copy>]
        [--json <file>]

Reads a journal copy and its decision records only (no bars, no request). Counted:
  - scanned: every ok run_day_scan inside the day's entry window (a 09:40 pre-scan is
    outside it); the symbols each one checked (rejected + candidates) and why the rejected
    ones failed: rejected_by_reason (a symbol can fail several filters) and only_failure
    (the symbols that failed that filter alone). Failed scans are counted apart;
  - candidates: each (day, symbol) any of those scans named. Those never decided: no plan
    before the AI (a PASS the plan gate decided, `pre_ai: true`, #297: not a decision under
    rule 6), skipped (a `skipped` entry, split by its kind: the SEC reporting check, #170,
    which writes no `skip`; the event gate, #230, `skip: "event_gate"`, by its `gate_scope`:
    the symbol's own events, or the day's calendar that could prove no symbol clear), on a
    day the decision or token cap bound, or not reached (the per-cycle limit, the ranking,
    the entry window's end);
  - decisions: each run_id the agents journaled (a PASS, a no_order, an approval, a
    refusal), BUY or PASS by the Trader's action in its record (the journal's status
    without one). PASS reasons by the plan ledger first (evals.classify, #387): no plan
    (tools) when the technical run finished with an empty ledger, whatever the code; every
    plan extended (tools) when no plan's labels say extended false (trader.md's mandatory
    PASS); else the Trader's forced_pass code (fatal_bear, analyst_failed, ...), else a
    chosen PASS with a plan to buy (or without a record);
  - BUY -> sent: a BUY is sent when its order has a `submitting` entry. Not sent: no order
    (by stage; "price moved" and the one-position limit apart), declined, refused by
    auto_paper, timed out (a run_day_approval_timeout entry for the run), refused at the
    re-check, changed after approval, the journal unavailable at the approval, refused at
    send (the order's "expired" event "not sent: ..." from pipeline.send), expired unsent
    (the journal's expire_unsent), approved and never sent;
  - sent -> filled -> closed: from the order lifecycle (evals.trades' ledger): a filled
    quantity above 0, then a `closed` entry; no fill (released or expired), still pending
    as of the copy, and still open apart.
"Price moved" refusals (at sizing, or at the re-check) are quantified from the refusal's own
text, which the pipeline writes as "ask A is above entry E + slippage allowance S": the move
A - E in dollars and in R (over the chosen plan's risk per share in the record), A - (E + S)
past the allowance, and how long the decision took: the plan's as_of to the refusal (the
re-check's own time, recheck_at, for a refusal at the re-check).
The one-position limit's blocks: each BUY risk_check refused with "already N open
position(s)", at sizing, at the re-check or at send, and the candidates of the days that had
one. Model text is never
read: the reasons are the tools' and the pipeline's.
"""
from __future__ import annotations

import argparse
import re
import statistics
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

from evals.barcache import NY, session
from evals.classify import CHOSEN, EXTENDED, NO_PLAN, is_pre_ai, pass_group, technical_ok
from evals.costs import load_fees
from evals.source import EvalsError, aware, dec, load, to_json, write_text
from evals.trades import Ledger, build
from tools.config import Limits, load_limits
from tools.market_calendar import CalendarError, day_times

DECISIONS = frozenset({"pass", "no_order", "approved_not_sent", "declined",
                       "refused_after_approval", "changed_after_approval",
                       "journal_locked", "journal_error"})
TIMEOUT = "run_day_approval_timeout"
# "decision cap reached (10 today)", "token cap reached (...)", run_day's own
# "token cap: N tokens left, fewer than one call needs" and the budget's "token cap: N more
# would pass ..." (pipeline/run_day.py _stop_reason, pipeline/budget.py)
CAP_REASONS = ("decision cap reached", "token cap")
MOVED = re.compile(r"price moved: ask (\d+(?:\.\d+)?) is above entry (\d+(?:\.\d+)?) \+ "
                   r"slippage allowance (\d+(?:\.\d+)?)")
ONE_POSITION = re.compile(r"already \d+ open position\(s\)")  # tools/risk_check.py
PLACES = Decimal("0.0001")
SECOND = Decimal("0.1")


def q(v: Decimal | None, places: Decimal = PLACES) -> Decimal | None:
    return None if v is None else v.quantize(places, ROUND_HALF_EVEN)


def ny_day(value: object) -> date | None:
    when = aware(value)
    return when.astimezone(NY).date() if when else None


def in_window(when: datetime, limits: Limits) -> bool:
    local = when.astimezone(NY)
    if session(local.date()) is None:
        return False
    try:
        start, end, _flat = day_times(local.date(), limits)
    except CalendarError:
        return False
    return start <= local.time() < end


# ---- scanned and candidates ----------------------------------------------------------

def scans(entries: Iterable[dict], limits: Limits) -> dict:
    checked = rejected = failed = 0
    by_reason: Counter = Counter()
    only: Counter = Counter()
    cands: set[tuple[date, str]] = set()
    named = cycles = no_reasons = 0
    for e in entries:
        if e.get("status") != "run_day_scan":
            continue
        when = aware(e.get("at"))
        if when is None or not in_window(when, limits):
            continue
        if e.get("ok") is False:
            failed += 1
            continue
        cycles += 1
        syms = [c.strip().upper() for c in e.get("candidates") or []
                if isinstance(c, str) and c.strip()]
        n_rej = e.get("rejected") if isinstance(e.get("rejected"), int) else 0
        rejected += n_rej
        checked += n_rej + len(syms)
        named += len(syms)
        if n_rej and not isinstance(e.get("rejected_by_reason"), Mapping):
            no_reasons += n_rej  # scans from before #212 carry no reasons
        for src, into in (("rejected_by_reason", by_reason), ("only_failure", only)):
            if isinstance(e.get(src), Mapping):
                into.update({str(k): v for k, v in e[src].items() if isinstance(v, int)})
        cands |= {(when.astimezone(NY).date(), s) for s in syms}
    return {"scans": cycles, "failed_scans": failed, "symbols_checked": checked,
            "rejected": rejected, "rejected_without_reasons": no_reasons,
            "rejected_by_reason": dict(by_reason.most_common()),
            "only_failure": dict(only.most_common()), "candidate_mentions": named,
            "candidates": cands}


# ---- decisions -----------------------------------------------------------------------

def _plans(record: Mapping | None) -> list[Mapping]:
    plans = record.get("exit_plans") if isinstance(record, Mapping) else None
    return [p for p in plans if isinstance(p, Mapping)] if isinstance(plans, list) else []


def moved(reason: object) -> dict | None:
    """(ask, entry, allowance) from a price-moved refusal's text, or None."""
    m = MOVED.search(str(reason or ""))
    if m is None:
        return None
    ask, entry, allowance = (Decimal(x) for x in m.groups())
    return {"ask": ask, "entry": entry, "allowance": allowance}


def when(e: Mapping, records: Mapping[str, dict] | None = None) -> datetime | None:
    """An entry's time: its checked_at; when the clock failed (decide.py writes None), a
    journal_locked/journal_error's proposal_checked_at, then the decision record's
    checked_at; an order event's `at`."""
    rec = (records or {}).get(e.get("run_id")) if isinstance(e.get("run_id"), str) else None
    return (aware(e.get("checked_at")) or aware(e.get("proposal_checked_at"))
            or aware(e.get("at"))
            or (aware(rec.get("checked_at")) if isinstance(rec, Mapping) else None))


def send_refusals(entries: Iterable[dict]) -> dict[str, dict]:
    """client_order_id -> the "expired" event of an order refused before it was sent:
    pipeline.send's "not sent: ..." or the journal's "plan expired before the order was
    sent" (filled_qty 0)."""
    out = {}
    for e in entries:
        why = str(e.get("reason") or "")
        if e.get("status") == "expired" and isinstance(e.get("client_order_id"), str) \
                and (why.startswith("not sent: ") or why.startswith("plan expired before")):
            out.setdefault(e["client_order_id"], e)
    return out


def _by_run(entries: Sequence[dict], records: Mapping[str, dict]) -> dict[str, list[dict]]:
    by_run: dict[str, list[dict]] = {}
    for e in entries:
        if e.get("status") in DECISIONS and isinstance(e.get("run_id"), str) \
                and when(e, records) is not None:
            by_run.setdefault(e["run_id"], []).append(e)
    return by_run


def pre_ai(entries: Sequence[dict], records: Mapping[str, dict]) -> set[tuple[date, str]]:
    """(day, symbol) of each PASS the plan gate decided before the AI (#297): not
    decisions."""
    out = set()
    for rid, es in _by_run(entries, records).items():
        if is_pre_ai(es, records.get(rid)):
            first = min(es, key=lambda e: when(e, records))
            out.add((when(first, records).astimezone(NY).date(),
                     str(first.get("symbol") or "").strip().upper()))
    return out


def pass_why(record: Mapping | None, code: object) -> str:
    """A PASS's reason (module docstring), by the ledger first (evals.classify)."""
    group = pass_group(record, code, pre_ai=False)
    if group == NO_PLAN:
        return "no plan (tools)"
    if group == EXTENDED:
        return "every plan extended (tools)"
    if group == CHOSEN:
        if not isinstance(record, Mapping):
            return "chosen PASS (no record)"
        return "chosen PASS with a plan to buy" if technical_ok(record) is True \
            else "chosen PASS (no finished technical run recorded)"
    return f"forced: {code}"


def decisions(entries: Sequence[dict], records: Mapping[str, dict]) -> list[dict]:
    """One row per decision; a pre-AI PASS (#297) is not one."""
    by_run = {rid: es for rid, es in _by_run(entries, records).items()
              if not is_pre_ai(es, records.get(rid))}
    timeouts = {e.get("run_id") for e in entries if e.get("status") == TIMEOUT}
    submitted = {e.get("client_order_id") for e in entries if e.get("status") == "submitting"}
    refused_at_send = send_refusals(entries)
    rows = []
    for rid, es in by_run.items():
        first = min(es, key=lambda e: when(e, records))
        rec = records.get(rid)
        trader = rec.get("trader") if isinstance(rec, Mapping) else None
        trader = trader if isinstance(trader, Mapping) else {}
        action = trader.get("action")
        if action not in ("BUY", "PASS"):
            action = "PASS" if any(e["status"] == "pass" for e in es) else "BUY"
        code = trader.get("forced_pass") or next(
            (e.get("forced_pass") for e in es if e.get("forced_pass")), None)
        by = {e["status"]: e for e in es}
        row: dict[str, Any] = {
            "run_id": rid, "day": when(first, records).astimezone(NY).date(),
            "symbol": str(first.get("symbol") or "").strip().upper(), "action": action,
            "has_record": rec is not None}
        if action == "PASS":
            row["why"] = pass_why(rec, code)
        else:
            sent = any(e.get("client_order_id") in submitted for e in es
                       if e.get("client_order_id"))
            row["sent"] = sent
            row["why"], row["refusal"] = (None, None) if sent else not_sent(
                by, rid in timeouts, refused_at_send)
            plan_id = trader.get("plan_id") or first.get("plan_id")
            plan = next((p for p in _plans(rec) if p.get("plan_id") == plan_id), None)
            row["plan_as_of"] = aware(plan.get("as_of")) if plan else None
            row["risk_per_share"] = dec(plan.get("risk_per_share")) if plan else None
        rows.append(row)
    return sorted(rows, key=lambda r: (r["day"], r["run_id"]))


def refusal_why(where: str, why: str, stage: object = None) -> str:
    """The reason label of a refusal's text: price moved and the one-position limit apart."""
    if "price moved" in why:
        return f"{where}: price moved"
    if ONE_POSITION.search(why):
        # risk_check's reasons are joined with "; " (no_order, the re-check, send)
        return f"{where}: the one-position limit" + ("" if "; " not in why
                                                       else " (and other reasons)")
    head = f"{where} ({stage})" if stage else where
    return f"{head}: {why[:60]}" if why else head


def not_sent(by: Mapping[str, dict], timed_out: bool,
             refused_at_send: Mapping[str, dict] | None = None) -> tuple[str, dict | None]:
    """(why a BUY was not sent, the refusing entry)."""
    for status, where in (("refused_after_approval", "refused at the re-check"),
                          ("no_order", "no order")):
        e = by.get(status)
        if e is not None:
            return refusal_why(where, str(e.get("reason") or ""),
                               e.get("stage") or "unknown stage"), e
    if "changed_after_approval" in by:
        return "changed after approval", by["changed_after_approval"]
    for status in ("journal_locked", "journal_error"):
        if status in by:
            return f"the journal unavailable at the approval ({status})", by[status]
    if "approved_not_sent" in by:
        cid = by["approved_not_sent"].get("client_order_id")
        ev = (refused_at_send or {}).get(cid) if isinstance(cid, str) else None
        if ev is not None:
            why = str(ev.get("reason") or "")
            if why.startswith("not sent: "):
                return refusal_why("refused at send", why.removeprefix("not sent: ")), ev
            return f"expired unsent: {why}", ev  # the journal's expire_unsent
        return "approved, never sent", by["approved_not_sent"]
    if "declined" in by:
        e = by["declined"]
        return ("timed out" if timed_out else "refused by auto_paper"
                if e.get("approval_mode") == "auto_paper" else "declined"), e
    return "unknown", None


# ---- price moved and the one-position limit ------------------------------------------

def price_moved(rows: Sequence[dict]) -> dict:
    events = []
    for r in rows:
        e = r.get("refusal")
        if r["action"] != "BUY" or e is None or "price moved" not in str(r.get("why")):
            continue
        m = moved(e.get("reason"))
        # at the re-check, the entry's checked_at is the proposal's: the re-check's own time
        # is recheck_at (pipeline/order_flow.py approve)
        at = aware(e.get("recheck_at")) or when(e)
        took = (at - r["plan_as_of"]).total_seconds() if at and r.get("plan_as_of") else None
        move = m["ask"] - m["entry"] if m else None
        risk = r.get("risk_per_share")
        events.append({"day": r["day"], "symbol": r["symbol"], "where": r["why"],
                       "ask": m["ask"] if m else None, "entry": m["entry"] if m else None,
                       "allowance": m["allowance"] if m else None,
                       "move": move, "past_allowance": move - m["allowance"] if m else None,
                       "move_r": q(move / risk) if move is not None and risk else None,
                       "decision_s": int(took) if took is not None else None})

    def med(key: str, places: Decimal = PLACES) -> Decimal | None:
        vals = [Decimal(str(x[key])) for x in events if x[key] is not None]
        return q(Decimal(str(statistics.median(vals))), places) if vals else None

    def avg(key: str, places: Decimal = PLACES) -> Decimal | None:
        vals = [Decimal(str(x[key])) for x in events if x[key] is not None]
        return q(sum(vals, Decimal(0)) / len(vals), places) if vals else None
    buys = sum(1 for r in rows if r["action"] == "BUY")
    return {"count": len(events), "buys": buys,
            "share_of_buys": q(Decimal(len(events)) / buys) if buys else None,
            "move_mean": avg("move"), "move_median": med("move"),
            "move_r_mean": avg("move_r"), "move_r_median": med("move_r"),
            "past_allowance_median": med("past_allowance"),
            "decision_s_mean": avg("decision_s", SECOND),
            "decision_s_median": med("decision_s", SECOND),
            "unparsed": sum(1 for x in events if x["ask"] is None), "events": events}


def one_position(rows: Sequence[dict], cands: set[tuple[date, str]]) -> dict:
    blocked = [r for r in rows if r["action"] == "BUY"
               and "one-position limit" in str(r.get("why"))]
    days = sorted({r["day"] for r in blocked})
    buys = sum(1 for r in rows if r["action"] == "BUY")
    return {"count": len(blocked), "buys": buys,
            "share_of_buys": q(Decimal(len(blocked)) / buys) if buys else None,
            "days": days, "candidates_those_days": sum(1 for d, _ in cands if d in days),
            "blocked": [{"day": r["day"], "symbol": r["symbol"], "where": r["why"]}
                        for r in blocked]}


# ---- the funnel ----------------------------------------------------------------------

def skip_kind(e: Mapping) -> str:
    """Why a `skipped` entry skipped its symbol: the SEC reporting check (#170, no `skip`
    field) or the event gate (#230), by its gate_scope."""
    kind = e.get("skip")
    if kind in (None, ""):
        return "skipped: SEC reporting check (#170)"
    if kind == "event_gate":
        scope = e.get("gate_scope")
        return ("skipped: event gate, the day's calendar (#230)" if scope == "calendar"
                else "skipped: event gate, the symbol (#230)" if scope == "symbol"
                else f"skipped: event gate, {scope or 'no scope'} (#230)")
    return f"skipped: {kind}"


def day_reasons(entries: Iterable[dict]) -> tuple[set[date], dict[tuple[date, str], str]]:
    """(days the decision or token cap bound, (day, symbol) skipped -> why)."""
    capped: set[date] = set()
    skipped: dict[tuple[date, str], str] = {}
    for e in entries:
        status, reason = e.get("status"), str(e.get("reason") or "")
        if status in ("run_day_cap", "run_day_end") and any(c in reason for c in CAP_REASONS):
            d = ny_day(e.get("at"))
            if d:
                capped.add(d)
        elif status == "skipped" and isinstance(e.get("symbol"), str):
            d = ny_day(e.get("checked_at")) or ny_day(e.get("at"))
            if d:
                skipped.setdefault((d, e["symbol"].strip().upper()), skip_kind(e))
    return capped, skipped


def report(entries: list[dict], records: Mapping[str, dict], ledger: Ledger,
           limits: Limits) -> dict:
    sc = scans(entries, limits)
    rows = decisions(entries, records)
    cands = sc.pop("candidates")
    capped, skipped = day_reasons(entries)
    decided = {(r["day"], r["symbol"]) for r in rows}
    undecided = cands - decided
    before_ai = pre_ai(entries, records)
    lost_cands = Counter("no plan before the AI (#297, not decisions)" if k in before_ai
                         else skipped[k] if k in skipped else
                         "the decision or token cap bound that day" if k[0] in capped else
                         "not reached (per-cycle limit, ranking, end of window)"
                         for k in undecided)
    buys = [r for r in rows if r["action"] == "BUY"]
    sent_ids = {r["run_id"] for r in buys if r["sent"]}
    orders = [o for o in ledger.closed + ledger.open + ledger.unfilled
              if o.get("run_id") in sent_ids]
    filled = [o for o in orders if (o.get("filled_qty") or 0) > 0]
    closed = [o for o in ledger.closed if o.get("run_id") in sent_ids]
    pending = [o for o in ledger.open if o.get("run_id") in sent_ids
               and not (o.get("filled_qty") or 0) > 0]
    no_fill = len(orders) - len(filled) - len(pending)
    steps = [
        {"step": "scanned (symbol checks)", "n": sc["symbols_checked"],
         "lost": sc["rejected_by_reason"]},
        {"step": "candidates (day, symbol)", "n": len(cands), "lost": dict(lost_cands)},
        {"step": "decisions", "n": len(rows),
         "lost": dict(Counter(r["why"] for r in rows if r["action"] == "PASS"))},
        {"step": "BUY", "n": len(buys),
         "lost": dict(Counter(r["why"] for r in buys if not r["sent"]))},
        {"step": "sent", "n": len(sent_ids),
         "lost": {k: v for k, v in (("no fill (released or expired)", no_fill),
                                    ("pending as of the copy", len(pending))) if v}},
        {"step": "filled", "n": len(filled),
         "lost": {"still open": len(filled) - len(closed)} if len(filled) > len(closed)
         else {}},
        {"step": "closed", "n": len(closed), "lost": {}},
    ]
    return {"scans": sc, "steps": steps, "decided_not_scanned": len(decided - cands),
            "price_moved": price_moved(rows), "one_position": one_position(rows, cands),
            "rows": rows}


def _c(v: object) -> str:
    return "-" if v is None else str(v)


def render(rep: Mapping[str, Any]) -> str:
    sc = rep["scans"]
    lines = [f"The funnel over {sc['scans']} cycle scans in the entry window "
             f"({sc['failed_scans']} failed scans apart).", ""]
    for s in rep["steps"]:
        lines.append(f"  {s['step']:<26}{s['n']:>8}")
        for why, n in s["lost"].items():
            lines.append(f"      lost: {n:>6}  {why}"[:150])
    lines += ["", "Scan filters, the symbols that failed that filter alone: "
              + (", ".join(f"{k} {v}" for k, v in sc["only_failure"].items()) or "-")]
    if sc["rejected_without_reasons"]:
        lines.append(f"Rejected symbols whose scan recorded no reasons (before #212): "
                     f"{sc['rejected_without_reasons']}; the scanned step's reasons leave "
                     f"them out.")
    if rep["decided_not_scanned"]:
        lines.append(f"Decisions on a symbol no in-window scan named: "
                     f"{rep['decided_not_scanned']}.")
    pm = rep["price_moved"]
    lines += ["", f"\"Price moved\" refusals: {pm['count']} of {pm['buys']} BUYs (share "
              f"{_c(pm['share_of_buys'])}). The ask above the plan's entry: mean "
              f"{_c(pm['move_mean'])}, median {_c(pm['move_median'])} a share; in R mean "
              f"{_c(pm['move_r_mean'])}, median {_c(pm['move_r_median'])}; past the "
              f"allowance, median {_c(pm['past_allowance_median'])}. Plan to refusal: mean "
              f"{_c(pm['decision_s_mean'])} s, median {_c(pm['decision_s_median'])} s."]
    for x in pm["events"]:
        lines.append(f"  {x['day']} {x['symbol']:<6} ask {_c(x['ask'])} entry "
                     f"{_c(x['entry'])} allowance {_c(x['allowance'])}: +{_c(x['move'])} "
                     f"({_c(x['move_r'])}R), {_c(x['decision_s'])} s, {x['where']}")
    if pm["unparsed"]:
        lines.append(f"  {pm['unparsed']} refusal texts could not be read for the numbers.")
    op = rep["one_position"]
    lines += ["", f"The one-position limit blocked {op['count']} of {op['buys']} BUYs (share "
              f"{_c(op['share_of_buys'])}), on {len(op['days'])} "
              f"day{'' if len(op['days']) == 1 else 's'} with "
              f"{op['candidates_those_days']} candidates between them."]
    for b in op["blocked"]:
        lines.append(f"  {b['day']} {b['symbol']}: {b['where']}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Exit codes: 0 done, 2 bad input."""
    p = argparse.ArgumentParser(prog="python -m evals.funnel",
                                description="The funnel from a journal copy.")
    p.add_argument("--journal", type=Path, required=True,
                   help="a COPY of decisions.jsonl (never the live journal/)")
    p.add_argument("--records", type=Path, default=None)
    p.add_argument("--config", type=Path, default=None, help="evals config (fee rates)")
    p.add_argument("--json", type=Path, default=None)
    args = p.parse_args(argv)
    try:
        limits = load_limits()
    except (OSError, ValueError) as exc:
        print(f"evals.funnel: the limits cannot be read ({type(exc).__name__})",
              file=sys.stderr)
        return 2
    try:
        fees, _ = load_fees(args.config)
        source = load(args.journal, args.records)
        rep = report(source.entries, source.records, build(source, fees), limits)
        if args.json:
            write_text(args.json, to_json(rep))
    except EvalsError as exc:
        print(f"evals.funnel: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(render(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
