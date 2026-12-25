"""The Alpha Vantage reference in the pipeline (#385) and the read-only check.

AvCalendarCache.reference reads the replies already saved in the cache (never fetches, never
writes); gate_inputs passes it to the gate as previous_calendar; pipeline.check_av_calendar
prints whether a day's saved reply clears the calendar checks. Every reply is synthetic
(tests/av_shapes.py); the network is blocked (tests/conftest.py).
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import pipeline.check_av_calendar as cli
import pipeline.events as ev
from pipeline.data import LiveData
from pipeline.events import (
    AV_REFERENCE_LOOKBACK_DAYS,
    AvCalendarCache,
    gate_inputs,
    read_saved_av_calendar,
    reference_input,
    saved_av_calendars,
)
from tests.av_shapes import NY, by_day, parsed_reply, replies, to_csv
from tests.fakes import fresh_halt_feed
from tests.order_helpers import filings_ok, news_ok

DEC21, DEC24, DEC28 = date(2026, 12, 21), date(2026, 12, 24), date(2026, 12, 28)


def save(cache: Path, day: str, rows=None, **over) -> Path:
    """The record AvCalendarCache writes for `day`'s synthetic reply."""
    r = by_day(day)
    record = {"fetched_at": r["fetched_at"].isoformat(), "from": day,
              "to": (r["day"] + timedelta(days=7)).isoformat(),
              "reply": to_csv(r["rows"] if rows is None else rows),
              "content_type": "application/x-download", **over}
    path = cache / f"av-earnings-{day}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def save_all(cache: Path) -> None:
    for r in replies():
        save(cache, r["day"].isoformat())


def no_fetch():
    raise AssertionError("the reference must never fetch")


def snapshot(cache: Path) -> dict:
    return {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in cache.iterdir()}


# --- AvCalendarCache.reference ------------------------------------------------------------

def test_the_reference_comes_from_saved_files_and_never_fetches(tmp_path):
    save_all(tmp_path)
    before = snapshot(tmp_path)
    cache = AvCalendarCache(tmp_path, fetch=no_fetch)
    ref = cache.reference(DEC28)
    assert ref is not None and ref["fetched_at"].startswith("2026-12-24")
    assert ref == parsed_reply("2026-12-24")
    assert snapshot(tmp_path) == before  # nothing written


def test_todays_own_file_and_later_ones_are_never_the_reference(tmp_path):
    save_all(tmp_path)
    ref = AvCalendarCache(tmp_path, fetch=no_fetch).reference(DEC24)
    assert ref["fetched_at"].startswith("2026-12-21")


def test_no_saved_reply_means_no_reference(tmp_path):
    assert AvCalendarCache(tmp_path, fetch=no_fetch).reference(DEC28) is None


def test_a_partial_saved_reply_is_skipped_for_the_last_good_one(tmp_path):
    for day in ("2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21"):
        save(tmp_path, day)
    r = by_day("2026-12-24")
    keep = {s for i, (s, _) in enumerate(sorted(set(r["rows"]))) if i % 5 == 0}
    save(tmp_path, "2026-12-24", tuple(x for x in r["rows"] if x[0] in keep))
    ref = AvCalendarCache(tmp_path, fetch=no_fetch).reference(DEC28)
    assert ref["fetched_at"].startswith("2026-12-21")


@pytest.mark.parametrize("content", ["{not json", json.dumps({"reply": "x"}),
                                     json.dumps(["a list"]), ""])
def test_an_unreadable_saved_file_is_left_out(tmp_path, content):
    save_all(tmp_path)
    (tmp_path / "av-earnings-2026-12-24.json").write_text(content, encoding="utf-8")
    ref = AvCalendarCache(tmp_path, fetch=no_fetch).reference(DEC28)
    assert ref["fetched_at"].startswith("2026-12-21")


def test_files_older_than_the_lookback_are_not_read(tmp_path):
    """Only the base reply (Dec 17, which the old rules pass) is old: past the lookback, the
    chain has no start, so there is no reference (fail closed)."""
    for day in ("2026-12-17", "2026-12-18", "2026-12-21", "2026-12-24"):
        save(tmp_path, day)
    assert AV_REFERENCE_LOOKBACK_DAYS == 35
    assert AvCalendarCache(tmp_path, fetch=no_fetch).reference(DEC28) is not None
    assert len(saved_av_calendars(tmp_path, DEC28, days=10)) == 3  # Dec 18, 21, 24
    for f in ("2026-12-17", "2026-12-18"):
        (tmp_path / f"av-earnings-{f}.json").unlink()
    # Dec 21 alone has no reference and fails the old rules (28 reports): Dec 24 cannot lean
    # on it, and so there is no reference for Dec 28
    assert AvCalendarCache(tmp_path, fetch=no_fetch).reference(DEC28) is None


