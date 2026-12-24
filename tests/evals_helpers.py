"""Synthetic journal copies and decision records for the evals/ tests (#334). Small,
made-up values shaped like run_day's entries; no real journal or market data."""
from __future__ import annotations

import itertools
import json
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from journal.orders import client_order_id

NY = ZoneInfo("America/New_York")
DAY = datetime(2026, 12, 29, 10, 0, tzinfo=NY)
_RUNS = itertools.count(1)


def run_id() -> str:
    return f"{next(_RUNS):016x}"


def order(symbol: str = "NVDA", entry: str = "100.00", stop: str = "98.00",
          target: str = "102.00", qty: int = 10, slippage: str = "0.10") -> dict:
    return {"symbol": symbol, "side": "buy", "type": "limit", "order_class": "bracket",
            "qty": qty, "entry": entry, "stop_loss": stop, "take_profit": target,
            "slippage": slippage}


def approved(when: datetime, *, by: str = "auto_paper", rid: str | None = None,
             max_loss: str = "21.00", **order_kw) -> dict:
    rid = rid or run_id()
    o = order(**order_kw)
    return {"status": "approved_not_sent", "approved_at": when.isoformat(),
            "checked_at": when.isoformat(), "approved_by": by, "run_id": rid,
            "plan_id": "plan-1", "symbol": o["symbol"], "order": o, "max_loss": max_loss,
            "client_order_id": client_order_id(rid, "plan-1"),
            "expires_at": (when + timedelta(minutes=5)).isoformat()}


def trade(when: datetime, *, fill: str = "100.02", exits: list[tuple[str, str, str]] | None,
          pnl: str, closed_by: str = "target", **kw) -> list[dict]:
    """A whole trade: approved, sent, filled, closed. `exits` are (qty, avg, by) fills;
    None leaves them out of the closed entry."""
    a = approved(when, **kw)
    cid, qty = a["client_order_id"], a["order"]["qty"]
    limit = str(Decimal(a["order"]["entry"]) + Decimal(a["order"]["slippage"]))

    def ev(status: str, seconds: int, **fields: object) -> dict:
        return {"status": status, "client_order_id": cid,
                "at": (when + timedelta(seconds=seconds)).isoformat(), **fields}

    closed = ev("closed", 3600, closed_by=closed_by, realized_pnl=pnl)
    if exits is not None:
        closed["exits"] = [{"qty": q, "avg": p, "by": b, "at": "2026-12-29T16:00:00Z"}
                           for q, p, b in exits]
    return [a, ev("submitting", 1, limit_price=limit), ev("submitted", 2),
            ev("filled", 5, filled_qty=qty, avg_price=fill), closed]


def record(rid: str, *, setup: str = "orb", multiple: str = "1.00",
           suggested: str = "1.5", extended: bool = False, provisional: bool = True,
           usage: tuple[int, int, int, int] = (1000, 100, 50, 25),
           iterations: list[tuple[int, int, int, int]] | None = None) -> dict:
    """A decision record whose three runs (an analyst, a debate turn, the Trader) each made
    one call with `usage`, and, when given, those `iterations` (response.usage.iterations,
    as real calls record them)."""
    def u(t: tuple[int, int, int, int]) -> dict:
        return dict(zip(("input_tokens", "output_tokens", "cache_creation_input_tokens",
                         "cache_read_input_tokens"), t, strict=True))
    call: dict = {"usage": u(usage)}
    if iterations is not None:
        call["iterations"] = [{"type": "message", "usage": u(t)} for t in iterations]
    run = {"calls": [call], "retries": []}
    return {"schema": 1, "run_id": rid, "symbol": "NVDA",
            "exit_plans": [{"plan_id": "plan-1", "setup": setup, "reward_to_risk": multiple,
                            "labels": {"suggested_multiple": suggested, "extended": extended,
                                       "atr_5m_provisional": provisional}}],
            "analysts": {"technical": {"run": run}},
            "debate": {"turns": [{"run": run}]},
            "trader": {"run": run}}


def write_copy(folder: Path, entries: list[dict], records: list[dict] = (),
               day: str = "2026-12-29") -> Path:
    """A journal copy (decisions.jsonl) and its records/<day>/<run_id>.json in `folder`."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "decisions.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    for r in records:
        d = folder / "records" / day
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{r['run_id']}.json").write_text(json.dumps(r), encoding="utf-8")
    return path
