"""evals.exit_check: real flat-by fills vs the flat-by bar, and the daily close vs the regular
session's (#363). Small synthetic journal entries and bars; the network is blocked."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

import evals.exit_check as ec
from evals.barcache import DAILY, MINUTE, NY, BarCache
from evals.costs import CONFIG_DIR, EXAMPLE_NAME, load_fees
from evals.source import load
from evals.trades import build
from tests.evals_helpers import DAY, trade, write_copy
from tools.config import load_limits

D = Decimal
EXAMPLE = CONFIG_DIR / EXAMPLE_NAME
TUE = date(2026, 12, 29)


def ny(hhmm: str, day: date = TUE) -> datetime:
    return datetime.combine(day, datetime.strptime(hhmm, "%H:%M").time(), tzinfo=NY)


def raw(when: datetime, o, h, low, c) -> dict:
    return {"t": when.astimezone(UTC).isoformat().replace("+00:00", "Z"), "o": str(o),
            "h": str(h), "l": str(low), "c": str(c), "v": 1000}


def flat(hhmm: str, price, day: date = TUE) -> dict:
    return raw(ny(hhmm, day), price, price, price, price)


@pytest.fixture
def cache(tmp_path) -> BarCache:
    return BarCache(tmp_path / "cache")


def scan(when: datetime) -> dict:
    return {"status": "run_day_scan", "ok": True, "at": when.isoformat(), "candidates": []}


def flattened(avg: str = "101.20", exits: list | None = None) -> list[dict]:
    """A 10-share trade (entry 100.00, stop 98.00: 2.00 a share of risk) the flatten job
    closed at `avg`, its fill at 15:56:10 New York."""
    t = trade(DAY, exits=exits or [("10", avg, "flatten")], pnl="11.80", closed_by="flatten")
    t[3]["broker_filled_at"] = "2026-12-29T15:00:10Z"  # 10:00:10 New York
    for x in t[-1]["exits"]:
        x["at"] = "2026-12-29T20:56:10Z"
    return t


def run(tmp_path, cache, entries) -> dict:
    path = write_copy(tmp_path / "copy", entries)
    source = load(path, None)
    fees = load_fees(EXAMPLE)[0]
    return ec.report(source.entries, build(source, fees).closed, cache, load_limits())


def test_a_flat_by_fill_against_the_bar_s_close_and_open(tmp_path, cache):
    cache.save(MINUTE, "NVDA", TUE, [flat("10:00", 100), raw(ny("15:55"), 101, 101.6, 100.9,
                                                              101.5)])
    rep = run(tmp_path, cache, flattened())
    [row] = rep["flat_by_fills"]
    assert (row["outcome"], row["flat_by_bar"], row["shares"], row["real"]) == (
        "checked", True, D("10"), D("101.2000"))
    assert row["close"] == {"price": D("101.5"), "per_share": D("-0.3000"),
                            "on_trade": D("-3.00"), "r": D("-0.1500")}
    assert row["open"] == {"price": D("101"), "per_share": D("0.2000"),
                           "on_trade": D("2.00"), "r": D("0.1000")}
    text = ec.render(rep)
    assert "real 101.2000 at 15:56:10; the flat-by bar starts 15:55:00" in text
    assert "close (pre-registered): 101.5, -0.3000 a share, -3.00 on the trade, -0.1500 R" \
        in text
    assert "open (sensitivity): 101, 0.2000 a share, 2.00 on the trade, 0.1000 R" in text


def test_without_a_flat_by_bar_both_use_the_last_bar_s_close(tmp_path, cache):
    cache.save(MINUTE, "NVDA", TUE, [flat("10:00", 100), raw(ny("15:54"), 101, 101.6, 100.9,
                                                              101.5)])
    [row] = run(tmp_path, cache, flattened())["flat_by_fills"]
    assert row["flat_by_bar"] is False
    assert row["close"]["price"] == row["open"]["price"] == D("101.5")


def test_only_exits_by_flatten_count_and_are_averaged(tmp_path, cache):
    cache.save(MINUTE, "NVDA", TUE, [flat("10:00", 100), flat("15:55", 101)])
    target = trade(DAY, exits=[("10", "102.00", "target")], pnl="19.80")
    mixed = flattened(exits=[("4", "101.00", "flatten"), ("6", "101.50", "flatten")])
    rep = run(tmp_path, cache, target + mixed)
    [row] = rep["flat_by_fills"]
    assert (row["shares"], row["real"]) == (D("10"), D("101.3000"))


def test_bars_missing_are_named_and_the_command_exits_3(tmp_path, cache, capsys):
    path = write_copy(tmp_path / "copy", flattened())
    code = ec.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
                    str(cache.root)])
    text = capsys.readouterr().out
    assert code == 3, text
    assert "NVDA 10 shares, real 101.2000 at 15:56:10: bars missing" in text
    assert "Missing from the bar cache: 1 files" in text


def spy_day(cache, daily: str, day: date = TUE) -> None:
    cache.save(DAILY, "SPY", day, [raw(datetime.combine(day, datetime.min.time(), tzinfo=NY),
                                       daily, daily, daily, daily)])
    cache.save(MINUTE, "SPY", day, [flat("15:58", "500.00", day), flat("15:59", "500.05", day),
                                    flat("16:00", "501.00", day)])


def test_the_daily_close_against_the_15_59_bar_and_the_bar_after_the_session(tmp_path, cache):
    spy_day(cache, "500.10")
    rep = run(tmp_path, cache, [scan(ny("10:00"))])
    [row] = rep["daily_closes"]
    assert (row["regular_at"], row["regular_close"], row["vs_regular"]) == (
        ny("15:59"), D("500.05"), D("0.05"))
    assert (row["after_at"], row["after_close"], row["vs_after"]) == (
        ny("16:00"), D("501.00"), D("-0.90"))
    assert row["nearer_after"] is False
    assert (rep["max_abs_vs_regular"], rep["nearer_after"]) == (D("0.05"), 0)
    text = ec.render(rep)
    assert ("2026-12-29 daily 500.10: 15:59 close 500.05 (diff 0.05), after the session "
            "16:00 501.00 (diff -0.90)") in text
    assert "(no trade closed by the flatten job)" in text


def test_a_daily_close_nearer_the_bar_after_the_session_is_flagged(tmp_path, cache):
    spy_day(cache, "500.90")
    rep = run(tmp_path, cache, [scan(ny("10:00"))])
    assert rep["daily_closes"][0]["nearer_after"] is True and rep["nearer_after"] == 1
    assert "NEARER THE BAR AFTER THE SESSION" in ec.render(rep)


def test_only_counted_days_are_checked(tmp_path, cache):
    spy_day(cache, "500.10")
    spy_day(cache, "500.10", TUE + timedelta(days=1))
    rep = run(tmp_path, cache, [scan(ny("09:40")), scan(ny("10:00", TUE + timedelta(days=1)))])
    assert [r["day"] for r in rep["daily_closes"]] == [TUE + timedelta(days=1)]


def test_the_command_writes_json_and_exits_0(tmp_path, cache, capsys):
    spy_day(cache, "500.10")
    cache.save(MINUTE, "NVDA", TUE, [flat("10:00", 100), flat("15:55", 101)])
    path = write_copy(tmp_path / "copy", [scan(ny("10:00"))] + flattened())
    out = tmp_path / "out" / "check.json"
    code = ec.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
                    str(cache.root), "--json", str(out)])
    assert code == 0, capsys.readouterr().out
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["flat_by_fills"][0]["close"]["per_share"] == "0.2000"
    assert data["daily_closes"][0]["vs_regular"] == "0.05" and data["missing"] == []


def test_a_bad_symbol_is_refused(tmp_path, cache, capsys):
    path = write_copy(tmp_path / "copy", [scan(ny("10:00"))])
    assert ec.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
                    str(cache.root), "--symbol", "../x"]) == 2
    assert "not a symbol the cache can hold" in capsys.readouterr().err


def test_a_late_or_overnight_flatten_fill_is_labelled(tmp_path, cache):
    cache.save(MINUTE, "NVDA", TUE, [flat("10:00", 100), flat("15:55", 101)])
    late = flattened()
    for x in late[-1]["exits"]:
        x["at"] = "2026-12-29T20:58:30Z"  # 15:58:30, more than 2 minutes after the flat-by
    rep = run(tmp_path / "late", cache, late)
    assert rep["flat_by_fills"][0]["label"] == "filled more than 2 minutes after the flat-by"
    assert "(FILLED MORE THAN 2 MINUTES AFTER THE FLAT-BY)" in ec.render(rep)
    on_time = run(tmp_path / "on_time", cache, flattened())
    assert on_time["flat_by_fills"][0]["label"] is None
    held = flattened()
    held[3]["broker_filled_at"] = "2026-12-28T15:00:10Z"  # filled the day before
    rep = run(tmp_path / "held", cache, held)
    assert rep["flat_by_fills"][0]["label"] == "held overnight"


def test_no_bar_after_the_session_and_a_missing_daily_bar(tmp_path, cache):
    cache.save(DAILY, "SPY", TUE, [raw(datetime.combine(TUE, datetime.min.time(), tzinfo=NY),
                                       "500.10", "500.10", "500.10", "500.10")])
    cache.save(MINUTE, "SPY", TUE, [flat("15:59", "500.05")])
    wed = TUE + timedelta(days=1)
    cache.save(MINUTE, "SPY", wed, [flat("15:59", "500.05", wed)])
    rep = run(tmp_path, cache, [scan(ny("10:00")), scan(ny("10:00", wed))])
    [row] = rep["daily_closes"]
    assert (row["after_at"], row["vs_after"], row["nearer_after"]) == (None, None, False)
    assert "no bar after the session in the cache" in ec.render(rep)
    assert rep["missing"] == [(DAILY, "SPY", wed)]
