"""evals.stats (#334 decision 4, Phase 6 PR 2): pure statistics over synthetic values."""
from __future__ import annotations

import json
import random
from datetime import date, timedelta
from decimal import Decimal

import pytest

import evals.stats as st
from evals.costs import CONFIG_DIR, EXAMPLE_NAME
from tests.evals_helpers import DAY, trade, write_copy

D = Decimal
EXAMPLE = CONFIG_DIR / EXAMPLE_NAME


def rs(*xs: str) -> list[Decimal]:
    return [D(x) for x in xs]


def test_mean_and_win_rate():
    assert st.mean(rs("1", "-1", "2", "0")) == D("0.5")
    assert st.win_rate(rs("1", "-1", "2", "0")) == D("0.5")  # 0 is not a win
    assert st.mean([]) is None and st.win_rate([]) is None


def test_the_interval_is_reproducible_and_seeded():
    values = rs("1", "-1", "1.5", "-1", "0.5", "2", "-1", "1")
    a = st.bootstrap(values, resamples=500)
    assert a == st.bootstrap(values, resamples=500)
    assert a != st.bootstrap(values, resamples=500, seed=1)
    (i90, i95) = a
    assert i95.low <= i90.low <= st.mean(values) <= i90.high <= i95.high


def test_fewer_than_two_values_give_no_interval():
    assert st.bootstrap(rs("1")) == [] and st.bootstrap([]) == []
    assert st.difference(rs("1", "2"), rs("1")).intervals == []


def test_constant_values_give_a_point_interval():
    (i90, i95) = st.bootstrap(rs("0.5", "0.5", "0.5"), resamples=200)
    assert i95.low == i95.high == D("0.5000")


def test_the_95_interval_is_about_two_standard_errors():
    # 100 values with sd 1R: the interval for the mean is about +-0.2R (#334 section 3)
    rng = random.Random(7)
    values = [D(str(round(rng.gauss(0.3, 1.0), 4))) for _ in range(100)]
    (_, i95) = st.bootstrap(values, resamples=2000)
    width = i95.high - i95.low
    assert D("0.32") < width < D("0.48")
    assert i95.low < st.mean(values) < i95.high


def test_the_percentile_ranks():
    draws = [D(n) for n in range(100)]
    assert st._percentiles(draws, D("0.95")) == (D(2), D(97))  # noqa: SLF001
    assert st._percentiles(draws, D("0.90")) == (D(5), D(94))  # noqa: SLF001


def test_the_difference_from_a_benchmark():
    agent, base = rs("1", "0.5", "1.5", "1"), rs("0", "0.5", "-0.5", "0")
    s = st.difference(agent, base, resamples=500)
    assert s.mean == D("1.0000") and s.n == 4
    (i90, i95) = s.intervals
    assert i95.low <= s.mean <= i95.high and i90.low > 0


def test_daily_differences_count_a_missing_day_as_zero():
    d1, d2, d3 = (date(2026, 12, 29) + timedelta(days=n) for n in range(3))
    agent = {d1: D("10"), d3: D("-5")}
    base = {d1: D("4"), d2: D("6")}
    assert st.daily_differences(agent, base, [d1, d2, d3]) == rs("6", "-6", "-5")


@pytest.mark.parametrize("pnls, worst, current", [
    ([], "0", "0"),
    (rs("10", "20"), "0", "0"),
    (rs("-40", "-35"), "75", "75"),  # down from the $0 start
    (rs("50", "-120", "-60", "30"), "180", "150"),
    (rs("100", "-300", "250", "100"), "300", "0"),  # recovered to a new peak
])
def test_drawdown_in_dollars(pnls, worst, current):
    dd = st.drawdown(pnls)
    assert dd.max_drawdown == D(worst) and dd.current == D(current)


def test_the_command_prints_stats_by_approver(tmp_path, capsys):
    minute = timedelta(minutes=1)  # closes in this order: +, -, +
    entries = (trade(DAY, exits=[("10", "102", "target")], pnl="20.00", by="ivan")
               + trade(DAY + minute, exits=[("10", "97", "stop")], pnl="-30.00",
                       closed_by="stop")
               + trade(DAY + 2 * minute, exits=[("10", "101", "flatten")], pnl="10.00"))
    path = write_copy(tmp_path / "copy", entries)
    out = tmp_path / "out" / "s.json"
    code = st.main(["--journal", str(path), "--config", str(EXAMPLE), "--resamples", "200",
                    "--json", str(out)])
    assert code == 0
    text = capsys.readouterr().out
    assert text.startswith("all: n 3,") and "ivan: n 1," in text and "auto_paper: n 2," in text
    assert "ivan: n 1, mean R 0.998" in text and "no interval" in text.splitlines()[1]
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["all"]["max_drawdown"] == "30.03" and len(data["all"]["intervals"]) == 2


def test_the_command_refuses_too_few_resamples(tmp_path):
    with pytest.raises(SystemExit):
        st.main(["--journal", str(tmp_path / "x"), "--resamples", "10"])


# ---- the reviewer's cases -------------------------------------------------------------

GOLDEN = rs("1", "-1", "1.5", "-1", "0.5", "2", "-1", "1", "-0.5", "0.25")


def test_the_interval_is_pinned_for_seed_334():
    """A golden value: a change of platform, Python or code that moves it shows here."""
    assert st.bootstrap(GOLDEN, resamples=1000) == [
        st.Interval(D("0.90"), D("-0.2500"), D("0.8250")),
        st.Interval(D("0.95"), D("-0.3250"), D("0.9250"))]
    s = st.difference(GOLDEN, rs("0", "0.5", "-1", "0.25"), resamples=1000)
    assert s.benchmark_n == 4 and s.intervals == [
        st.Interval(D("0.90"), D("-0.3250"), D("1.0500")),
        st.Interval(D("0.95"), D("-0.4500"), D("1.1750"))]


def test_paired_daily_differences_through_the_bootstrap():
    days = [date(2026, 12, 29) + timedelta(days=n) for n in range(4)]
    agent = {days[0]: D("20"), days[1]: D("-10"), days[3]: D("15")}
    spy = {d: D("5") for d in days}
    s = st.summarize(st.daily_differences(agent, spy, days), resamples=500)
    assert s.n == 4 and s.mean == D("1.2500")  # (15 - 15 - 5 + 10) / 4
    (_, i95) = s.intervals
    assert i95.low <= s.mean <= i95.high


def test_resamples_below_one_are_refused():
    with pytest.raises(ValueError):
        st.bootstrap(GOLDEN, resamples=0)


def test_a_trade_without_net_pnl_makes_pnl_and_drawdown_unknown():
    rows = [{"symbol": "A", "day": date(2026, 12, 29), "r_net": D("1"), "net_pnl": D("20")},
            {"symbol": "B", "day": date(2026, 12, 29), "r_net": None, "net_pnl": None},
            {"symbol": "C", "day": date(2026, 12, 30), "r_net": D("-1"), "net_pnl": D("-20")}]
    s = st.ledger_stats(rows, resamples=200)
    assert s["n"] == 2 and s["unscored"] == 1 and s["trades"] == 3
    assert s["net_pnl"] is None and s["max_drawdown"] is None and s["current_drawdown"] is None
    assert s["unknown_pnl"] == ["B 2026-12-29"]
    text = st.render({"all": s})
    assert "UNKNOWN (no net P&L for B 2026-12-29)" in text and "max drawdown" not in text
