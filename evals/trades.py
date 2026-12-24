"""The trade ledger (#334 section 1, Phase 6 PR 1): one row per closed paper trade, and the
tickets that were not taken, from a journal COPY and its decision records.

    python -m evals.trades --journal C:\\Users\\ivanp\\ta-data\\decisions.jsonl
    python -m evals.trades --journal <copy> --records <copy>\\records --json out\\trades.json

Every value comes from the journal's recorded fields (the approved order the tools built,
the broker's fills, the recorded realized P&L) and from the decision record's tool-produced
plan; nothing comes from model text. In Decimal throughout.

Per closed trade:
  - risk per share = the order's plan entry - its stop; planned risk = filled shares x that;
  - R (gross) = realized P&L / planned risk; R (net) = (realized P&L - sell fees) / planned
    risk, the measure decision 4 on #334 uses ("R from the actual fills, after fees");
  - net P&L vs the sized max_loss, and a flag when the realized loss (before fees, which
    max_loss does not cover) is larger than max_loss. After a partial fill, max_loss_filled
    is the filled shares' share of it;
  - entry slippage = fill average - plan entry, per share and as a share of the order's
    slippage allowance (above 1 should be impossible: the reconciler blocks it);
  - stop slippage = stop price - the stop leg's fill average (above 0: filled below the stop);
  - context: approved_by, setup, the chosen multiple (the plan's reward_to_risk) and the
    suggested one, extended, atr_5m_provisional, minutes from the open to the approval,
    closed_by, tokens (each model call counted once, as the daily token cap counts it).
Sell fees use the rate of each exit fill's own New York day (the broker's fill time).
Not-taken tickets (declined, timed out, refused by auto_paper's re-read) are listed with their
order. What they would have made needs bars: a later PR scores them.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from evals.costs import FeeSchedule, load_fees
from evals.source import (
    EvalsError,
    Source,
    aware,
    dec,
    load,
    to_csv,
    to_json,
    write_text,
)
from journal.orders import APPROVED, CLOSED, OrderError, OrderState, client_order_id, replay

NY = ZoneInfo("America/New_York")
OPEN = time(9, 30)
RATIO = Decimal("0.0001")
APPROVERS = ("ivan", "auto_paper")
TOKEN_KINDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens",
               "cache_read_input_tokens")
TIMEOUT = "run_day_approval_timeout"
DECLINED = "declined"

COLUMNS = ["day", "symbol", "run_id", "approved_by", "setup", "closed_by", "qty", "filled_qty",
           "plan_entry", "stop", "target", "allowance", "limit_price", "fill_avg",
           "risk_per_share", "planned_risk", "max_loss", "max_loss_filled", "realized_pnl",
           "fees", "net_pnl",
           "r_gross", "r_net", "net_vs_max_loss", "beyond_max_loss", "entry_slippage",
           "entry_slippage_vs_allowance", "stop_slippage", "chosen_multiple",
           "suggested_multiple", "extended", "atr_5m_provisional", "minutes_after_open",
           "tokens", "notes"]
NOT_TAKEN_COLUMNS = ["day", "symbol", "run_id", "kind", "reason", "qty", "plan_entry", "stop",
                     "target", "allowance", "max_loss", "risk_per_share", "setup",
                     "chosen_multiple", "suggested_multiple", "tokens"]


def ratio(num: Decimal, den: Decimal | None) -> Decimal | None:
    if den is None or den == 0:
        return None
    return (num / den).quantize(RATIO, rounding=ROUND_HALF_EVEN)


def ny_day(when: datetime | None) -> date | None:
    return when.astimezone(NY).date() if when is not None else None


def _count(usage: object, kind: str) -> int:
    v = usage.get(kind) if isinstance(usage, Mapping) else None
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def call_tokens(call: Mapping[str, Any]) -> int:
    """One model call's tokens, by the rule of agents.schemas.CallRecord.billed_usage (the
    daily cap's): with `iterations`, each kind is the larger of the iterations' sum and the
    top-level usage (a declined fallback hop counts); without, the top-level usage. Copied,
    not imported: evals never imports agents (tests/test_evals_boundary.py)."""
    top = call.get("usage")
    iterations = [i.get("usage") for i in call.get("iterations") or []
                  if isinstance(i, Mapping)]
    if not iterations:
        return sum(_count(top, k) for k in TOKEN_KINDS)
    return sum(max(sum(_count(u, k) for u in iterations), _count(top, k))
               for k in TOKEN_KINDS)


def record_tokens(record: Mapping[str, Any] | None) -> int | None:
    """Every token a decision used (input, output, cache writes and reads): each model call
    in its record (`calls` lists, retries included) counted once by call_tokens. None
    without a record."""
    if not isinstance(record, Mapping):
        return None
    total = 0

    def walk(x: object) -> None:
        nonlocal total
        if isinstance(x, Mapping):
            for k, v in x.items():
                if k == "calls" and isinstance(v, list):
                    total += sum(call_tokens(c) for c in v if isinstance(c, Mapping))
                else:
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(record)
    return total


def plan_context(record: Mapping[str, Any] | None, plan_id: object) -> dict[str, Any]:
    """The chosen plan's tool-produced labels in the decision record (empty without one)."""
    plans = record.get("exit_plans") if isinstance(record, Mapping) else None
    plan = next((p for p in plans or [] if isinstance(p, Mapping)
                 and p.get("plan_id") == plan_id), None)
    if plan is None:
        return {}
    labels = plan.get("labels") if isinstance(plan.get("labels"), Mapping) else {}
    return {"setup": plan.get("setup"), "chosen_multiple": dec(plan.get("reward_to_risk")),
            "suggested_multiple": dec(labels.get("suggested_multiple")),
            "extended": labels.get("extended"),
            "atr_5m_provisional": labels.get("atr_5m_provisional")}


