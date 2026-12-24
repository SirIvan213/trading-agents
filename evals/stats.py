"""Statistics for the ledger (#334 sections 3 and 4, decision 4; Phase 6 PR 2). Pure.

    python -m evals.stats --journal <copy of decisions.jsonl> [--records <copy>\\records]

  - mean R (expectancy) and win rate;
  - a seeded percentile bootstrap interval for the mean (95%, and 90% for the report), so the
    same input always gives the same interval (standard library `random` only);
  - the difference in mean R between the agent and a benchmark (B0) on the same days and
    candidates, with its interval;
  - paired daily differences (one value per trading day, a day with no trade counting 0);
  - peak-to-trough drawdown in dollars on closed-trade equity, starting at $0.
Every value is Decimal. Intervals are reported, never interpreted here: the weekly report
(a later PR) applies decision 4's tests to them, and says when n is under 100.
"""
from __future__ import annotations

import argparse
import random
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal, localcontext
from pathlib import Path

from evals.costs import load_fees
from evals.source import EvalsError, load, to_json, write_text
from evals.trades import APPROVERS, build

SEED = 334  # the plan's issue: any fixed seed would do; a report must be reproducible
RESAMPLES = 10_000
PLACES = Decimal("0.0001")
CENTS = Decimal("0.01")
LEVELS = (Decimal("0.90"), Decimal("0.95"))


def _q(value: Decimal, places: Decimal = PLACES) -> Decimal:
    return value.quantize(places, rounding=ROUND_HALF_EVEN)


def mean(values: Sequence[Decimal]) -> Decimal | None:
    return sum(values, Decimal(0)) / len(values) if values else None


def win_rate(values: Sequence[Decimal]) -> Decimal | None:
    """The share of values above 0 (a scratch at exactly 0 is not a win)."""
    return Decimal(sum(1 for v in values if v > 0)) / len(values) if values else None


def _bootstrap_means(groups: Sequence[Sequence[Decimal]], rng: random.Random,
                     resamples: int) -> list[Decimal]:
    """`resamples` draws of (mean of group 0 - mean of group 1 ...): one group gives its
    mean; two give the difference of their means. Each group is resampled with replacement
    at its own size."""
    out = []
    for _ in range(resamples):
        means = [sum((g[rng.randrange(len(g))] for _ in range(len(g))), Decimal(0)) / len(g)
                 for g in groups]
        out.append(means[0] if len(means) == 1 else means[0] - means[1])
    return out


def _percentiles(draws: list[Decimal], level: Decimal) -> tuple[Decimal, Decimal]:
    """The two-sided percentile interval: the draws at ranks floor(n * a/2) and
    ceil(n * (1 - a/2)) - 1 of the sorted draws, a = 1 - level."""
    draws = sorted(draws)
    n = len(draws)
    tail = (1 - level) / 2
    lo = int((n * tail).to_integral_value(rounding=ROUND_FLOOR))
    hi = int((n * (1 - tail)).to_integral_value(rounding=ROUND_CEILING)) - 1
    return draws[max(lo, 0)], draws[min(hi, n - 1)]


@dataclass(frozen=True)
class Interval:
    level: Decimal
    low: Decimal
    high: Decimal


def bootstrap(values: Sequence[Decimal], *, other: Sequence[Decimal] | None = None,
              levels: Sequence[Decimal] = LEVELS, seed: int = SEED,
              resamples: int = RESAMPLES) -> list[Interval]:
    """Seeded percentile bootstrap intervals for the mean of `values`, or, with `other`,
    for mean(values) - mean(other). Empty when a group has fewer than 2 values (no
    interval can be told from one value)."""
    if resamples < 1:
        raise ValueError("resamples must be at least 1")
    groups = [list(values)] + ([list(other)] if other is not None else [])
    if any(len(g) < 2 for g in groups):
        return []
    with localcontext() as ctx:  # the same digits whatever context a caller set
        ctx.prec = 28
        draws = _bootstrap_means(groups, random.Random(seed), resamples)
        return [Interval(lv, *(_q(x) for x in _percentiles(draws, lv))) for lv in levels]


@dataclass(frozen=True)
class Summary:
    n: int
    mean: Decimal | None
    win_rate: Decimal | None
    intervals: list[Interval]
    benchmark_n: int | None = None  # difference(): the benchmark group's size

    def interval(self, level: Decimal) -> Interval | None:
        return next((i for i in self.intervals if i.level == level), None)


def summarize(values: Sequence[Decimal], **kw) -> Summary:
    m, w = mean(values), win_rate(values)
    return Summary(len(values), _q(m) if m is not None else None,
                   _q(w) if w is not None else None, bootstrap(values, **kw))


def difference(agent: Sequence[Decimal], benchmark: Sequence[Decimal], **kw) -> Summary:
    """mean(agent) - mean(benchmark), each group resampled on its own (the two trade sets
    differ, so there is no pairing to keep). #334 decision 4 compares them "on the same
    candidates": the CALLER restricts both groups to the same days and candidates before
    calling. `n` is the agent's count, `benchmark_n` the benchmark's."""
    a, b = mean(agent), mean(benchmark)
    diff = _q(a - b) if a is not None and b is not None else None
    return Summary(len(agent), diff, None, bootstrap(agent, other=benchmark, **kw),
                   len(benchmark))


