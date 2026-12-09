"""python -m pipeline.flatten --now --if-past-flat-by (#298 PR 4): the backstop timer fires at
12:57 and 15:57 ET every weekday; before today's flat-by (15:55, 12:55 on an early close) it
does nothing and exits 6, before any broker call. Against the simulated PAPER account of
tests/test_reconcile.py. No network."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

import pipeline.flatten as fl
from tests.test_flatten_job import EARLY, FLAT_BY, cli, holding  # noqa: F401  (fixture)
from tests.test_reconcile import (
    T0,
    keys,  # noqa: F401  (autouse: sentinel Alpaca keys)
)

FLAG = ["--now", "--if-past-flat-by"]


class NoBroker:
    """Any use of the broker fails the test: the flag decides before any broker call."""

    def __getattr__(self, name):
        raise AssertionError(f"the broker was used ({name})")


def run(clock, j, broker, tmp_path, argv=FLAG):
    return fl.main(argv, broker=broker, journal=j, clock=clock,
                   state_dir=tmp_path / "state", sleep=clock.step)


def test_before_the_flat_by_it_does_nothing_and_exits_6(cli, tmp_path, capsys):  # noqa: F811
    sim, j, clock, broker = cli
    holding(sim, j, clock)
    clock.t = T0.replace(hour=12, minute=57)  # the 12:57 run on a normal day
    assert run(clock, j, NoBroker(), tmp_path) == fl.BEFORE_FLAT_BY
    assert sim.writes == [] and sim.positions
    assert "has not passed yet: nothing was done" in capsys.readouterr().out


def test_a_second_before_the_flat_by_is_still_before(cli, tmp_path):  # noqa: F811
    sim, j, clock, broker = cli
    clock.t = FLAT_BY - timedelta(seconds=1)
    assert run(clock, j, NoBroker(), tmp_path) == fl.BEFORE_FLAT_BY


@pytest.mark.parametrize("after", [timedelta(0), timedelta(minutes=2)])
def test_at_or_after_the_flat_by_it_flattens(cli, tmp_path, after):  # noqa: F811
    sim, j, clock, broker = cli
    holding(sim, j, clock)
    clock.t = FLAT_BY + after  # 15:55:00 counts as reached; 15:57 is the timer
    assert run(clock, j, broker, tmp_path) == 0
    assert sim.positions == {}


def test_on_an_early_close_the_1257_run_flattens(cli, tmp_path):  # noqa: F811
    sim, j, clock, broker = cli
    clock.t = EARLY - timedelta(hours=2)
    holding(sim, j, clock)
    clock.t = EARLY + timedelta(minutes=2)  # 12:57 on the day after Thanksgiving
    assert run(clock, j, broker, tmp_path) == 0
    assert sim.positions == {}


def test_a_closed_market_is_still_exit_5_first(cli, tmp_path):  # noqa: F811
    sim, j, clock, broker = cli
    clock.t = datetime(2026, 11, 26, 15, 57, tzinfo=T0.tzinfo)  # Thanksgiving: no session
    assert run(clock, j, NoBroker(), tmp_path) == fl.MARKET_CLOSED
    clock.t = T0.replace(hour=16, minute=30)  # after the close
    assert run(clock, j, NoBroker(), tmp_path) == fl.MARKET_CLOSED


def test_without_the_flag_now_is_unchanged(cli, tmp_path):  # noqa: F811
    sim, j, clock, broker = cli
    holding(sim, j, clock)
    clock.t = T0.replace(hour=12, minute=57)
    assert run(clock, j, broker, tmp_path, argv=["--now"]) == 0  # Ivan's own --now acts
    assert sim.positions == {}


def test_the_flag_only_goes_with_now(cli, tmp_path, capsys):  # noqa: F811
    sim, j, clock, broker = cli
    with pytest.raises(SystemExit) as exc:
        run(clock, j, NoBroker(), tmp_path, argv=["--check", "--if-past-flat-by"])
    assert exc.value.code == 2
    assert "--if-past-flat-by goes with --now" in capsys.readouterr().err


def test_before_the_flat_by_no_broker_is_even_built(cli, tmp_path, monkeypatch):  # noqa: F811
    """With broker=None (the real timer), exit 6 comes before the keys and the client."""
    import pipeline.smoke_common
    import tools.broker

    def never(*a, **k):
        raise AssertionError("a broker was built before the flat-by decision")

    monkeypatch.setattr(pipeline.smoke_common, "load_env", never)
    monkeypatch.setattr(tools.broker, "AlpacaPaperBroker", never)
    sim, j, clock, broker = cli
    clock.t = T0.replace(hour=12, minute=57)
    assert run(clock, j, None, tmp_path) == fl.BEFORE_FLAT_BY


def test_on_an_early_close_a_second_before_is_still_before(cli, tmp_path):  # noqa: F811
    sim, j, clock, broker = cli
    clock.t = EARLY - timedelta(seconds=1)  # 12:54:59 on the day after Thanksgiving
    assert run(clock, j, NoBroker(), tmp_path) == fl.BEFORE_FLAT_BY


def test_on_an_early_close_the_1557_run_is_market_closed(cli, tmp_path):  # noqa: F811
    """The 15:57 run comes after the 13:00 close: exit 5, and the task's Last Run Result shows
    0x5, not the 12:57 run's result (the docs say to read the History)."""
    sim, j, clock, broker = cli
    clock.t = EARLY.replace(hour=15, minute=57)
    assert run(clock, j, NoBroker(), tmp_path) == fl.MARKET_CLOSED


def test_an_uncovered_year_is_market_closed_never_flat_by_reached(cli, tmp_path):  # noqa: F811
    """flat_by_reached fails safe to True for a year the calendar does not cover; the market
    check (exit 5) must come first, so the flag never acts on it."""
    sim, j, clock, broker = cli
    clock.t = datetime(2031, 3, 4, 15, 57, tzinfo=T0.tzinfo)  # a Tuesday, not in COVERED_YEARS
    assert run(clock, j, NoBroker(), tmp_path) == fl.MARKET_CLOSED
