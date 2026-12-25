"""The bar cache, the bars fetcher, MAE / MFE and the buy-and-hold benchmarks (#334, Phase 6
PR 3). Small synthetic bars shaped like Alpaca's replies; the network is blocked and the
fetcher is a fake."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

import evals.barcache as barcache
import evals.bars as eb
import evals.benchmarks as bm
from evals.barcache import (
    DAILY,
    DEFAULT_CACHE,
    MINUTE,
    NY,
    BarCache,
    MissingBars,
    check_symbol,
    flat_by_time,
    parse,
    previous_session,
)
from evals.costs import CONFIG_DIR, EXAMPLE_NAME, load_fees
from evals.excursion import excursion
from evals.source import REPO, EvalsError, load
from evals.trades import build
from tests.evals_helpers import DAY, trade, write_copy
from tools.config import load_limits

D = Decimal
EXAMPLE = CONFIG_DIR / EXAMPLE_NAME
TUE = date(2026, 12, 29)
EARLY = date(2026, 11, 27)  # the day after Thanksgiving: the session ends at 13:00
AFTER = datetime(2026, 12, 30, 12, 0, tzinfo=NY)  # "now" once TUE is over


def limits():
    """The example limits (tests/config_guard): entry window 09:45-15:30, flat-by 15:55,
    account cash 5000.00."""
    return load_limits()


def raw(when: datetime, o, h, low, c, v: int = 100) -> dict:
    return {"t": when.astimezone(UTC).isoformat().replace("+00:00", "Z"), "o": o, "h": h,
            "l": low, "c": c, "v": v}


def minutes(day: date, start: str, prices: list[tuple]) -> list[dict]:
    """1-minute bars from `start` (HH:MM, New York), one per (o, h, l, c)."""
    t0 = datetime.combine(day, datetime.strptime(start, "%H:%M").time(), tzinfo=NY)
    return [raw(t0 + timedelta(minutes=n), *p) for n, p in enumerate(prices)]


def flat(price) -> tuple:
    return (price, price, price, price)


def daily(day: date, close) -> dict:
    return raw(datetime.combine(day, datetime.min.time(), tzinfo=NY), close, close, close,
               close)


def ny(day: date, hhmm: str, second: int = 0) -> datetime:
    return datetime.combine(day, datetime.strptime(hhmm, "%H:%M").time(),
                            tzinfo=NY).replace(second=second)


@pytest.fixture
def cache(tmp_path) -> BarCache:
    return BarCache(tmp_path / "cache")


# ---- the cache -----------------------------------------------------------------------

def test_the_cache_round_trips_and_keeps_the_regular_session_only(cache):
    bars = (minutes(TUE, "09:29", [flat(10)])
            + minutes(TUE, "09:30", [(10, 11, 9, 10.5), (10.5, 12, 10, 11)])
            + minutes(TUE, "16:00", [flat(11)]))
    cache.save(MINUTE, "nvda", TUE, bars)
    got = cache.minute("NVDA", TUE)
    assert [b.ts.strftime("%H:%M") for b in got] == ["09:30", "09:31"]
    assert got[1].high == D("12") and got[0].ts.tzinfo is not None
    assert cache.path(MINUTE, "NVDA", TUE).relative_to(cache.root).parts == (
        "sip", "1Min", "NVDA", "2026-12-29.json")


def test_a_save_is_atomic_and_leaves_no_temporary_file(cache, monkeypatch):
    cache.save(MINUTE, "SPY", TUE, minutes(TUE, "10:00", [flat(500)]))
    folder = cache.path(MINUTE, "SPY", TUE).parent
    assert [p.name for p in folder.iterdir()] == ["2026-12-29.json"]

    def broken(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(barcache.os, "replace", broken)
    with pytest.raises(OSError):
        cache.save(MINUTE, "SPY", date(2026, 12, 30), minutes(TUE, "10:00", [flat(500)]))
    assert [p.name for p in folder.iterdir()] == ["2026-12-29.json"]  # no temp, no file


def test_missing_bars_name_what_is_missing(cache):
    with pytest.raises(MissingBars) as e:
        cache.minute("SPY", TUE)
    assert (e.value.timeframe, e.value.symbol, e.value.day) == (MINUTE, "SPY", TUE)


@pytest.mark.parametrize("symbol", ["../x", "a/b", "", "TOOLONGSYMBOL", "X Y", None,
                                    "CON", "nul", "COM1", "LPT9", "AUX.A", "BRK.", "X-"])
def test_only_symbols_become_cache_paths(cache, symbol):
    with pytest.raises(EvalsError):
        cache.path(MINUTE, symbol, TUE)


@pytest.mark.parametrize("symbol", ["BRK.B", "BF-B", "SPY", "COMP", "CONX"])
def test_class_shares_and_names_like_devices_are_symbols(symbol):
    assert check_symbol(symbol.lower()) == symbol


def test_a_cache_inside_the_repo_must_be_under_evals_cache(tmp_path):
    with pytest.raises(EvalsError, match="evals/cache"):
        BarCache(REPO / "evals" / "elsewhere")
    with pytest.raises(EvalsError, match="evals/cache"):
        BarCache(REPO / "docs")
    assert BarCache(DEFAULT_CACHE / "sub").root == DEFAULT_CACHE / "sub"  # not created
    assert BarCache(tmp_path / "c").root == tmp_path / "c"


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


def test_the_flat_by_is_12_55_on_an_early_close():
    assert flat_by_time(TUE, limits()) == ny(TUE, "15:55")
    assert flat_by_time(EARLY, limits()) == ny(EARLY, "12:55")


# ---- MAE / MFE -----------------------------------------------------------------------

def test_mae_and_mfe_over_the_bars_the_trade_held(cache):
    cache.save(MINUTE, "NVDA", TUE, minutes(TUE, "10:00", [
        (100, 100.5, 95, 100),  # before the fill: left out
        (100, 101, 99, 100.5),  # the fill's bar
        (100.5, 103, 98.5, 102),
        (102, 104, 101, 103),  # the exit's bar
        (103, 110, 90, 105)]))  # after the exit: left out
    bars = cache.minute("NVDA", TUE)
    start = ny(TUE, "10:01", 20)
    end = ny(TUE, "10:03", 40)
    x = excursion(bars, D("100.00"), D("2.00"), start, end)
    assert x["bars"] == 3 and (x["low"], x["high"]) == (D("98.5"), D("104"))
    assert x["mae_r"] == D("0.7500") and x["mfe_r"] == D("2.0000")
    assert excursion(bars, D("100"), D("0"), start, end) is None
    assert excursion(bars, D("100"), D("2"), end, start) is None
    assert excursion([], D("100"), D("2"), start, end) is None


# ---- the counted days ----------------------------------------------------------------

def scan(when: datetime, symbol: str = "NVDA") -> dict:
    return {"status": "run_day_scan", "at": when.isoformat(), "symbols": [symbol]}


def test_only_days_with_a_scan_in_the_entry_window_count():
    mon = date(2026, 12, 28)
    entries = [
        {"status": "run_day_start", "at": ny(date(2026, 12, 22), "09:00").isoformat()},
        # 12-22: held at the start-of-day check, no scan
        {"status": "run_day_start", "at": ny(date(2026, 12, 23), "09:00").isoformat()},
        scan(ny(date(2026, 12, 23), "09:40")),  # 12-23: STOP before the window, no cycle
        scan(ny(mon, "09:45")),  # at the window start: counts
        scan(ny(TUE, "11:00")), scan(ny(TUE, "12:00")),  # counted once
        scan(ny(date(2026, 12, 26), "10:00")),  # a Saturday: no session
        {"status": "run_day_scan", "at": "not a time"},
        {"status": "approved_not_sent", "at": ny(date(2026, 12, 30), "10:00").isoformat()},
    ]
    assert bm.active_days(entries, limits()) == [mon, TUE]


# ---- the benchmarks ------------------------------------------------------------------

def test_h1_close_to_close_on_the_same_capital(cache):
    missing = bm.Missing()
    cache.save(DAILY, "SPY", date(2026, 12, 28), [daily(date(2026, 12, 28), 500)])
    cache.save(DAILY, "SPY", TUE, [daily(TUE, 505)])
    got = bm.h1_close_to_close(cache, [TUE, date(2026, 12, 30)], D("5000"), missing)
    assert got == {TUE: D("50.00")}  # 5000 x 1%
    assert missing.items == {(DAILY, "SPY", date(2026, 12, 30))}


def test_h1_intraday_from_the_window_start_to_the_flat_by_bar(cache):
    cache.save(MINUTE, "SPY", TUE, minutes(TUE, "09:44", [flat(499), flat(500)])
               + minutes(TUE, "15:53", [flat(502), flat(503), flat(510), flat(520)]))
    got = bm.h1_intraday(cache, [TUE], D("5000"), limits(), bm.Missing())
    assert got == {TUE: D("100.00")}  # 500 at 09:45 to 510, the 15:55 bar's close


def test_h1_intraday_without_a_flat_by_bar_uses_the_last_bar_before_it(cache):
    cache.save(MINUTE, "SPY", TUE, minutes(TUE, "09:45", [flat(500)])
               + minutes(TUE, "15:53", [flat(502), flat(503)]))
    got = bm.h1_intraday(cache, [TUE], D("5000"), limits(), bm.Missing())
    assert got == {TUE: D("30.00")}  # 500 to 503, the 15:54 bar's close


def test_h1_intraday_on_an_early_close_ends_at_12_55(cache):
    cache.save(MINUTE, "SPY", EARLY, minutes(EARLY, "09:45", [flat(500)])
               + minutes(EARLY, "12:55", [flat(505), flat(530)]))
    got = bm.h1_intraday(cache, [EARLY], D("5000"), limits(), bm.Missing())
    assert got == {EARLY: D("50.00")}


def h2_row(day: date, filled_at: datetime) -> dict:
    return {"day": day, "symbol": "NVDA", "fill_avg": D("100.02"), "filled_qty": 10,
            "filled_at": filled_at}


def test_h2_holds_the_same_shares_to_the_flat_by_bar(cache):
    cache.save(MINUTE, "NVDA", TUE, minutes(TUE, "15:54", [(90, 90, 90, 90),
                                                          (101, 101.5, 100.5, 101.5),
                                                          flat(520)]))  # a bar after
    fees = load_fees(EXAMPLE)[0]
    h2 = bm.h2_same_symbol(h2_row(TUE, ny(TUE, "10:00", 10)), cache, limits(), fees,
                           bm.Missing())
    assert h2 == D("14.80") - D("0.04")  # 10 x (101.50 - 100.02), minus the sell's fees


def test_h2_needs_an_exit_bar_after_the_fill(cache):
    cache.save(MINUTE, "NVDA", TUE, minutes(TUE, "15:50", [flat(100)]))
    fees = load_fees(EXAMPLE)[0]
    late = h2_row(TUE, ny(TUE, "15:51", 5))  # filled after the last bar before the flat-by
    assert bm.h2_same_symbol(late, cache, limits(), fees, bm.Missing()) is None


def test_h2_on_an_early_close_exits_at_12_55(cache):
    cache.save(MINUTE, "NVDA", EARLY, minutes(EARLY, "12:54", [flat(99), flat(101),
                                                              flat(200)]))
    fees = load_fees(EXAMPLE)[0]
    h2 = bm.h2_same_symbol(h2_row(EARLY, ny(EARLY, "10:00")), cache, limits(), fees,
                           bm.Missing())
    assert h2 == D("9.80") - D("0.04")  # 10 x (101 - 100.02) at the 12:55 bar


def full_cache(cache):
    cache.save(DAILY, "SPY", date(2026, 12, 28), [daily(date(2026, 12, 28), 500)])
    cache.save(DAILY, "SPY", TUE, [daily(TUE, 495)])
    cache.save(MINUTE, "SPY", TUE, minutes(TUE, "09:45", [flat(500)])
               + minutes(TUE, "15:54", [flat(498)]))
    cache.save(MINUTE, "NVDA", TUE, minutes(TUE, "10:00", [(100, 101, 99, 100.5),
                                                          (100.5, 102.5, 100, 102)])
               + minutes(TUE, "15:54", [flat(101)]))


def copy_with_trade(tmp_path, *, scanned: bool = True, broker_time: bool = True):
    t = trade(DAY, fill="100.00", exits=[("10", "102.00", "target")], pnl="20.00")
    if broker_time:
        t[3]["broker_filled_at"] = "2026-12-29T15:00:10Z"  # 10:00:10 New York
    t[-1]["exits"][0]["at"] = "2026-12-29T15:01:30Z"
    start = {"status": "run_day_start", "day": "2026-12-29", "at": DAY.isoformat()}
    head = [start, scan(DAY)] if scanned else [start]
    return write_copy(tmp_path / "copy", head + t)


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
    assert "H1 intraday, entry-window start to the flat-by (diagnostic): -20.00" in text
    assert "price return, no dividends" in text and "left out" not in text
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["h1_by_day"] == {"2026-12-29": "-50.00"} and data["missing"] == []
    assert data["trades"][0]["filled_at_from"] == "broker"


def test_a_trade_on_a_day_that_does_not_count_is_reported_apart(tmp_path, cache, capsys):
    full_cache(cache)
    path = copy_with_trade(tmp_path, scanned=False)
    out = tmp_path / "out" / "b.json"
    assert bm.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
                    str(cache.root), "--json", str(out)]) == 0
    text = capsys.readouterr().out
    assert "Counted days 0" in text and "agent net P&L 0.00 vs H1 SPY close-to-close 0.00" \
        in text
    assert "left out: 1 agent trades (net 19.96) on days that do not count" in text
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["outside_days"] == {"trades": 1, "net_pnl": "19.96"}


def test_without_a_broker_fill_time_the_journal_time_is_flagged(tmp_path):
    path = copy_with_trade(tmp_path, broker_time=False)
    row = build(load(path), load_fees(EXAMPLE)[0]).closed[0]
    assert row["filled_at_from"] == "journal" and row["filled_at"] == DAY + timedelta(
        seconds=5)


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
    src = load(path)
    led = build(src, load_fees(EXAMPLE)[0])
    assert eb.needs(src.entries, led.closed, limits()) == [
        (DAILY, "SPY", date(2026, 12, 28)), (DAILY, "SPY", TUE),
        (MINUTE, "NVDA", TUE), (MINUTE, "SPY", TUE)]


def test_needs_leave_out_spy_on_a_day_that_does_not_count(tmp_path):
    path = copy_with_trade(tmp_path, scanned=False)
    src = load(path)
    led = build(src, load_fees(EXAMPLE)[0])
    assert eb.needs(src.entries, led.closed, limits()) == [(MINUTE, "NVDA", TUE)]


def args_for(path, cache, *more):
    return ["--journal", str(path), "--config", str(EXAMPLE), "--cache", str(cache.root),
            *more]


def test_without_fetch_nothing_is_requested(tmp_path, cache, capsys):
    path = copy_with_trade(tmp_path)
    fake = FakeFetcher(lambda s, tf: [])
    code = eb.main(args_for(path, cache), fetcher=fake, now=AFTER)
    assert code == 3 and fake.calls == []
    out = capsys.readouterr().out
    assert "4 bar files needed, 4 missing" in out and "Nothing fetched" in out


def daily_and_minutes(symbol, tf):
    if tf == DAILY:  # one reply for the range, split into one file per day
        return [daily(date(2026, 12, 28), 500), daily(TUE, 495)]
    return minutes(TUE, "10:00", [(100, 101, 99, 100.5)])


def test_fetch_writes_what_is_missing_once(tmp_path, cache, capsys):
    path = copy_with_trade(tmp_path)
    fake = FakeFetcher(daily_and_minutes)
    args = args_for(path, cache, "--fetch")
    assert eb.main(args, fetcher=fake, now=AFTER) == 0
    assert sorted((c[0], c[1]) for c in fake.calls) == [("NVDA", MINUTE), ("SPY", DAILY),
                                                         ("SPY", MINUTE)]
    assert cache.close("SPY", date(2026, 12, 28)) == D("500")
    assert eb.main(args, fetcher=fake, now=AFTER) == 0 and len(fake.calls) == 3
    assert "0 missing" in capsys.readouterr().out


def test_a_day_not_over_yet_is_never_fetched(tmp_path, cache, capsys):
    path = copy_with_trade(tmp_path)
    fake = FakeFetcher(daily_and_minutes)
    code = eb.main(args_for(path, cache, "--fetch"), fetcher=fake, now=DAY)
    out = capsys.readouterr().out
    assert "never fetched before the day is over" in out and "Still missing: 3" in out
    assert code == 3  # TUE's files stay missing; only Monday's daily close was fetched
    assert [(c[0], c[1]) for c in fake.calls] == [("SPY", DAILY)]
    assert cache.has(DAILY, "SPY", date(2026, 12, 28))
    assert not cache.has(DAILY, "SPY", TUE) and not cache.has(MINUTE, "NVDA", TUE)


def test_fetch_missing_skips_today_and_later(cache):
    fake = FakeFetcher(daily_and_minutes)
    wanted = [(MINUTE, "SPY", TUE), (DAILY, "SPY", TUE), (DAILY, "SPY", date(2026, 12, 30))]
    assert eb.fetch_missing(cache, wanted, fake, TUE) == 0
    assert fake.calls == [] and not cache.root.exists()


def test_a_session_day_without_a_daily_bar_stays_missing(cache):
    fake = FakeFetcher(lambda s, tf: [daily(TUE, 495)])
    wanted = [(DAILY, "SPY", date(2026, 12, 28)), (DAILY, "SPY", TUE)]
    assert eb.fetch_missing(cache, wanted, fake, AFTER.date()) == 1
    assert cache.has(DAILY, "SPY", TUE)
    assert not cache.has(DAILY, "SPY", date(2026, 12, 28))  # asked for again next time


def test_an_empty_minute_reply_for_a_session_day_stays_missing(cache):
    fake = FakeFetcher(lambda s, tf: [])
    wanted = [(MINUTE, "OLD", TUE), (MINUTE, "OLD", date(2026, 12, 25))]  # 12-25: holiday
    assert eb.fetch_missing(cache, wanted, fake, AFTER.date()) == 1
    assert not cache.has(MINUTE, "OLD", TUE)  # renamed or delisted: reported, never cached
    assert cache.has(MINUTE, "OLD", date(2026, 12, 25))  # no session: nothing to fetch
    assert len(fake.calls) == 1


def test_a_cache_write_failure_exits_1(tmp_path, cache, capsys, monkeypatch):
    path = copy_with_trade(tmp_path)

    def full(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(BarCache, "save", full)
    code = eb.main(args_for(path, cache, "--fetch"), fetcher=FakeFetcher(daily_and_minutes),
                   now=AFTER)
    assert code == 1 and "disk full" in capsys.readouterr().err


def test_a_trade_held_overnight_needs_both_days_and_gets_no_h2(tmp_path, cache):
    fees = load_fees(EXAMPLE)[0]
    row = {**h2_row(TUE, ny(date(2026, 12, 28), "15:00")), "exited_at": ny(TUE, "10:00"),
           "risk_per_share": D("2")}
    assert bm.overnight(row) and not bm.overnight(h2_row(TUE, ny(TUE, "10:00")))
    assert eb.needs([], [row], limits()) == [(MINUTE, "NVDA", date(2026, 12, 28)),
                                             (MINUTE, "NVDA", TUE)]
    cache.save(MINUTE, "NVDA", TUE, minutes(TUE, "15:55", [flat(101)]))
    assert bm.h2_same_symbol(row, cache, limits(), fees, bm.Missing()) is None
    assert bm.trade_excursion(row, cache, bm.Missing()) is None


def test_a_failed_fetch_exits_1(tmp_path, cache, capsys):
    path = copy_with_trade(tmp_path)

    def fail(symbol, tf):
        raise RuntimeError("HTTP 403")
    code = eb.main(args_for(path, cache, "--fetch"), fetcher=FakeFetcher(fail), now=AFTER)
    assert code == 1 and "HTTP 403" in capsys.readouterr().err


def test_the_alpaca_fetcher_paces_and_retries_once_after_429(monkeypatch):
    calls, sleeps = [], []

    def fake_fetch(symbol, start, end, timeframe, feed, opener):
        calls.append((symbol, timeframe, feed))
        if len(calls) == 1:
            raise RuntimeError("HTTP 429 too many requests")
        return {"bars": [{"t": "x"}]}
    monkeypatch.setattr(eb, "fetch_bars", fake_fetch)
    now = [0.0]

    def sleep(s):  # a real sleep moves the clock on
        sleeps.append(s)
        now[0] += s
    f = eb.AlpacaFetcher("sip", sleep=sleep, clock=lambda: now[0], min_interval_s=0.35)
    assert f.bars("SPY", DAY, DAY, MINUTE) == [{"t": "x"}]
    assert calls == [("SPY", MINUTE, "sip")] * 2 and f.requests == 2
    assert sleeps == [eb.RETRY_WAIT_S]  # the retry wait already covers the pacing
    f.bars("SPY", DAY, DAY, MINUTE)  # straight after: paced
    assert sleeps == [eb.RETRY_WAIT_S, 0.35]


def test_the_alpaca_fetcher_raises_other_errors(monkeypatch):
    def fake_fetch(*a, **k):
        raise RuntimeError("HTTP 403 forbidden")
    monkeypatch.setattr(eb, "fetch_bars", fake_fetch)
    with pytest.raises(RuntimeError, match="403"):
        eb.AlpacaFetcher("sip", sleep=lambda s: None).bars("SPY", DAY, DAY, MINUTE)


# ---- the flat-by exit at the bar's open: the sensitivity line (#363) -----------------

def test_flat_by_price_uses_the_open_only_on_the_flat_by_bar():
    before, at = parse(minutes(TUE, "15:54", [(99, 99.5, 98.5, 99.25),
                                              (101, 102, 100, 101.5)]))
    lim = limits()
    assert barcache.flat_by_price(at, TUE, lim) == D("101.5")
    assert barcache.flat_by_price(at, TUE, lim, barcache.OPEN) == D("101")
    assert barcache.flat_by_price(before, TUE, lim, barcache.OPEN) == D("99.25")
    with pytest.raises(ValueError):
        barcache.flat_by_price(at, TUE, lim, "high")


def test_h1_intraday_and_h2_at_the_flat_by_bar_s_open(cache):
    cache.save(MINUTE, "SPY", TUE, minutes(TUE, "09:45", [flat(500)])
               + minutes(TUE, "15:55", [(505, 511, 504, 510)]))
    got = bm.h1_intraday(cache, [TUE], D("5000"), limits(), bm.Missing(), barcache.OPEN)
    assert got == {TUE: D("50.00")}  # 500 to 505, the 15:55 bar's open
    cache.save(MINUTE, "NVDA", TUE, minutes(TUE, "15:55", [(101, 101.6, 100.9, 101.5)]))
    fees = load_fees(EXAMPLE)[0]
    h2 = bm.h2_same_symbol(h2_row(TUE, ny(TUE, "10:00", 10)), cache, limits(), fees,
                           bm.Missing(), barcache.OPEN)
    assert h2 == D("9.80") - D("0.04")  # 10 x (101 - 100.02), minus the sell's fees


def test_the_report_shows_the_open_as_a_sensitivity_line(tmp_path, cache, capsys):
    full_cache(cache)
    cache.save(MINUTE, "SPY", TUE, minutes(TUE, "09:45", [flat(500)])
               + minutes(TUE, "15:55", [(502, 503, 497, 498)]))
    cache.save(MINUTE, "NVDA", TUE, minutes(TUE, "10:00", [(100, 101, 99, 100.5),
                                                          (100.5, 102.5, 100, 102)])
               + minutes(TUE, "15:55", [(102, 102, 100.5, 101)]))
    path = copy_with_trade(tmp_path)
    out = tmp_path / "out" / "b.json"
    assert bm.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
                    str(cache.root), "--json", str(out)]) == 0
    text = capsys.readouterr().out
    assert "H1 intraday, entry-window start to the flat-by (diagnostic): -20.00" in text
    assert ("the flat-by exit at the flat-by bar's open: H1 intraday 20.00, H2 total 19.96"
            in text)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["flat_by_open"] == {"h1_intraday_total": "20.00", "h2_total": "19.96"}
    assert data["trades"][0]["h2_pnl"] == "9.96" and data["trades"][0]["h2_pnl_at_open"] == \
        "19.96"


def test_without_a_flat_by_bar_the_open_basis_uses_the_last_close(cache):
    cache.save(MINUTE, "SPY", TUE, minutes(TUE, "09:45", [flat(500)])
               + minutes(TUE, "15:54", [(505, 511, 504, 510)]))
    got = bm.h1_intraday(cache, [TUE], D("5000"), limits(), bm.Missing(), barcache.OPEN)
    assert got == {TUE: D("100.00")}  # 500 to 510: the 15:54 bar's close, not its open
    cache.save(MINUTE, "NVDA", TUE, minutes(TUE, "15:54", [(101, 101.6, 100.9, 101.5)]))
    fees = load_fees(EXAMPLE)[0]
    row = h2_row(TUE, ny(TUE, "10:00", 10))
    assert bm.h2_same_symbol(row, cache, limits(), fees, bm.Missing(), barcache.OPEN) == \
        bm.h2_same_symbol(row, cache, limits(), fees, bm.Missing())