def minutes_after_open(when: datetime | None) -> int | None:
    """Whole minutes from 09:30 New York to `when` (the ledger passes the approval time: the
    moment the entry was decided)."""
    if when is None:
        return None
    local = when.astimezone(NY)
    return int((local - datetime.combine(local.date(), OPEN, tzinfo=NY)).total_seconds()
               // 60)


def _order_fields(entry: Mapping[str, Any]) -> dict[str, Any]:
    order = entry.get("order") if isinstance(entry.get("order"), Mapping) else {}
    entry_p, stop = dec(order.get("entry")), dec(order.get("stop_loss"))
    rps = entry_p - stop if entry_p is not None and stop is not None else None
    return {"qty": order.get("qty"), "plan_entry": entry_p, "stop": stop,
            "target": dec(order.get("take_profit")), "allowance": dec(order.get("slippage")),
            "max_loss": dec(entry.get("max_loss")),
            "risk_per_share": rps if rps is not None and rps > 0 else None}


@dataclass
class Ledger:
    closed: list[dict[str, Any]] = field(default_factory=list)
    open: list[dict[str, Any]] = field(default_factory=list)
    unfilled: list[dict[str, Any]] = field(default_factory=list)
    not_taken: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _cid(entry: Mapping[str, Any]) -> str | None:
    cid = entry.get("client_order_id")
    if isinstance(cid, str):
        return cid
    try:
        return client_order_id(entry.get("run_id"), entry.get("plan_id"))
    except OrderError:
        return None


def exit_fills(exits: object) -> list[tuple[Decimal, Decimal, date | None, object]] | None:
    """The closed entry's exit fills as (qty, avg, New York day of the broker's fill time,
    by); [] when none are recorded, None when one is malformed."""
    if not isinstance(exits, list):
        return []
    rows = []
    for x in exits:
        q = dec(x.get("qty")) if isinstance(x, Mapping) else None
        a = dec(x.get("avg")) if isinstance(x, Mapping) else None
        if q is None or a is None or q <= 0 or a <= 0:
            return None
        rows.append((q, a, ny_day(aware(x.get("at"))), x.get("by")))
    return rows


def _fees(o: OrderState, fills: list | None, fees: FeeSchedule, day: date,
          notes: list[str]) -> Decimal | None:
    """The sells' fees: one per exit fill, at the rate of its own fill day (`day`, the
    close's, when the fill has no time). Without usable exits they are estimated as one sell
    of the filled shares at the price the realized P&L implies."""
    rows = [(q, a, d or day) for q, a, d, _ in fills or []]
    if not rows:
        if o.avg_price is None or o.realized_pnl is None or o.filled_qty < 1:
            notes.append("fees unknown (no usable exits recorded)")
            return None
        q = Decimal(o.filled_qty)
        rows = [(q, o.avg_price + o.realized_pnl / q, day)]
        notes.append("fees estimated from the realized P&L ("
                     + ("an exit fill is malformed" if fills is None else "no exits recorded")
                     + ")")
    return sum((fees.sell_fees(d, q, a) for q, a, d in rows), Decimal(0))


def closed_row(o: OrderState, approved: Mapping[str, Any], events: list[dict],
               record: Mapping[str, Any] | None, fees: FeeSchedule) -> dict[str, Any]:
    notes: list[str] = []
    f = _order_fields(approved)
    close = next((e for e in reversed(events) if e.get("status") == CLOSED), {})
    sending = next((e for e in events if e.get("status") == "submitting"), {})
    approved_at = aware(approved.get("approved_at"))
    fills = exit_fills(close.get("exits"))
    fill_days = [d for _, _, d, _ in fills or [] if d is not None]
    # the broker's times when recorded, else the journal's receipt times (MAE / MFE window)
    entry_fills = [e for e in events if e.get("status") in ("partially_filled", "filled")]
    broker_fill = aware(entry_fills[0].get("broker_filled_at")) if entry_fills else None
    filled_at = broker_fill or (aware(entry_fills[0].get("at")) if entry_fills else None)
    exit_times = [t for x in (close.get("exits") or []) if isinstance(x, Mapping)
                  and (t := aware(x.get("at"))) is not None]
    exited_at = max(exit_times) if exit_times else o.last_at
    # the trade's day: its last exit fill's (the broker's time), else the close's receipt
    day = max(fill_days) if fill_days else (ny_day(o.last_at) or ny_day(approved_at))
    rps = f["risk_per_share"]
    planned = rps * o.filled_qty if rps is not None else None
    if rps is None:
        notes.append("no positive risk per share (entry - stop): R not computed")
    pnl = o.realized_pnl
    fee = _fees(o, fills, fees, day, notes) if day is not None else None
    net = pnl - fee if pnl is not None and fee is not None else None
    slip = (o.avg_price - f["plan_entry"]
            if o.avg_price is not None and f["plan_entry"] is not None else None)
    stop_exits = [(q, a) for q, a, _, by in fills or [] if by == "stop"]
    stop_slip = None
    if o.closed_by == "stop" and fills is None:
        notes.append("stop slippage unknown (an exit fill is malformed)")
    if stop_exits and f["stop"] is not None:
        shares = sum((q for q, _ in stop_exits), Decimal(0))
        stop_avg = sum((q * a for q, a in stop_exits), Decimal(0)) / shares
        stop_slip = (f["stop"] - stop_avg).quantize(RATIO, rounding=ROUND_HALF_EVEN)
    max_loss, qty = f["max_loss"], f["qty"]
    partial = isinstance(qty, int) and not isinstance(qty, bool) and 0 < o.filled_qty < qty
    if partial:
        notes.append(f"partial fill: {o.filled_qty} of {qty} shares; max_loss is the whole "
                     "order's, max_loss_filled the filled shares' share of it")
    row = {
        "day": day, "symbol": o.symbol, "run_id": o.run_id, "plan_id": o.plan_id,
        "client_order_id": o.client_order_id, "approved_at": approved_at,
        "approved_by": approved.get("approved_by") or "ivan",  # Phase 4 entries: a human
        "closed_at": o.last_at, "filled_at": filled_at, "exited_at": exited_at,
        # "broker": the broker's fill time; "journal": the receipt time, which can be later
        "filled_at_from": ("broker" if broker_fill else "journal" if filled_at else None),
        "closed_by": o.closed_by, "filled_qty": o.filled_qty, **f,
        "limit_price": dec(sending.get("limit_price")), "fill_avg": o.avg_price,
        "planned_risk": planned, "realized_pnl": pnl, "fees": fee, "net_pnl": net,
        "r_gross": ratio(pnl, planned) if pnl is not None else None,
        "r_net": ratio(net, planned) if net is not None else None,
        "net_vs_max_loss": ratio(net, f["max_loss"]) if net is not None else None,
        "max_loss_filled": ((max_loss * o.filled_qty / qty).quantize(Decimal("0.01"))
                            if partial and max_loss is not None else max_loss),
        # #334: the realized loss (before fees, which max_loss does not cover) vs max_loss
        "beyond_max_loss": (pnl < -max_loss
                            if pnl is not None and max_loss is not None else None),
        "entry_slippage": slip,
        "entry_slippage_vs_allowance": (ratio(slip, f["allowance"])
                                        if slip is not None else None),
        "stop_slippage": stop_slip,
        "setup": None, "chosen_multiple": None, "suggested_multiple": None, "extended": None,
        "atr_5m_provisional": None,
        "minutes_after_open": minutes_after_open(approved_at),
        "tokens": record_tokens(record),
    }
    row.update(plan_context(record, o.plan_id))
    if record is None:
        notes.append("no decision record")
    row["notes"] = "; ".join(notes)
    return row


def not_taken_rows(entries: list[dict], records: Mapping[str, dict]) -> list[dict[str, Any]]:
    """Tickets asked and not approved: declined by a human, timed out (declined, with a
    run_day_approval_timeout for the same run), or refused by auto_paper's re-read."""
    timed_out = {e.get("run_id") for e in entries if e.get("status") == TIMEOUT
                 and isinstance(e.get("run_id"), str) and e.get("run_id")}
    out = []
    for e in entries:
        if e.get("status") != DECLINED or not isinstance(e.get("order"), Mapping):
            continue
        run_id = e.get("run_id")
        kind = ("timed_out" if run_id in timed_out else
                "auto_refused" if e.get("approval_mode") == "auto_paper" else "declined")
        record = records.get(run_id) if isinstance(run_id, str) else None
        row = {"day": ny_day(aware(e.get("checked_at"))), "symbol": e.get("symbol"),
               "run_id": run_id, "plan_id": e.get("plan_id"), "kind": kind,
               "reason": e.get("reason"), "checked_at": aware(e.get("checked_at")),
               **_order_fields(e), "setup": None, "chosen_multiple": None,
               "suggested_multiple": None, "tokens": record_tokens(record)}
        row.update({k: v for k, v in plan_context(record, e.get("plan_id")).items()
                    if k in row})
        out.append(row)
    return out


def build(source: Source, fees: FeeSchedule) -> Ledger:
    """The ledger of one journal copy. Raises EvalsError when the order history cannot be
    replayed (the journal's own rules: a malformed entry or an impossible step)."""
    try:
        orders = replay(source.entries)
    except OrderError as exc:
        raise EvalsError(f"the journal copy's order history is invalid: {exc}") from None
    approved: dict[str, dict] = {}
    events: dict[str, list[dict]] = {}
    for e in source.entries:
        if e.get("status") == APPROVED:
            cid = _cid(e)
            if cid is not None:
                approved[cid] = e
        elif isinstance(e.get("client_order_id"), str):
            events.setdefault(e["client_order_id"], []).append(e)
    ledger = Ledger(notes=list(source.notes))
    times = [t for e in source.entries
             if (t := aware(e.get("at") or e.get("checked_at") or e.get("approved_at")))]
    copy_time = max(times) if times else None  # the copy's last entry: "now" for it
    for cid, o in orders.items():
        a = approved.get(cid, {})
        record = source.records.get(o.run_id)
        base = {"day": ny_day(o.approved_at), "symbol": o.symbol, "run_id": o.run_id,
                "approved_by": a.get("approved_by") or "ivan", "status": o.status,
                "filled_qty": o.filled_qty, "qty": o.qty}
        if o.status == CLOSED:
            ledger.closed.append(closed_row(o, a, events.get(cid, []), record, fees))
        elif o.released or (o.status == APPROVED and copy_time is not None
                            and o.unsent_expiry() <= copy_time):
            ledger.unfilled.append(base)  # a zero fill, or an approval whose plan expired
        else:
            ledger.open.append(base)  # still may fill (or, unsent, be sent) as of the copy
    ledger.closed.sort(key=lambda r: (r["closed_at"], r["client_order_id"]))
    ledger.not_taken = not_taken_rows(source.entries, source.records)
    return ledger


# ---- the report -----------------------------------------------------------------------

def _total(rows: Iterable[Mapping[str, Any]], key: str) -> Decimal | None:
    values = [r.get(key) for r in rows]
    if any(v is None for v in values):
        return None
    return sum(values, Decimal("0.00"))


def counts(ledger: Ledger) -> dict[str, Any]:
    """Counts and net totals, for all trades and by approver (#334 decision 1)."""
    def part(rows: list[dict]) -> dict[str, Any]:
        return {"closed": len(rows),
                "wins": sum(1 for r in rows if r["net_pnl"] is not None and r["net_pnl"] > 0),
                "net_pnl": _total(rows, "net_pnl"),
                "beyond_max_loss": sum(1 for r in rows if r["beyond_max_loss"])}
    out = {"all": part(ledger.closed)}
    for who in APPROVERS:
        out[who] = part([r for r in ledger.closed if r["approved_by"] == who])
    out["open"] = len(ledger.open)
    out["unfilled"] = len(ledger.unfilled)
    out["not_taken"] = len(ledger.not_taken)
    return out


def _cell(v: object) -> str:
    if v is None:
        return "-"
    if isinstance(v, bool):
        return "yes" if v else "no"
    return str(v)


def render(ledger: Ledger) -> str:
    """A fixed-width text report: the closed trades, then the counts and notes."""
    cols = ["day", "symbol", "approved_by", "closed_by", "filled_qty", "fill_avg",
            "net_pnl", "r_net", "entry_slippage_vs_allowance", "stop_slippage",
            "beyond_max_loss", "setup", "chosen_multiple"]
    head = ["day", "symbol", "by", "closed", "qty", "fill", "net P&L", "R net", "slip/allow",
            "stop slip", ">max_loss", "setup", "mult"]
    rows = [[_cell(r.get(c)) for c in cols] for r in ledger.closed]
    widths = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h)
              for i, h in enumerate(head)]
    lines = ["Closed trades (R net = after sell fees):",
             "  ".join(h.ljust(w) for h, w in zip(head, widths, strict=True))]
    lines += ["  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)) for r in rows]
    if not rows:
        lines.append("(none)")
    c = counts(ledger)
    lines.append("")
    for who in ("all", *APPROVERS):
        p = c[who]
        pnl = (p["net_pnl"] if p["net_pnl"] is not None
               else "unknown (a trade's fees are unknown, see its notes)")
        lines.append(f"{who}: {p['closed']} closed, {p['wins']} won, net P&L {pnl}, "
                     f"{p['beyond_max_loss']} lost more than max_loss")
    lines.append(f"Still open {c['open']}; never filled {c['unfilled']}; tickets not taken "
                 f"{c['not_taken']} (" + ", ".join(
                     f"{r['symbol']} {r['day']} {r['kind']}" for r in ledger.not_taken) + ")"
                 if ledger.not_taken else
                 f"Still open {c['open']}; never filled {c['unfilled']}; tickets not taken 0")
    for note in ledger.notes:
        lines.append(f"note: {note}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Exit codes: 0 done, 2 an input or output was refused or cannot be used."""
    p = argparse.ArgumentParser(prog="python -m evals.trades",
                                description="The closed-trade ledger from a journal copy.")
    p.add_argument("--journal", type=Path, required=True,
                   help="a COPY of decisions.jsonl (never the live journal/)")
    p.add_argument("--records", type=Path, default=None,
                   help="the copy's records folder (default: 'records' next to --journal)")
    p.add_argument("--config", type=Path, default=None,
                   help="evals config with the fee rates (default: config/evals.json, else "
                        "config/evals.example.json)")
    p.add_argument("--json", type=Path, default=None, help="also write the ledger as JSON")
    p.add_argument("--csv", type=Path, default=None, help="also write the closed trades as CSV")
    args = p.parse_args(argv)
    try:
        fees, note = load_fees(args.config)
        ledger = build(load(args.journal, args.records), fees)
        if note:
            ledger.notes.append(note)
        if args.json:
            write_text(args.json, to_json({"counts": counts(ledger), "closed": ledger.closed,
                                           "open": ledger.open, "unfilled": ledger.unfilled,
                                           "not_taken": ledger.not_taken,
                                           "notes": ledger.notes}))
        if args.csv:
            write_text(args.csv, to_csv(ledger.closed, COLUMNS))
    except EvalsError as exc:
        print(f"evals.trades: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(render(ledger))
    return 0


if __name__ == "__main__":
    sys.exit(main())
