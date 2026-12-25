"""Alpha Vantage replies judged by their own shape (#385).

Dec 24, 2026 (an early close) listed no company reporting until Dec 28, and the gate's
"rows start after today" check held every entry. A whole reply had been refused on Dec 18 and
Dec 21 too, by the checks that measure how busy the coming week is. With a reference (the
latest saved reply, at most 7 days old, that passed these checks), a sorted Alpha Vantage
reply is now judged by START, END, VOLUME and CARRY-OVER checks; with none, the old rules
apply unchanged.

Every reply here is SYNTHETIC, built by tests/av_shapes.py from the shapes of the 9 replies
saved Nov 9 - Dec 24 (tests/fixtures/av_shapes.json): no real Alpha Vantage data.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import lru_cache

import pytest

import tools.event_gate as eg
from tests.av_shapes import NY, by_day, parsed, parsed_reply, replies, roll
from tests.order_helpers import calendar_ok, filings_ok, gate_for
from tools.earnings_calendar import parse_av_calendar
from tools.event_gate import (
    AV_MIN_CARRY_OVER_PCT,
    AV_MIN_HORIZON_DAYS,
    AV_MIN_TOTAL_REPORTS,
    REFERENCE_MAX_AGE_DAYS,
    calendar_problems,
    earnings_status,
    reference_calendar,
)

DAYS = [r["day"].isoformat() for r in replies()]
PAIRS = list(zip(DAYS[:-1], DAYS[1:], strict=True))  # (previous, current), 8 pairs
NEAR_PAIRS = [(p, c) for p, c in PAIRS
              if (date.fromisoformat(c) - date.fromisoformat(p)).days <= REFERENCE_MAX_AGE_DAYS]
SIM_DAYS = [date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30), date(2026, 12, 31),
            date(2027, 1, 4), date(2027, 1, 5)]  # every NYSE day Dec 28 - Jan 5


def at(day: date, hh: int = 9, mm: int = 50) -> datetime:
    return datetime.combine(day, time(hh, mm), tzinfo=NY)


def check(cal: dict, ref: dict | None, now: datetime | None = None) -> list[str]:
    now = now or datetime.fromisoformat(cal["fetched_at"]) + timedelta(minutes=1)
    return calendar_problems(now, now, cal, ref)


def without(rows, drop) -> tuple:
    return tuple(r for r in rows if not drop(r))


# --- the thresholds, pinned against the 9 real shapes -------------------------------------

def test_the_thresholds_are_the_ones_ivan_chose():
    assert REFERENCE_MAX_AGE_DAYS == 7
    assert AV_MIN_HORIZON_DAYS == 80
    assert AV_MIN_TOTAL_REPORTS == 800
    assert AV_MIN_CARRY_OVER_PCT == 95


def test_the_synthetic_replies_have_the_real_shapes():
    """Totals, horizon and carry-over as measured on the saved replies (#385)."""
    prev = None
    for r in replies():
        s, rows = r["spec"], r["rows"]
        assert len(rows) == s["total"]
        assert list(rows) == sorted(rows, key=lambda x: (x[1], x[0]))
        last = date.fromisoformat(rows[-1][1])
        assert (last - r["day"]).days == s["last_offset"]
        counts = {}
        for _, d in rows:
            counts[d] = counts.get(d, 0) + 1
        for d, n in s["pinned"].items():
            assert counts.get(d, 0) == n, (r["day"], d)
        if prev is not None:
            ahead = {sym for sym, d in prev if d >= r["day"].isoformat()}
            kept = len(ahead & {sym for sym, _ in rows})
            assert abs(kept / len(ahead) - s["carry"][0] / s["carry"][1]) < 0.001
        prev = rows


def test_the_real_shapes_clear_every_threshold_with_margin():
    near_carry = [r["spec"]["carry"][0] / r["spec"]["carry"][1] for r in replies()[1:]
                  if any(c == r["day"].isoformat() for _, c in NEAR_PAIRS)]
    assert min(r["spec"]["last_offset"] for r in replies()) == 87 > AV_MIN_HORIZON_DAYS
    assert min(r["spec"]["total"] for r in replies()) == 1032 > AV_MIN_TOTAL_REPORTS
    assert round(min(near_carry) * 100, 1) == 96.3 > AV_MIN_CARRY_OVER_PCT


# --- each real-shaped pair passes ---------------------------------------------------------

@pytest.mark.parametrize(("prev", "cur"), NEAR_PAIRS)
def test_each_real_shaped_reply_passes_against_the_one_before(prev, cur):
    assert check(parsed_reply(cur), parsed_reply(prev)) == []


def test_the_25_day_pair_is_past_the_reference_age_so_the_old_rules_judge_it():
    """Dec 8 follows Nov 13 by 25 days (carry-over 90.3%, under 95%): Nov 13 cannot be its
    reference, so the pre-#385 rules apply, and an early-December week passes them."""
    assert check(parsed_reply("2026-12-08"), parsed_reply("2026-11-13")) == []
    assert check(parsed_reply("2026-12-08"), None) == []


def test_the_first_reply_has_no_reference_and_passes_the_old_rules():
    assert check(parsed_reply("2026-11-09"), None) == []


@pytest.mark.parametrize(("prev", "cur", "old_reason"), [
    ("2026-12-17", "2026-12-18", "rows stop at 2026-12-22, before 2026-12-23"),
    ("2026-12-18", "2026-12-21", "lists only 28 reports for 2026-12-21..2026-12-28"),
    ("2026-12-21", "2026-12-24", "rows start at 2026-12-28, after today 2026-12-24"),
])
def test_the_three_held_days_failed_the_old_rules_and_pass_with_a_reference(prev, cur,
                                                                           old_reason):
    old = check(parsed_reply(cur), None)
    assert len(old) == 1 and old_reason in old[0]
    assert "no saved Alpha Vantage reply from the last 7 days passed the checks" in old[0]
    assert check(parsed_reply(cur), parsed_reply(prev)) == []


def test_the_chain_over_all_nine_passes_and_dec_24_is_the_reference_for_dec_28():
    cals = [parsed_reply(d) for d in DAYS]
    pick, verdicts = reference_calendar(date(2026, 12, 28), cals)
    assert [v["day"] for v in verdicts] == DAYS
    assert all(v["passed"] for v in verdicts), verdicts
    assert [v["reference_day"] for v in verdicts] == [
        None, "2026-11-09", None, "2026-12-08", "2026-12-09", "2026-12-16", "2026-12-17",
        "2026-12-18", "2026-12-21"]
    assert pick is cals[-1]


# --- Dec 24 and the Dec 28 - Jan 5 simulation ---------------------------------------------

def test_dec_24_clears_the_gate_for_an_unlisted_covered_symbol():
    cal, ref = parsed_reply("2026-12-24"), parsed_reply("2026-12-21")
    now = at(date(2026, 12, 24), 9, 51)
    out = earnings_status("MSTR", now, now.replace(hour=13), calendar=cal,
                          filings=filings_ok(now, symbol="MSTR"), previous_calendar=ref)
    assert out["status"] == "CLEAR", out["findings"]
    without_ref = earnings_status("MSTR", now, now.replace(hour=13), calendar=cal,
                                  filings=filings_ok(now, symbol="MSTR"))
    assert without_ref["status"] == "UNKNOWN"
    gate = gate_for("MSTR", now, calendar=cal, filings=filings_ok(now, symbol="MSTR"),
                    previous_calendar=ref)
    assert gate["status"] == "CLEAR", gate["reason"]


def test_a_symbol_listed_today_is_still_an_event_with_a_reference():
    """The per-symbol rule is untouched: a row for the symbol inside the horizon blocks."""
    cal, ref = parsed_reply("2026-12-24"), parsed_reply("2026-12-21")
    sym = next(s for s, d in by_day("2026-12-24")["rows"] if d == "2026-12-28")
    now = at(date(2026, 12, 24), 9, 51)
    out = earnings_status(sym, now, now.replace(hour=13), calendar=cal,
                          filings=filings_ok(now, symbol=sym), previous_calendar=ref)
    assert out["status"] == "EVENT"
    assert "estimated earnings date 2026-12-28" in out["findings"][0]["reason"]


@lru_cache(maxsize=1)
def _simulation() -> tuple:
    """#385's simulation: each NYSE day's reply is the previous one less the rows dated before
    that day, with the 3-month window rolled forward. Each day's reference is chosen by
    reference_calendar from every reply saved before it, as the pipeline does."""
    saved = [parsed_reply(d) for d in DAYS]
    rows = by_day("2026-12-24")["rows"]
    out = []
    for i, day in enumerate(SIM_DAYS):
        rows = roll(rows, day, start=90000 + 1000 * i)
        cal = parsed(rows, at(day))
        ref, _ = reference_calendar(day, saved)
        out.append((day, cal, ref))
        saved.append(cal)
    return tuple(out)


@pytest.mark.parametrize("i", range(len(SIM_DAYS)))
def test_every_nyse_day_dec_28_to_jan_5_clears_the_calendar_checks(i):
    day, cal, ref = _simulation()[i]
    assert cal["ok"] is True
    prev_day = date(2026, 12, 24) if i == 0 else SIM_DAYS[i - 1]
    assert datetime.fromisoformat(ref["fetched_at"]).date() == prev_day
    assert check(cal, ref, at(day, 10, 0)) == []


@pytest.mark.parametrize(("i", "old_reason"), [
    (0, "lists only 14 reports"), (1, "rows start at 2026-12-30, after today 2026-12-29"),
    (2, "lists only 34 reports"), (3, "rows start at 2027-01-04, after today 2026-12-31"),
    (4, "lists only 41 reports"), (5, "lists only 46 reports"),
])
def test_the_simulated_days_all_failed_the_old_rules(i, old_reason):
    """The table on #385: without a reference no day through Jan 5 could say CLEAR."""
    day, cal, _ = _simulation()[i]
    old = check(cal, None, at(day, 10, 0))
    assert len(old) == 1 and old_reason in old[0], old


@pytest.mark.parametrize(("day", "days_out"), [(date(2027, 1, 4), 79), (date(2027, 1, 5), 78)])
def test_without_the_rolling_window_jan_4_and_5_would_fail_the_end_check(day, days_out):
    """The Dec 24 reply only trimmed (no new rows at its far end) reaches Mar 24, 2027: 79 days
    after Jan 4, 78 after Jan 5. A real fetch rolls its 3 months forward; one that did not
    would be cut at its end, and the END check says so."""
    rows = without(by_day("2026-12-24")["rows"], lambda r: r[1] < day.isoformat())
    ref = parsed(roll(by_day("2026-12-24")["rows"], day - timedelta(days=1), start=95000,
                      per_day=1), at(day - timedelta(days=1)))
    problems = check(parsed(rows, at(day)), ref, at(day, 10, 0))
    assert len(problems) == 1
    assert problems[0].startswith("END check failed: the reply's last row is 2027-03-24, "
                                  f"{days_out} days after today {day}")


# --- a cut start, a cut end, a thin reply --------------------------------------------------

@pytest.mark.parametrize(("prev", "cur"), PAIRS)
def test_a_reply_missing_its_first_report_date_fails(prev, cur):
    """Each real-shaped reply with its first report date's rows dropped is caught: 8 of 8
    (the START check with a reference, the old rows-start check for the 25-day pair)."""
    r = by_day(cur)
    first = r["rows"][0][1]
    cut = parsed(without(r["rows"], lambda x: x[1] == first), r["fetched_at"])
    assert cut["ok"] is True
    problems = check(cut, parsed_reply(prev))
    assert problems
    if (prev, cur) in NEAR_PAIRS:
        assert any(p.startswith("START check failed") for p in problems), problems
    else:
        assert "rows start at" in problems[0]


def test_dec_24_without_its_dec_28_rows_names_the_missing_companies():
    r = by_day("2026-12-24")
    gone = sorted(s for s, d in r["rows"] if d == "2026-12-28")
    cut = parsed(without(r["rows"], lambda x: x[1] == "2026-12-28"), r["fetched_at"])
    problems = check(cut, parsed_reply("2026-12-21"))
    assert problems == [
        "START check failed: rows start at 2026-12-30, after today 2026-12-24, and 4 companies "
        f"the reference reply of 2026-12-21 listed for 2026-12-24..2026-12-29 are missing from "
        f"it ({', '.join(gone[:3])}, ...): the reply may be cut at its start"]


def test_a_reply_cut_at_its_end_fails():
    r = by_day("2026-12-24")
    cut = parsed(without(r["rows"], lambda x: x[1] > "2027-02-28"), r["fetched_at"])
    assert cut["ok"] is True  # still rows after the 7-day range: the parser accepts it
    problems = check(cut, parsed_reply("2026-12-21"))
    assert any(p.startswith("END check failed: the reply's last row is 2027-02-26, 64 days "
                            "after today 2026-12-24 (at least 80 needed, 2027-03-14 or later")
               for p in problems), problems


@pytest.mark.parametrize(("days_out", "ok"), [(80, True), (79, False)])
def test_the_end_check_boundary_is_80_days(days_out, ok):
    r = by_day("2026-12-24")
    last = (r["day"] + timedelta(days=days_out)).isoformat()
    rows = without(r["rows"], lambda x: x[1] > last)
    rows = tuple(sorted(rows + (("ZEND", last),), key=lambda x: (x[1], x[0])))
    problems = check(parsed(rows, r["fetched_at"]), parsed_reply("2026-12-21"))
    end = [p for p in problems if p.startswith("END check")]
    assert (end == []) is ok, problems


def test_a_thin_reply_restricted_to_a_fifth_of_the_companies_fails_volume_and_carry_over():
    r = by_day("2026-12-24")
    keep = {s for i, (s, _) in enumerate(sorted(set(r["rows"]))) if i % 5 == 0}
    thin = parsed(tuple(x for x in r["rows"] if x[0] in keep), r["fetched_at"])
    assert thin["ok"] is True
    problems = check(thin, parsed_reply("2026-12-21"))
    assert any(p.startswith("VOLUME check failed: the reply lists only 443 reports in all")
               for p in problems), problems
    assert any(p.startswith("CARRY-OVER check failed") for p in problems), problems


def _far_end(ref: dict, today: str, n: int) -> list[str]:
    """n of the reference's companies listed from `today` on, the latest-dated first."""
    ahead = [(days[-1], s) for s, days in ref["listed"].items() if days[-1] >= today]
    return [s for _, s in sorted(ahead, reverse=True)[:n]]


def test_a_subtle_partial_reply_fails_carry_over_alone():
    """6% of the companies gone, still 2,000+ reports: only the carry-over check sees it."""
    r = by_day("2026-12-24")
    ref = parsed_reply("2026-12-21")
    ahead = sorted(s for s, days in ref["listed"].items() if days[-1] >= "2026-12-24")
    gone = set(_far_end(ref, "2026-12-24", len(ahead) * 6 // 100))
    partial = parsed(tuple(x for x in r["rows"] if x[0] not in gone), r["fetched_at"])
    problems = check(partial, ref)
    kept = len(set(ahead) & set(partial["listed"]))
    assert partial["total_rows"] > 2000 and kept * 100 < 95 * len(ahead)
    assert len(problems) == 1
    assert problems[0].startswith(
        f"CARRY-OVER check failed: the reply still lists only {kept} of the {len(ahead)} "
        "companies the reference reply of 2026-12-21 listed from 2026-12-24 on (")
    assert "at least 95% needed): the reply may be partial" in problems[0]


def _flat(day: date, symbols: list[str], *, offset_days: int = 90) -> tuple:
    """One report per symbol, round-robin over the weekdays of [day, day + offset_days] and
    the last day itself, so the reply reaches day + offset_days."""
    last = day + timedelta(days=offset_days)
    days = sorted({day + timedelta(days=i) for i in range(offset_days + 1)
                   if (day + timedelta(days=i)).weekday() < 5} | {last})
    assert len(symbols) >= len(days)
    rows = [(s, days[i % len(days)].isoformat()) for i, s in enumerate(symbols)]
    return tuple(sorted(rows, key=lambda x: (x[1], x[0])))


BOUNDARY_REF_DAY, BOUNDARY_DAY = date(2027, 2, 1), date(2027, 2, 2)


@pytest.mark.parametrize(("kept", "ok"), [(950, True), (949, False)])
def test_the_carry_over_boundary_is_95_percent(kept, ok):
    """The reference lists 1,000 companies from today on: 950 still listed passes, 949 fails."""
    ref = parsed(_flat(BOUNDARY_DAY, [f"C{i:04d}" for i in range(1000)]), at(BOUNDARY_REF_DAY))
    today = [f"C{i:04d}" for i in range(kept)] + [f"N{i:04d}" for i in range(100)]
    problems = check(parsed(_flat(BOUNDARY_DAY, today), at(BOUNDARY_DAY)), ref)
    if ok:
        assert problems == []
    else:
        assert problems == [
            "CARRY-OVER check failed: the reply still lists only 949 of the 1000 companies the "
            "reference reply of 2027-02-01 listed from 2027-02-02 on (94.9%, at least 95% "
            "needed): the reply may be partial"]


@pytest.mark.parametrize(("total", "ok"), [(800, True), (799, False)])
def test_the_volume_boundary_is_800_reports(total, ok):
    ref = parsed(_flat(BOUNDARY_DAY, [f"V{i:04d}" for i in range(800)]), at(BOUNDARY_REF_DAY))
    cal = parsed(_flat(BOUNDARY_DAY, [f"V{i:04d}" for i in range(total)]), at(BOUNDARY_DAY))
    problems = check(cal, ref)
    if ok:
        assert problems == []
    else:
        assert problems == [
            "VOLUME check failed: the reply lists only 799 reports in all, through 2027-05-03 "
            "(at least 800 needed: 3 months of a whole market always hold more): the reply "
            "may be partial"]


# --- the reference: which one, and a partial reply never becomes one ----------------------

def _partial(day: str, share: int = 5) -> dict:
    r = by_day(day)
    keep = {s for i, (s, _) in enumerate(sorted(set(r["rows"]))) if i % share == 0}
    return parsed(tuple(x for x in r["rows"] if x[0] in keep), r["fetched_at"])


def _as_of(cal: dict, day: date) -> dict:
    """`cal`'s rows re-served on `day` (rows before it dropped, the window rolled)."""
    rows = tuple(sorted(((s, d) for s, days in cal["listed"].items() for d in days),
                        key=lambda x: (x[1], x[0])))
    return parsed(roll(rows, day, start=97000), at(day))


def test_a_partial_reply_is_not_a_reference_and_the_last_good_one_is_used():
    good, partial = parsed_reply("2026-12-17"), _partial("2026-12-18")
    pick, verdicts = reference_calendar(date(2026, 12, 21), [good, partial])
    assert [v["passed"] for v in verdicts] == [True, False]
    assert verdicts[1]["reference_day"] == "2026-12-17"
    assert pick is good


def test_an_identical_partial_reply_the_next_day_cannot_lean_on_the_first():
    good, partial = parsed_reply("2026-12-17"), _partial("2026-12-18")
    again = _as_of(partial, date(2026, 12, 21))
    pick, verdicts = reference_calendar(date(2026, 12, 22), [good, partial, again])
    assert [v["passed"] for v in verdicts] == [True, False, False]
    assert verdicts[2]["reference_day"] == "2026-12-17"
    assert pick is good
    assert check(again, pick)  # judged against the good one, it fails


def test_a_subtle_partial_reply_cannot_vouch_for_its_copy():
    """A reply with 2,000+ reports but 10% of the companies gone fails carry-over; the same
    reply the next day is judged against the last good one, not against it."""
    ref = parsed_reply("2026-12-21")
    r = by_day("2026-12-24")
    gone = set(_far_end(ref, "2026-12-24", 170))
    partial = parsed(tuple(x for x in r["rows"] if x[0] not in gone), r["fetched_at"])
    copy = _as_of(partial, date(2026, 12, 28))
    saved = [parsed_reply(d) for d in ("2026-12-17", "2026-12-18")] + [ref, partial, copy]
    pick, verdicts = reference_calendar(date(2026, 12, 29), saved)
    assert [v["passed"] for v in verdicts] == [True, True, True, False, False]
    assert verdicts[4]["reference_day"] == "2026-12-21"
    assert any(r.startswith("CARRY-OVER") for r in verdicts[4]["reasons"])
    # Dec 21, the last good reply, is 8 days before Dec 29: no reference, the old rules apply
    assert pick is None


def test_a_partial_reply_alone_gives_no_reference():
    """No earlier reply: the partial one is judged by the old rules (an earnings-season week
    passes them) but fails the shape checks every reference must pass."""
    partial = _partial("2026-11-09")
    pick, verdicts = reference_calendar(date(2026, 11, 10), [partial])
    assert check(partial, None) == []  # what the old rules alone would have allowed
    assert pick is None and verdicts[0]["passed"] is False
    assert any(r.startswith("VOLUME check failed") for r in verdicts[0]["reasons"])


@pytest.mark.parametrize(("age", "used"), [(7, True), (8, False), (0, False)])
def test_the_reference_is_at_most_7_days_old_and_never_today(age, used):
    good = parsed_reply("2026-12-17")
    pick, _ = reference_calendar(date(2026, 12, 17) + timedelta(days=age), [good])
    assert (pick is good) is used


def test_a_reference_older_than_7_days_means_the_old_rules_apply():
    cal = parsed_reply("2026-12-24")
    old_ref = parsed_reply("2026-12-16")  # 8 days before
    problems = check(cal, old_ref)
    assert len(problems) == 1 and "rows start at 2026-12-28, after today 2026-12-24" in problems[0]
    assert "no saved Alpha Vantage reply from the last 7 days" in problems[0]


@pytest.mark.parametrize("spoil", [
    lambda c: {**c, "ok": False},
    lambda c: {**c, "source": "fmp"},
    lambda c: {**c, "sorted_by_date": False},
    lambda c: {**c, "listed": None},
    lambda c: {**c, "last_date": "2027-01-01"},
    lambda c: {**c, "fetched_at": "not a time"},
    lambda c: "not a calendar",
])
def test_a_reference_the_gate_cannot_use_means_the_old_rules_apply(spoil):
    problems = check(parsed_reply("2026-12-24"), spoil(parsed_reply("2026-12-21")))
    assert len(problems) == 1 and "rows start at 2026-12-28" in problems[0]


def test_an_unsorted_reply_is_held_to_the_old_rules():
    cal = {**parsed_reply("2026-12-24"), "sorted_by_date": False}
    problems = check(cal, parsed_reply("2026-12-21"))
    assert problems == [
        "earnings calendar rows start at 2026-12-28, after today 2026-12-24: the reply may be "
        "cut short (the reply is not sorted by date, so its shape cannot be judged)"]


def test_an_unsorted_reply_never_becomes_a_reference():
    rows = list(by_day("2026-12-17")["rows"])
    rows[0], rows[-1] = rows[-1], rows[0]
    from tests.av_shapes import to_csv
    r = by_day("2026-12-17")
    cal = parse_av_calendar(to_csv(tuple(rows)), r["fetched_at"], r["day"],
                            r["day"] + timedelta(days=7))
    assert cal["ok"] is True and cal["sorted_by_date"] is False
    pick, verdicts = reference_calendar(date(2026, 12, 18), [cal])
    assert pick is None and verdicts[0]["passed"] is False


def test_fmp_keeps_its_rules_even_with_a_reference():
    now = datetime(2026, 12, 24, 9, 51, tzinfo=NY)
    fmp = calendar_ok(now, background=False,
                      rows=[{"symbol": "ZZZ", "date": "2026-12-28", "time": "amc",
                             "confirmed": False}])
    problems = check(fmp, parsed_reply("2026-12-21"), now)
    assert problems and problems[0].startswith("earnings calendar rows start at 2026-12-28")
    assert "(" not in problems[0]  # no Alpha Vantage note on FMP's reason


def test_the_freshness_and_range_checks_still_come_first():
    cal, ref = parsed_reply("2026-12-24"), parsed_reply("2026-12-21")
    late = at(date(2026, 12, 28), 9, 0)
    assert check(cal, ref, late) == ["earnings calendar is stale (fetched 2026-12-24 09:50 ET)"]


def test_a_reference_reply_with_rows_dated_today_cannot_be_used_as_proof_of_a_quiet_start():
    """If the reference listed a company for today and it is gone, the start is cut."""
    ref = parsed_reply("2026-12-21")
    listed = dict(ref["listed"])
    listed["QUIET"] = ["2026-12-24"]
    problems = check(parsed_reply("2026-12-24"), {**ref, "listed": listed})
    assert any("START check failed" in p and "1 company" in p and "(QUIET)" in p
               for p in problems), problems


def test_the_parser_lists_every_symbol_and_the_last_date():
    text = ("symbol,name,reportDate\r\nAAA,A,2026-12-24\r\nbbb,B,2026-12-28\r\n"
            "AAA,A,2027-03-01\r\nAAA,A,2027-03-01\r\nCCC,C,2027-03-20\r\n")
    cal = parse_av_calendar(text, at(date(2026, 12, 24)), date(2026, 12, 24),
                            date(2026, 12, 31))
    assert cal["ok"] is True
    assert cal["listed"] == {"AAA": ["2026-12-24", "2027-03-01"], "BBB": ["2026-12-28"],
                             "CCC": ["2027-03-20"]}
    assert cal["last_date"] == "2027-03-20"
    assert [r["symbol"] for r in cal["rows"]] == ["AAA", "BBB"]  # in range only, as before


def test_the_checks_are_used_only_for_alpha_vantage(monkeypatch):
    """Lowering every shape threshold changes nothing for FMP (#146 keeps its rules)."""
    monkeypatch.setattr(eg, "AV_MIN_TOTAL_REPORTS", 0)
    now = datetime(2026, 12, 24, 9, 51, tzinfo=NY)
    fmp = calendar_ok(now, background=False,
                      rows=[{"symbol": "ZZZ", "date": "2026-12-28", "time": "amc",
                             "confirmed": False}])
    assert check(fmp, None, now) == check(fmp, parsed_reply("2026-12-21"), now)


# --- review follow-ups: malformed inputs, references from today, the known gap ------------

@pytest.mark.parametrize(("spoil", "first"), [
    (lambda c: {**c, "listed": {"AAA": "not a list"}},
     "earnings calendar has no consistent whole-reply listing"),
    (lambda c: {**c, "listed": {"AAA": ["not a date"]}},
     "earnings calendar has no consistent whole-reply listing"),
    (lambda c: {**c, "last_date": "2027-12-31"},
     "earnings calendar has no consistent whole-reply listing"),
    (lambda c: {**c, "last_date": None},
     "earnings calendar has no consistent whole-reply listing"),
    (lambda c: {**c, "rows_after_end": 0},
     "END check failed: the reply lists no reports after its requested range"),
    (lambda c: {**c, "rows_after_end": True},
     "END check failed: the reply lists no reports after its requested range"),
])
def test_a_malformed_whole_reply_listing_today_fails_closed(spoil, first):
    problems = check(spoil(parsed_reply("2026-12-24")), parsed_reply("2026-12-21"))
    assert problems and problems[0].startswith(first), problems


def test_a_reply_without_a_listing_is_held_to_the_old_rules_and_says_why():
    cal = {k: v for k, v in parsed_reply("2026-12-24").items() if k != "listed"}
    assert check(cal, parsed_reply("2026-12-21")) == [
        "earnings calendar rows start at 2026-12-28, after today 2026-12-24: the reply may be "
        "cut short (the reply has no whole-reply listing, so its shape cannot be judged)"]


@pytest.mark.parametrize("shift", [timedelta(hours=3), timedelta(days=1)])
def test_a_reference_fetched_today_or_later_is_not_used(shift):
    ref = parsed_reply("2026-12-21")
    later = datetime.fromisoformat(parsed_reply("2026-12-24")["fetched_at"]) + shift
    problems = check(parsed_reply("2026-12-24"), {**ref, "fetched_at": later.isoformat()},
                     at(date(2026, 12, 24), 10, 0))
    assert len(problems) == 1 and "rows start at 2026-12-28" in problems[0]


def test_a_reference_with_no_rows_after_its_range_is_not_used():
    problems = check(parsed_reply("2026-12-24"),
                     {**parsed_reply("2026-12-21"), "rows_after_end": 0})
    assert len(problems) == 1 and "rows start at 2026-12-28" in problems[0]


def test_known_gap_a_symbol_dropped_from_todays_reply_still_clears():
    """Pinned as it is (#385 review): a company the reference lists on Dec 30 (inside the
    estimate horizon) that is missing from today's reply, with everything else whole, still
    clears, as under the old rules: carry-over allows 5% missing and START only looks before
    today's first row. Making it UNKNOWN changes the per-symbol rule (follow-up issue)."""
    r = by_day("2026-12-24")
    sym = next(s for s, d in r["rows"] if d == "2026-12-30")
    cal = parsed(tuple(x for x in r["rows"] if x[0] != sym), r["fetched_at"])
    ref = parsed_reply("2026-12-21")
    assert ref["listed"][sym] == ["2026-12-30"]
    now = at(date(2026, 12, 24), 9, 51)
    out = earnings_status(sym, now, now.replace(hour=13), calendar=cal,
                          filings=filings_ok(now, symbol=sym), previous_calendar=ref)
    assert out["status"] == "CLEAR"