def test_the_reference_is_kept_in_memory_per_day(tmp_path, monkeypatch):
    save_all(tmp_path)
    calls = []
    real = ev.saved_av_calendars
    monkeypatch.setattr(ev, "saved_av_calendars", lambda d, t: calls.append(t) or real(d, t))
    cache = AvCalendarCache(tmp_path, fetch=no_fetch)
    first = cache.reference(DEC28)
    assert cache.reference(DEC28) is first and calls == [DEC28]
    cache.reference(date(2026, 12, 29))
    assert calls == [DEC28, date(2026, 12, 29)]


def test_read_saved_av_calendar_says_why_it_has_nothing(tmp_path):
    assert read_saved_av_calendar(tmp_path / "missing.json") == {
        "ok": False, "reason": "no saved reply"}
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    assert read_saved_av_calendar(tmp_path / "bad.json") == {
        "ok": False, "reason": "saved reply unreadable (JSONDecodeError)"}


# --- the data layer and the gate inputs ---------------------------------------------------

def test_live_data_reads_the_reference_from_its_av_cache(tmp_path):
    save_all(tmp_path)
    data = LiveData(av_cache=AvCalendarCache(tmp_path, fetch=no_fetch), feed="iex")
    assert data.av_reference_calendar(DEC28)["fetched_at"].startswith("2026-12-24")


def test_reference_input_fails_closed_to_none():
    assert reference_input(SimpleNamespace(), DEC28) is None
    assert reference_input(SimpleNamespace(av_reference_calendar=lambda t: 1 / 0), DEC28) is None
    assert reference_input(SimpleNamespace(av_reference_calendar=lambda t: "x"), DEC28) is None
    ref = {"ok": True}
    assert reference_input(SimpleNamespace(av_reference_calendar=lambda t: ref), DEC28) is ref


class Dec24Data:
    """Every gate source on Dec 24, 2026, with the saved Dec 24 reply and its reference."""

    def __init__(self, cache: Path, with_reference: bool = True) -> None:
        self.cache = AvCalendarCache(cache, fetch=no_fetch)
        self.with_reference = with_reference
        self.now = datetime(2026, 12, 24, 10, 0, tzinfo=NY)

    def av_earnings_calendar(self, start, end):
        return self.cache.get(start, end)  # served from the saved file: no fetch

    def av_reference_calendar(self, today):
        if not self.with_reference:
            raise RuntimeError("no reference")
        return self.cache.reference(today)

    def submissions(self, symbol):
        return filings_ok(self.now, symbol=symbol)["submissions"]

    def news(self, symbols, start, end):
        return news_ok()["news"]

    def halt_feed(self):
        return fresh_halt_feed(self.now)

    def listing(self, symbol):
        return {"symbol": symbol, "exchange": "NASDAQ", "status": "active", "tradable": True,
                "class": "us_equity"}


def test_the_order_path_gate_clears_dec_24_with_the_reference(tmp_path):
    save_all(tmp_path)
    data = Dec24Data(tmp_path)
    inputs = gate_inputs(data, "MSTR", data.now)
    assert inputs["previous_calendar"]["fetched_at"].startswith("2026-12-21")
    gate = ev.events_from(data)("MSTR", data.now, data.now.replace(hour=13))
    assert not [f for f in gate["findings"] if f["source"] == "alphavantage"], gate["reason"]


def test_the_order_path_gate_without_a_reference_keeps_the_old_rule(tmp_path):
    save_all(tmp_path)
    data = Dec24Data(tmp_path, with_reference=False)
    gate = ev.events_from(data)("MSTR", data.now, data.now.replace(hour=13))
    assert gate["status"] == "UNKNOWN"
    assert ("UNKNOWN (alphavantage): earnings calendar rows start at 2026-12-28, after today "
            "2026-12-24: the reply may be cut short") in gate["reason"]