def daily_differences(agent: Mapping[date, Decimal], benchmark: Mapping[date, Decimal],
                      days: Sequence[date]) -> list[Decimal]:
    """One value per day in `days`: the agent's P&L minus the benchmark's, a day missing
    from either counting 0 (no trade that day)."""
    return [agent.get(d, Decimal(0)) - benchmark.get(d, Decimal(0)) for d in days]


@dataclass(frozen=True)
class Drawdown:
    max_drawdown: Decimal  # the largest peak-to-trough fall so far
    current: Decimal  # the peak so far minus the equity now
    peak: Decimal
    equity: Decimal


def drawdown(pnls: Sequence[Decimal]) -> Drawdown:
    """Peak-to-trough drawdown in dollars over closed-trade equity, trades in close order,
    equity starting at $0 (so a first loss is a drawdown from 0)."""
    equity = peak = worst = Decimal(0)
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        worst = max(worst, peak - equity)
    return Drawdown(worst, peak - equity, peak, equity)


# ---- the command ---------------------------------------------------------------------

def ledger_stats(rows: Sequence[Mapping], **kw) -> dict:
    """Stats for closed-trade rows (evals.trades), in close order.

    Mean R, its intervals and the win rate use the rows with an R net (`n`); rows without
    one (no positive risk per share, or unknown fees) are counted in `unscored`, never as 0.
    Net P&L and the drawdowns use EVERY row: when one has no net P&L they are None (unknown)
    and `unknown_pnl` names those trades, so a partial sum is never shown as the total."""
    scored = [r for r in rows if r.get("r_net") is not None]
    rs = [r["r_net"] for r in scored]
    unknown = [f"{r.get('symbol')} {r.get('day')}" for r in rows if r.get("net_pnl") is None]
    s = summarize(rs, **kw)
    out = {"n": s.n, "unscored": len(rows) - len(scored), "mean_r": s.mean,
           "win_rate": s.win_rate, "intervals": [asdict(i) for i in s.intervals],
           "trades": len(rows), "unknown_pnl": unknown,
           "net_pnl": None, "max_drawdown": None, "current_drawdown": None}
    if not unknown:
        pnls = [r["net_pnl"] for r in rows]
        dd = drawdown(pnls)
        out.update(net_pnl=sum(pnls, Decimal("0.00")), max_drawdown=dd.max_drawdown,
                   current_drawdown=dd.current)
    return out


def render(stats: Mapping[str, dict]) -> str:
    lines = []
    for who, s in stats.items():
        ci = "; ".join(f"{int(Decimal(i['level']) * 100)}% [{i['low']}, {i['high']}]"
                       for i in s["intervals"]) or "no interval (fewer than 2 trades)"
        lines.append(f"{who}: n {s['n']}" + (f" (+{s['unscored']} without R)"
                                             if s["unscored"] else "")
                     + f", mean R {s['mean_r'] if s['mean_r'] is not None else '-'}, {ci}, "
                     f"win rate {s['win_rate'] if s['win_rate'] is not None else '-'}, "
                     + (f"net P&L {s['net_pnl']}, max drawdown {s['max_drawdown']}, "
                        f"current drawdown {s['current_drawdown']}" if not s["unknown_pnl"]
                        else "net P&L and drawdown UNKNOWN (no net P&L for "
                        + ", ".join(s["unknown_pnl"]) + ")"))
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Exit codes: 0 done, 2 an input or output was refused or cannot be used."""
    p = argparse.ArgumentParser(prog="python -m evals.stats",
                                description="Mean R, intervals and drawdown from a journal "
                                            "copy.")
    p.add_argument("--journal", type=Path, required=True,
                   help="a COPY of decisions.jsonl (never the live journal/)")
    p.add_argument("--records", type=Path, default=None)
    p.add_argument("--config", type=Path, default=None, help="evals config (fee rates)")
    p.add_argument("--seed", type=int, default=SEED)
    p.add_argument("--resamples", type=int, default=RESAMPLES)
    p.add_argument("--json", type=Path, default=None, help="also write the stats as JSON")
    args = p.parse_args(argv)
    if args.resamples < 100:
        p.error("--resamples must be at least 100")
    try:
        fees, _ = load_fees(args.config)
        ledger = build(load(args.journal, args.records), fees)
        kw = {"seed": args.seed, "resamples": args.resamples}
        stats = {"all": ledger_stats(ledger.closed, **kw)}
        for who in APPROVERS:
            stats[who] = ledger_stats([r for r in ledger.closed if r["approved_by"] == who],
                                      **kw)
        if args.json:
            write_text(args.json, to_json(stats))
    except EvalsError as exc:
        print(f"evals.stats: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(render(stats))
    return 0


if __name__ == "__main__":
    sys.exit(main())
