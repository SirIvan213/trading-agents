"""The bar cache, the bars fetcher, MAE / MFE and the buy-and-hold benchmarks (#334, Phase 6
PR 3). Small synthetic bars shaped like Alpaca's replies; the network is blocked and the
fetcher is a fake."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

import evals.bars as eb
import evals.benchmarks as bm
from evals.barcache import (
    DAILY,
    MINUTE,
    NY,
    BarCache,
    MissingBars,
    parse,
    previous_session,
)
from evals.costs import CONFIG_DIR, EXAMPLE_NAME, load_fees
from evals.excursion import excursion
from evals.source import EvalsError
from tests.evals_helpers import DAY, trade, write_copy

D = Decimal
EXAMPLE = CONFIG_DIR / EXAMPLE_NAME
TUE = date(2026, 12, 29)


def raw(when: datetime, o, h, low, c, v: int = 100) -> dict:
    return {"t": when.astimezone(UTC).isoformat().replace("+00:00", "Z"), "o": o, "h": h,
            "l": low, "c": c, "v": v}


def minutes(day: date, start: str, prices: list[tuple]) -> list[dict]:
    """1-minute bars from `start` (HH:MM, New York), one per (o, h, l, c)."""
    t0 = datetime.combine(day, datetime.strptime(start, "%H:%M").time(), tzinfo=NY)
    return [raw(t0 + timedelta(minutes=n), *p) for n, p in enumerate(prices)]


def daily(day: date, close) -> dict:
    return raw(datetime.combine(day, datetime.min.time(), tzinfo=NY), close, close, close,
               close)


@pytest.fixture
def cache(tmp_path) -> BarCache:
    return BarCache(tmp_path / "cache")


# ---- the cache -----------------------------------------------------------------------

def test_the_cache_round_trips_and_keeps_the_regular_session_only(cache):
    bars = (minutes(TUE, "09:29", [(10, 10, 10, 10)])
            + minutes(TUE, "09:30", [(10, 11, 9, 10.5), (10.5, 12, 10, 11)])
            + minutes(TUE, "16:00", [(11, 11, 11, 11)]))
    cache.save(MINUTE, "nvda", TUE, bars)
    got = cache.minute("NVDA", TUE)
    assert [b.ts.strftime("%H:%M") for b in got] == ["09:30", "09:31"]
    assert got[1].high == D("12") and got[0].ts.tzinfo is not None
    assert cache.path(MINUTE, "NVDA", TUE).relative_to(cache.root).parts == (
        "sip", "1Min", "NVDA", "2026-12-29.json")


def test_missing_bars_name_what_is_missing(cache):
    with pytest.raises(MissingBars) as e:
        cache.minute("SPY", TUE)
    assert (e.value.timeframe, e.value.symbol, e.value.day) == (MINUTE, "SPY", TUE)


@pytest.mark.parametrize("symbol", ["../x", "a/b", "", "TOOLONGSYMBOL", "X Y", None])
def test_only_symbols_become_cache_paths(cache, symbol):
    with pytest.raises(EvalsError):
        cache.path(MINUTE, symbol, TUE)


@pytest.mark.parametrize("bad", [
    [{"t": "2026-12-29T15:00:00Z", "o": 1, "h": 1, "l": 1}],  # no close
    [{"t": "not a time", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}],
    [{"t": "2026-12-29T15:00:00Z", "o": 1, "h": 0.5, "l": 1, "c": 1, "v": 1}],  # h < l
    [{"t": "2026-12-29T15:00:00Z", "o": 1, "h": 1, "l": 0, "c": 1, "v": 1}],  # l = 0
    {"bars": []},
])
def test_a_malformed_bar_is_refused_and_never_cached(cache, bad):
    with pytest.raises(EvalsError):
        parse(bad)
    with pytest.raises(EvalsError):
        cache.save(MINUTE, "SPY", TUE, bad)
    assert not cache.has(MINUTE, "SPY", TUE)


def test_the_previous_session_skips_weekends_and_holidays():
    assert previous_session(TUE) == date(2026, 12, 28)
    assert previous_session(date(2026, 12, 28)) == date(2026, 12, 24)  # Christmas, weekend


def test_a_holiday_has_no_minute_bars_to_read(cache):
    assert cache.minute("SPY", date(2026, 12, 25)) == []


# ---- MAE / MFE -----------------------------------------------------------------------

def test_mae_and_mfe_over_the_bars_the_trade_held(cache):
    cache.save(MINUTE, "NVDA", TUE, minutes(TUE, "10:00", [
        (100, 100.5, 95, 100),  # before the fill: left out
        (100, 101, 99, 100.5),  # the fill's bar
        (100.5, 103, 98.5, 102),
        (102, 104, 101, 103),  # the exit's bar
        (103, 110, 90, 105)]))  # after the exit: left out
    bars = cache.minute("NVDA", TUE)
    start = datetime(2026, 12, 29, 10, 1, 20, tzinfo=NY)
    end = datetime(2026, 12, 29, 10, 3, 40, tzinfo=NY)
    x = excursion(bars, D("100.00"), D("2.00"), start, end)
    assert x["bars"] == 3 and (x["low"], x["high"]) == (D("98.5"), D("104"))
    assert x["mae_r"] == D("0.7500") and x["mfe_r"] == D("2.0000")
    assert excursion(bars, D("100"), D("0"), start, end) is None
    assert excursion(bars, D("100"), D("2"), end, start) is None
    assert excursion([], D("100"), D("2"), start, end) is None


# ---- the benchmarks ------------------------------------------------------------------

def test_h1_close_to_close_on_the_same_capital(cache):
    missing = bm.Missing()
    cache.save(DAILY, "SPY", date(2026, 12, 28), [daily(date(2026, 12, 28), 500)])
    cache.save(DAILY, "SPY", TUE, [daily(TUE, 505)])
    got = bm.h1_close_to_close(cache, [TUE, date(2026, 12, 30)], D("5000"), missing)
    assert got == {TUE: D("50.00")}  # 5000 x 1%
    assert missing.items == {(DAILY, "SPY", date(2026, 12, 30))}


def test_h1_intraday_from_the_window_start_to_the_flat_by(cache):
    cache.save(MINUTE, "SPY", TUE, minutes(TUE, "09:44", [(499, 499, 499, 499),
                                                         (500, 500, 500, 500)])
               + minutes(TUE, "15:53", [(502, 502, 502, 502), (502, 503, 502, 503),
                                        (510, 510, 510, 510)]))
    got = bm.h1_intraday(cache, [TUE], D("5000"), datetime.strptime("09:45", "%H:%M").time(),
                         datetime.strptime("15:55", "%H:%M").time(), bm.Missing())
    assert got == {TUE: D("30.00")}  # 500 at 09:45 to 503 (the 15:54 bar's close)


def test_h2_holds_the_same_shares_to_the_flat_by(cache):
    cache.save(MINUTE, "NVDA", TUE, minutes(TUE, "15:54", [(101, 101.5, 100.5, 101.5),
                                                          (90, 90, 90, 90)]))
    row = {"day": TUE, "symbol": "NVDA", "fill_avg": D("100.02"), "filled_qty": 10}
    fees = load_fees(EXAMPLE)[0]
    h2 = bm.h2_same_symbol(row, cache, datetime.strptime("15:55", "%H:%M").time(), fees,
                           bm.Missing())
    assert h2 == D("14.80") - D("0.04")  # 10 x (101.50 - 100.02), minus the sell's fees


def full_cache(cache):
    cache.save(DAILY, "SPY", date(2026, 12, 28), [daily(date(2026, 12, 28), 500)])
    cache.save(DAILY, "SPY", TUE, [daily(TUE, 495)])
    cache.save(MINUTE, "SPY", TUE, minutes(TUE, "09:45", [(500, 500, 500, 500)])
               + minutes(TUE, "15:54", [(498, 498, 498, 498)]))
    cache.save(MINUTE, "NVDA", TUE, minutes(TUE, "10:00", [(100, 101, 99, 100.5),
                                                          (100.5, 102.5, 100, 102)])
               + minutes(TUE, "15:54", [(101, 101, 101, 101)]))


def copy_with_trade(tmp_path):
    t = trade(DAY, fill="100.00", exits=[("10", "102.00", "target")], pnl="20.00")
    t[3]["broker_filled_at"] = "2026-12-29T15:00:10Z"  # 10:00:10 New York
    t[-1]["exits"][0]["at"] = "2026-12-29T15:01:30Z"
    start = {"status": "run_day_start", "day": "2026-12-29", "at": DAY.isoformat()}
    return write_copy(tmp_path / "copy", [start] + t)


def test_the_report_puts_the_agent_against_spy_and_the_same_shares(tmp_path, cache, capsys):
    full_cache(cache)
    path = copy_with_trade(tmp_path)
    out = tmp_path / "out" / "b.json"
    code = bm.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
                    str(cache.root), "--json", str(out)])
    assert code == 0
    text = capsys.readouterr().out
    assert "agent net P&L 19.96 vs H1 SPY close-to-close -50.00" in text
    assert "MAE 0.5000, MFE 1.2500" in text  # fill 100.00, low 99, high 102.5, 2.00 a share
    assert "H2 9.96" in text  # 10 x (101 - 100) - 0.04 fees (SEC 0.03, TAF 0.01)
    assert "H1 intraday, 09:45 to the flat-by (diagnostic): -20.00" in text  # 500 to 498
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["h1_by_day"] == {"2026-12-29": "-50.00"} and data["missing"] == []


def test_the_report_lists_missing_bars_and_exits_3(tmp_path, cache, capsys):
    path = copy_with_trade(tmp_path)
    code = bm.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
                    str(cache.root)])
    assert code == 3 and "Fetch with python -m evals.bars --fetch" in capsys.readouterr().out


# ---- the fetcher ---------------------------------------------------------------------

class FakeFetcher:
    def __init__(self, replies):
        self.replies, self.calls = replies, []

    def bars(self, symbol, start, end, timeframe):
        self.calls.append((symbol, timeframe, start, end))
        return self.replies(symbol, timeframe)


def test_needs_cover_trades_spy_and_the_previous_close(tmp_path):
    path = copy_with_trade(tmp_path)
    from evals.source import load
    from evals.trades import build
    src = load(path)
    led = build(src, load_fees(EXAMPLE)[0])
    assert eb.needs(src.entries, led.closed) == [
        (DAILY, "SPY", date(2026, 12, 28)), (DAILY, "SPY", TUE),
        (MINUTE, "NVDA", TUE), (MINUTE, "SPY", TUE)]


def test_without_fetch_nothing_is_requested(tmp_path, cache, capsys):
    path = copy_with_trade(tmp_path)
    fake = FakeFetcher(lambda s, tf: [])
    code = eb.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
                    str(cache.root)], fetcher=fake)
    assert code == 3 and fake.calls == []
    out = capsys.readouterr().out
    assert "4 bar files needed, 4 missing" in out and "Nothing fetched" in out


def test_fetch_writes_what_is_missing_once(tmp_path, cache, capsys):
    path = copy_with_trade(tmp_path)

    def replies(symbol, tf):
        if tf == DAILY:  # one reply for the range, split into one file per day
            return [daily(date(2026, 12, 28), 500), daily(TUE, 495)]
        return minutes(TUE, "10:00", [(100, 101, 99, 100.5)])
    fake = FakeFetcher(replies)
    args = ["--journal", str(path), "--config", str(EXAMPLE), "--cache", str(cache.root),
            "--fetch"]
    assert eb.main(args, fetcher=fake) == 0
    assert sorted((c[0], c[1]) for c in fake.calls) == [("NVDA", MINUTE), ("SPY", DAILY),
                                                         ("SPY", MINUTE)]
    assert cache.close("SPY", date(2026, 12, 28)) == D("500")
    assert eb.main(args, fetcher=fake) == 0 and len(fake.calls) == 3  # all cached now
    assert "0 missing" in capsys.readouterr().out


def test_a_session_day_without_a_daily_bar_is_cached_empty(cache):
    fake = FakeFetcher(lambda s, tf: [daily(TUE, 495)])
    eb.fetch_missing(cache, [(DAILY, "SPY", date(2026, 12, 28)), (DAILY, "SPY", TUE)], fake)
    assert cache.has(DAILY, "SPY", date(2026, 12, 28))
    with pytest.raises(EvalsError, match="no daily bar"):
        cache.close("SPY", date(2026, 12, 28))


def test_a_failed_fetch_exits_1(tmp_path, cache, capsys):
    path = copy_with_trade(tmp_path)

    def fail(symbol, tf):
        raise RuntimeError("HTTP 403")
    code = eb.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
                    str(cache.root), "--fetch"], fetcher=FakeFetcher(fail))
    assert code == 1 and "HTTP 403" in capsys.readouterr().err


def test_the_alpaca_fetcher_paces_and_retries_once_after_429(monkeypatch):
    calls, sleeps = [], []

    def fake_fetch(symbol, start, end, timeframe, feed, opener):
        calls.append((symbol, timeframe, feed))
        if len(calls) == 1:
            raise RuntimeError("HTTP 429 too many requests")
        return {"bars": [{"t": "x"}]}
    monkeypatch.setattr(eb, "fetch_bars", fake_fetch)
    clock = iter([0.0, 0.0, 0.1, 0.1, 0.2]).__next__
    f = eb.AlpacaFetcher("sip", sleep=sleeps.append, clock=clock, min_interval_s=0.35)
    assert f.bars("SPY", DAY, DAY, MINUTE) == [{"t": "x"}]
    assert calls == [("SPY", MINUTE, "sip")] * 2 and f.requests == 2
    assert sleeps[0] == eb.RETRY_WAIT_S


def test_the_alpaca_fetcher_raises_other_errors(monkeypatch):
    def fake_fetch(*a, **k):
        raise RuntimeError("HTTP 403 forbidden")
    monkeypatch.setattr(eb, "fetch_bars", fake_fetch)
    with pytest.raises(RuntimeError, match="403"):
        eb.AlpacaFetcher("sip", sleep=lambda s: None).bars("SPY", DAY, DAY, MINUTE)