# --- pipeline.check_av_calendar (read-only) -----------------------------------------------

def run(cache: Path, day: str | None = None, now: datetime | None = None):
    lines: list[str] = []
    code = cli.check(cache, date.fromisoformat(day) if day else None, now=now,
                     write=lines.append)
    return code, "\n".join(lines)


def test_the_check_says_dec_24_clears_with_its_reference(tmp_path):
    save_all(tmp_path)
    before = snapshot(tmp_path)
    code, out = run(tmp_path, "2026-12-24")
    assert code == cli.CLEARS == 0
    assert "  2026-12-21  PASS  (reference 2026-12-18)" in out
    assert "Reference for 2026-12-24: the reply of 2026-12-21" in out
    assert "2026-12-24: CLEARS the calendar checks (fetched 2026-12-24 09:50 ET" in out
    assert snapshot(tmp_path) == before


def test_the_check_names_each_failed_check(tmp_path):
    save_all(tmp_path)
    r = by_day("2026-12-24")
    save(tmp_path, "2026-12-24", tuple(x for x in r["rows"] if x[1] != "2026-12-28"))
    code, out = run(tmp_path, "2026-12-24")
    assert code == cli.BLOCKS == 4
    assert "2026-12-24: DOES NOT CLEAR" in out
    assert "  - START check failed: rows start at 2026-12-30" in out


def test_the_check_without_a_reference_shows_the_old_rule_and_why(tmp_path):
    save(tmp_path, "2026-12-24")
    code, out = run(tmp_path, "2026-12-24")
    assert code == cli.BLOCKS
    assert "Reference for 2026-12-24: none, so the rules from before #385 apply" in out
    assert "rows start at 2026-12-28, after today 2026-12-24" in out


def test_the_check_of_today_uses_the_clock_and_says_when_nothing_is_saved(tmp_path):
    save_all(tmp_path)
    code, out = run(tmp_path, now=datetime(2026, 12, 24, 11, 0, tzinfo=NY))
    assert code == cli.CLEARS and "checked as of 11:00 ET" in out
    code, out = run(tmp_path, now=datetime(2026, 12, 28, 9, 0, tzinfo=NY))
    assert code == cli.BLOCKS
    assert "2026-12-28: NO VERDICT: no saved reply (av-earnings-2026-12-28.json)" in out
    assert "Reference for 2026-12-28: the reply of 2026-12-24" in out


def test_the_check_of_today_reports_a_stale_reply(tmp_path):
    save_all(tmp_path)
    code, out = run(tmp_path, "2026-12-24", now=datetime(2026, 12, 25, 9, 0, tzinfo=NY))
    assert code == cli.BLOCKS and "stale (fetched 2026-12-24 09:50 ET)" in out


def test_the_cli_refuses_bad_options(tmp_path, capsys):
    assert cli.main(["--date", "Dec 24", "--cache-dir", str(tmp_path)]) == cli.REFUSED == 2
    assert cli.main(["--cache-dir", str(tmp_path / "nope")]) == cli.REFUSED
    assert cli.main(["--bogus"]) == cli.REFUSED


def test_the_cli_runs_end_to_end(tmp_path, capsys):
    save_all(tmp_path)
    assert cli.main(["--date", "2026-12-24", "--cache-dir", str(tmp_path)]) == 0
    assert "CLEARS" in capsys.readouterr().out


def test_the_check_loads_nothing_that_spends_or_sends():
    """Read-only: no budget, metering, run_day, broker, order code or Claude client."""
    import subprocess
    code = ("import sys, pipeline.check_av_calendar; "
            "bad = [m for m in ('pipeline.budget', 'pipeline.metering', 'pipeline.run_day', "
            "'tools.broker', 'pipeline.send', 'pipeline.orders', 'anthropic', 'agents') "
            "if m in sys.modules]; print(bad)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         cwd=Path(__file__).resolve().parent.parent, check=True)
    assert out.stdout.strip() == "[]"


def test_the_saved_record_time_is_what_the_check_reports(tmp_path):
    """The fetch time comes from the record, in New York time."""
    save(tmp_path, "2026-12-24", fetched_at=datetime.combine(
        DEC24, time(14, 50), tzinfo=NY).astimezone().isoformat())
    _, out = run(tmp_path, "2026-12-24")
    assert "fetched 2026-12-24 14:50 ET" in out
