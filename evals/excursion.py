"""MAE and MFE of a closed trade, in R (#334 section 1, Phase 6 PR 3). Pure.

From the 1-minute bars between the entry fill and the exit:
    MAE = (entry fill - lowest low) / risk per share
    MFE = (highest high - entry fill) / risk per share
Risk per share is the plan's (entry - stop), as in the ledger's R. A bar covers
[its start, its start + 1 min), so the window holds every bar that overlaps [fill time,
exit time]. The first and last bars are whole bars: they may hold prices from before the fill
or after the exit, so with the broker's fill time MAE and MFE can only overstate, never
miss, an excursion. When the ledger has only the journal's receipt time for the fill (its
row says filled_at_from "journal"), the window may start late and miss the first moments.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal

from evals.barcache import Bar, bars_between

PLACES = Decimal("0.0001")


def excursion(bars: Sequence[Bar], entry_fill: Decimal, risk_per_share: Decimal,
              start: datetime, end: datetime) -> dict | None:
    """{"mae_r", "mfe_r", "low", "high", "bars"} for the bars overlapping [start, end], or
    None without a bar in the window or a positive risk per share."""
    if risk_per_share is None or risk_per_share <= 0 or end < start:
        return None
    window = bars_between(list(bars), start, end)
    if not window:
        return None
    low, high = min(b.low for b in window), max(b.high for b in window)
    return {"mae_r": ((entry_fill - low) / risk_per_share).quantize(PLACES, ROUND_HALF_EVEN),
            "mfe_r": ((high - entry_fill) / risk_per_share).quantize(PLACES, ROUND_HALF_EVEN),
            "low": low, "high": high, "bars": len(window)}
