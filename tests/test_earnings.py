"""Tests for tools.earnings. Saved companyfacts fixture and fake openers; never the network.

Fixture tests/fixtures/sec_companyfacts_abcd.json (ABCD, cik 12345), quarterly revenue:
  Q1'25 1,000,000 (filed 2025-05-08)   Q2'25 1,100,000 (2025-08-07)   Q3'25 1,200,000 (2025-11-06)
  Q1'26 1,150,000 (2026-05-07)         Q2'26 1,250,000 (2026-08-05), amended by a 10-Q/A to
  1,265,000 (2026-08-20)               Q3'26 1,400,000 (filed LATE, 2026-11-10)
  FY2025 10-K 4,600,000 (364 days, filed 2026-02-25; no Q4 10-Q, so Q4'25 is absent)
Net income: 100k, -50k, 120k, 90k, 25k, 150k (Q3'26).  EPS: 0.10, -0.05, 0.12, 0.09, 0.03, 0.15.
Cash: 2026-03-31 520,000 / 2026-06-30 540,000 / 2026-09-30 600,000 (late).
Shares: 2026-04-30 10,000,000 / 2026-07-31 10,100,000 / 2026-10-31 10,200,000 (late).
"""
from datetime import date, datetime

import pytest

from tests.fakes import load_fixture
from tests.test_news import Opener, headers, limiter
from tools import earnings as E

UA = "Ivan Test research@acme-research.org"
NOV3 = date(2026, 11, 3)


@pytest.fixture
def cf():
    return load_fixture("sec_companyfacts_abcd.json")


def q(start, end, val, filed, form="10-Q", fy=2026, fp="Q2"):
    return {"start": start, "end": end, "val": val, "filed": filed, "form": form,
            "fy": fy, "fp": fp}


def inst(end, val, filed, form="10-Q"):
    return {"end": end, "val": val, "filed": filed, "form": form, "fy": 2026, "fp": "Q2"}


def build(revenue=None, net_income=None, eps=None, cash=None, shares=None, rev_concept="Revenues"):
    us: dict = {}
    if revenue is not None:
        us[rev_concept] = {"units": {"USD": revenue}}
    if net_income is not None:
        us["NetIncomeLoss"] = {"units": {"USD": net_income}}
    if eps is not None:
        us["EarningsPerShareDiluted"] = {"units": {"USD/shares": eps}}
    if cash is not None:
        us["CashAndCashEquivalentsAtCarryingValue"] = {"units": {"USD": cash}}
    out: dict = {"cik": 12345, "entityName": "T Co", "facts": {"us-gaap": us}}
    if shares is not None:
        out["facts"]["dei"] = {"EntityCommonStockSharesOutstanding": {"units": {"shares": shares}}}
    return out


# Two quarters one year apart; ends 2025-06-30 and 2026-06-30 are 365 days apart.
OLD = ("2025-04-01", "2025-06-30")
NEW = ("2026-04-01", "2026-06-30")


def growth_of(new, old, metric="revenue"):
    rows_new, rows_old = [q(*NEW, new, "2026-08-05")], [q(*OLD, old, "2025-08-05")]
    out = E.earnings_facts(build(revenue=rows_old + rows_new), date(2026, 9, 1))
    assert out["ok"] is True
    return out["growth"][f"{metric}_yoy_pct"]


# ---------------- point in time ----------------

def test_as_of_after_late_filing_includes_it(cf):
    out = E.earnings_facts(cf, date(2026, 11, 10))  # filing day itself counts (filed <= as_of)
    top = out["quarters"][0]
    assert (top["end"], top["revenue"], top["form"], top["first_filed"], top["last_filed"]) == (
        "2026-09-30", "1400000", "10-Q", "2026-11-10", "2026-11-10")
    assert "filed" not in top
    assert out["latest_instant"]["cash"] == {
        "value": "600000", "end": "2026-09-30", "form": "10-Q",
        "first_filed": "2026-11-10", "last_filed": "2026-11-10"}
    assert out["latest_instant"]["shares_outstanding"]["value"] == "10200000"
    assert out["latest_filed"] == "2026-11-10"
    # Q3'26 vs Q3'25 (365 days): rev (1.4M-1.2M)/1.2M = 16.666..% -> 16.67
    # NI (150k-120k)/120k = 25.00 ; EPS (0.15-0.12)/0.12 = 25.00
    assert out["growth"] == {
        "revenue_yoy_pct": "16.67", "net_income_yoy_pct": "25.00", "eps_yoy_pct": "25.00"}


def test_as_of_before_late_filing_has_no_look_ahead(cf):
    out = E.earnings_facts(cf, NOV3)
    assert out["ok"] is True and out["as_of"] == "2026-11-03"
    ends = [r["end"] for r in out["quarters"]]
    assert "2026-09-30" not in ends
    assert ends == ["2026-06-30", "2026-03-31", "2025-09-30", "2025-06-30"]
    assert out["latest_instant"]["cash"]["value"] == "540000"
    assert out["latest_instant"]["shares_outstanding"]["value"] == "10100000"
    # latest_filed is the max FIRST filing date: the 08-20 amendment is not new information
    assert out["latest_filed"] == "2026-08-05"
    assert "2026-11-10" not in str(out)


def test_filed_one_day_after_as_of_is_excluded(cf):
    out = E.earnings_facts(cf, date(2026, 11, 9))
    assert out["quarters"][0]["end"] == "2026-06-30"
    assert out["latest_filed"] == "2026-08-05"


def test_no_data_before_first_filing(cf):
    out = E.earnings_facts(cf, date(2025, 5, 7))  # first 10-Q filed 2025-05-08
    assert out == {"ok": False, "reason": "no quarterly data filed on or before 2025-05-07"}
    assert E.earnings_facts(cf, date(2025, 5, 8))["quarters"][0]["end"] == "2025-03-31"


def test_result_is_json_serialisable(cf):
    import json
    json.dumps(E.earnings_facts(cf, NOV3))


# ---------------- amendments and 10-K ----------------

def test_amendment_wins_after_it_is_filed(cf):
    out = E.earnings_facts(cf, NOV3)
    row = out["quarters"][0]
    # 10-Q/A (1,265,000, filed 2026-08-20) supersedes the 10-Q (1,250,000, 2026-08-05)
    # fy/fp/form come from the EARLIEST filing (the original 10-Q); the value from the latest
    assert (row["revenue"], row["form"], row["first_filed"], row["last_filed"]) == (
        "1265000", "10-Q", "2026-08-05", "2026-08-20")
    assert (row["fy"], row["fp"]) == (2026, "Q2")
    assert out["catalysts"] == ["restatement"]
    # (1,265,000 - 1,100,000) / 1,100,000 * 100 = 15.00
    assert out["growth"]["revenue_yoy_pct"] == "15.00"


def test_original_wins_before_the_amendment_is_filed(cf):
    out = E.earnings_facts(cf, date(2026, 8, 10))
    row = out["quarters"][0]
    assert (row["revenue"], row["form"], row["first_filed"], row["last_filed"]) == (
        "1250000", "10-Q", "2026-08-05", "2026-08-05")
    assert out["catalysts"] == ["recent_10q"]  # first filed 5 days before as_of
    # (1,250,000 - 1,100,000) / 1,100,000 * 100 = 13.636..% -> 13.64
    assert out["growth"]["revenue_yoy_pct"] == "13.64"


def test_ten_k_full_year_is_skipped_and_noted(cf):
    out = E.earnings_facts(cf, NOV3)
    assert all(r["start"] != "2025-01-01" or r["end"] != "2025-12-31" for r in out["quarters"])
    wide = E.earnings_facts(cf, NOV3, quarters=20)["quarters"]
    assert "2025-12-31" not in [r["end"] for r in wide]
    # three concepts carry a 10-K full-year entry filed 2026-02-25. This fixture has NO 9-month
    # YTD figure, so Q4 cannot be derived (FY - 9M) and the full-year entries stay unused.
    assert out["notes"] == [
        "skipped 3 non-quarterly duration entries (full-year/year-to-date; "
        "used only to derive Q4 where both are filed)"
    ]
    assert not any(r["derived"] for r in wide_rows(cf))


def wide_rows(cf):
    return E.earnings_facts(cf, NOV3, quarters=20)["quarters"]


def test_ten_k_not_noted_before_it_was_filed(cf):
    out = E.earnings_facts(cf, date(2026, 1, 15))
    assert out["notes"] == ["missing concept: cash", "missing concept: shares_outstanding"] or \
        not any("non-quarterly" in n for n in out["notes"])


def test_quarters_limit(cf):
    assert [r["end"] for r in E.earnings_facts(cf, NOV3, quarters=2)["quarters"]] == [
        "2026-06-30", "2026-03-31"]
    assert len(E.earnings_facts(cf, NOV3, quarters=50)["quarters"]) == 5  # only 5 visible
    assert len(E.earnings_facts(cf, NOV3, quarters=1)["quarters"]) == 1


def test_entity_and_cik(cf):
    out = E.earnings_facts(cf, NOV3)
    assert out["entity"] == "ABCD Holdings Inc" and out["cik"] == "0000012345"


# ---------------- growth math ----------------

@pytest.mark.parametrize(("new", "old", "expected"), [
    # (new-old)/|old|*100, quantized to 0.01, ROUND_HALF_EVEN
    (115, 100, "15.00"),
    (1, 3, "-66.67"),          # -66.666..
    (2, 3, "-33.33"),          # -33.333..
    (8010, 8000, "0.12"),      # exactly 0.125 -> half-even gives 0.12 (half-up would be 0.13)
    (8030, 8000, "0.38"),      # exactly 0.375 -> half-even gives 0.38
    (100, 100, "0.00"),
    (0, 100, "-100.00"),
    (25, -50, "150.00"),       # negative base uses |old|: (25+50)/50*100
    (-25, -50, "50.00"),       # (-25+50)/50*100
    (-50, 50, "-200.00"),
])
def test_yoy_growth_values(new, old, expected):
    assert growth_of(new, old) == expected


def test_growth_none_when_old_is_zero():
    assert growth_of(100, 0) is None


def test_growth_none_when_old_missing():
    # no prior-year quarter at all
    out = E.earnings_facts(build(revenue=[q(*NEW, 100, "2026-08-05")]), date(2026, 9, 1))
    assert out["growth"] == {
        "revenue_yoy_pct": None, "net_income_yoy_pct": None, "eps_yoy_pct": None}
    assert (
        "no quarter ending 350-380 days before the newest quarter; growth unavailable"
        in out["notes"]
    )


def test_growth_none_when_metric_missing_in_old_quarter_only():
    rev = [q(*OLD, 100, "2025-08-05"), q(*NEW, 110, "2026-08-05")]
    ni = [q(*NEW, 5, "2026-08-05")]  # net income absent a year ago
    out = E.earnings_facts(build(revenue=rev, net_income=ni), date(2026, 9, 1))
    assert out["growth"]["revenue_yoy_pct"] == "10.00"
    assert out["growth"]["net_income_yoy_pct"] is None


def test_growth_none_when_new_metric_missing():
    rev = [q(*OLD, 100, "2025-08-05"), q(*NEW, 110, "2026-08-05")]
    ni = [q(*OLD, 5, "2025-08-05")]
    out = E.earnings_facts(build(revenue=rev, net_income=ni), date(2026, 9, 1))
    assert out["growth"]["net_income_yoy_pct"] is None


@pytest.mark.parametrize(("old_end", "has_prior"), [
    ("2025-06-30", True),    # 365 days
    ("2025-07-15", True),    # 350 days: boundary included (2026-06-30 - 350d)
    ("2025-07-16", False),   # 349 days
    ("2025-06-15", True),    # 380 days: boundary included
    ("2025-06-14", False),   # 381 days
])
def test_yoy_window_boundaries(old_end, has_prior):
    from datetime import timedelta
    end = date.fromisoformat(old_end)
    old = q((end - timedelta(days=90)).isoformat(), old_end, 100, "2025-08-05")
    out = E.earnings_facts(build(revenue=[old, q(*NEW, 110, "2026-08-05")]), date(2026, 9, 1))
    assert (out["growth"]["revenue_yoy_pct"] == "10.00") is has_prior


def test_fixture_growth_values(cf):
    g = E.earnings_facts(cf, NOV3)["growth"]
    # revenue 15.00 ; NI (25,000 - (-50,000)) / 50,000 * 100 = 150.00
    # EPS (0.03 + 0.05) / 0.05 * 100 = 160.00
    assert g == {"revenue_yoy_pct": "15.00", "net_income_yoy_pct": "150.00",
                 "eps_yoy_pct": "160.00"}


def test_money_values_are_strings_not_floats(cf):
    out = E.earnings_facts(cf, NOV3)
    assert out["quarters"][0]["eps_diluted"] == "0.03"
    assert all(isinstance(r["revenue"], str) for r in out["quarters"])
    assert isinstance(out["growth"]["revenue_yoy_pct"], str)


def test_float_values_do_not_leak_binary_noise():
    rows = [q(*NEW, 0.1, "2026-08-05")]
    out = E.earnings_facts(build(eps=rows), date(2026, 9, 1))
    assert out["quarters"][0]["eps_diluted"] == "0.1"


def test_same_filed_date_tie_breaks_on_larger_value():
    rev = [q(*NEW, 100, "2026-08-05"), q(*NEW, 120, "2026-08-05")]
    out = E.earnings_facts(build(revenue=rev), date(2026, 9, 1))
    assert out["quarters"][0]["revenue"] == "120"


# ---------------- concept fallback ----------------

def test_revenue_concept_fallback_order():
    def rev(val):
        return {"units": {"USD": [q(*NEW, val, "2026-08-05")]}}

    concepts = {
        "Revenues": rev(1),
        "RevenueFromContractWithCustomerExcludingAssessedTax": rev(2),
        "SalesRevenueNet": rev(3),
    }

    def top():
        out = E.earnings_facts({"facts": {"us-gaap": concepts}}, date(2026, 9, 1))
        return out["quarters"][0]["revenue"]

    assert top() == "1"
    del concepts["Revenues"]
    assert top() == "2"
    del concepts["RevenueFromContractWithCustomerExcludingAssessedTax"]
    assert top() == "3"


def test_fallback_when_first_concept_has_no_usable_entries():
    facts = {"facts": {"us-gaap": {
        # Revenues only has a filing after as_of and a full-year entry -> nothing usable
        "Revenues": {"units": {"USD": [
            q(*NEW, 1, "2026-12-01"),
            q("2026-01-01", "2026-12-31", 9, "2026-02-01", form="10-K"),
        ]}},
        "SalesRevenueNet": {"units": {"USD": [q(*NEW, 3, "2026-08-05")]}},
    }}}
    out = E.earnings_facts(facts, date(2026, 9, 1))
    assert out["quarters"][0]["revenue"] == "3"


def test_missing_concepts_are_noted():
    out = E.earnings_facts(build(revenue=[q(*NEW, 5, "2026-08-05")]), date(2026, 9, 1))
    assert out["quarters"][0]["net_income"] is None and out["quarters"][0]["eps_diluted"] is None
    assert out["notes"] == [
        "no quarter ending 350-380 days before the newest quarter; growth unavailable",
        "missing concept: net_income", "missing concept: eps_diluted",
        "missing concept: cash", "missing concept: shares_outstanding",
    ]
    assert out["latest_instant"] == {"cash": None, "shares_outstanding": None}


# ---------------- instants ----------------

def test_instant_picks_latest_end_then_latest_filed():
    cash = [
        inst("2026-03-31", 10, "2026-05-07"),
        inst("2026-06-30", 20, "2026-08-05"),
        inst("2026-06-30", 25, "2026-08-20", form="10-Q/A"),
    ]
    out = E.earnings_facts(build(revenue=[q(*NEW, 5, "2026-08-05")], cash=cash), date(2026, 9, 1))
    assert out["latest_instant"]["cash"] == {
        "value": "25", "end": "2026-06-30", "form": "10-Q",
        "first_filed": "2026-08-05", "last_filed": "2026-08-20"}
    out = E.earnings_facts(build(revenue=[q(*NEW, 5, "2026-08-05")], cash=cash), date(2026, 8, 10))
    assert out["latest_instant"]["cash"]["value"] == "20"


def test_instant_ignores_duration_values_and_bad_forms():
    cash = [
        q("2026-04-01", "2026-06-30", 999, "2026-08-05"),            # has a start: not an instant
        inst("2026-06-30", 111, "2026-08-05", form="8-K"),           # form not allowed
        inst("2026-03-31", 7, "2026-05-07"),
    ]
    out = E.earnings_facts(build(revenue=[q(*NEW, 5, "2026-08-05")], cash=cash), date(2026, 9, 1))
    assert out["latest_instant"]["cash"]["value"] == "7"


def test_instant_future_filed_excluded():
    cash = [inst("2026-09-30", 600, "2026-11-10"), inst("2026-06-30", 540, "2026-08-05")]
    out = E.earnings_facts(build(revenue=[q(*NEW, 5, "2026-08-05")], cash=cash), NOV3)
    assert out["latest_instant"]["cash"]["value"] == "540"


# ---------------- refusals ----------------

@pytest.mark.parametrize("bad", [{}, {"facts": None}, {"facts": []}, None, [], "x", 5])
def test_no_facts_refused(bad):
    assert E.earnings_facts(bad, NOV3) == {
        "ok": False, "reason": "companyfacts has no 'facts' object"}


def test_empty_facts_object_has_no_quarterly_data():
    out = E.earnings_facts({"facts": {}}, NOV3)
    assert out == {"ok": False, "reason": "no quarterly data filed on or before 2026-11-03"}


def test_datetime_as_of_refused(cf):
    for bad in (datetime(2026, 11, 3, 12, 0), "2026-11-03", None, 20261103):
        out = E.earnings_facts(cf, bad)
        assert out["ok"] is False and out["reason"].startswith("as_of must be a datetime.date")


@pytest.mark.parametrize("bad", [0, -1, True, False, "4", 2.0, None])
def test_bad_quarters_refused(cf, bad):
    assert E.earnings_facts(cf, NOV3, quarters=bad) == {
        "ok": False, "reason": "quarters must be an integer >= 1"}


# ---------------- malformed entries ----------------

def test_malformed_entries_skipped_and_counted():
    good = q(*NEW, 5, "2026-08-05")
    rev = [
        good,
        "not a dict",
        q(*NEW, "abc", "2026-08-05"),                    # bad val
        q(*NEW, True, "2026-08-05"),                     # bool val
        q(*NEW, float("inf"), "2026-08-05"),             # non-finite
        {**q(*NEW, 5, "2026-08-05"), "end": "nope"},     # bad end
        {**q(*NEW, 5, "2026-08-05"), "filed": None},     # missing filed
        {**q(*NEW, 5, "2026-08-05"), "form": 10},        # non-str form
        {k: v for k, v in q(*NEW, 5, "2026-08-05").items() if k != "start"},  # duration w/o start
        {**q(*NEW, 5, "2026-08-05"), "start": "garbage"},
    ]
    out = E.earnings_facts(build(revenue=rev), date(2026, 9, 1))
    assert out["ok"] is True
    assert [r["revenue"] for r in out["quarters"]] == ["5"]
    assert "skipped 9 malformed entries" in out["notes"]


def test_malformed_instant_entries_counted():
    cash = [{"end": "x", "val": 1, "filed": "2026-08-05", "form": "10-Q"},
            inst("2026-06-30", 4, "2026-08-05")]
    out = E.earnings_facts(build(revenue=[q(*NEW, 5, "2026-08-05")], cash=cash), date(2026, 9, 1))
    assert out["latest_instant"]["cash"]["value"] == "4"
    assert "skipped 1 malformed entries" in out["notes"]


def test_unusable_concept_shapes_do_not_raise():
    facts = {"facts": {"us-gaap": {
        "Revenues": {"units": {"USD": "oops"}},
        "NetIncomeLoss": "oops",
        "EarningsPerShareDiluted": {"units": []},
        "CashAndCashEquivalentsAtCarryingValue": None,
    }, "dei": 5}}
    assert E.earnings_facts(facts, NOV3)["ok"] is False


def test_bad_cik_noted_not_raised():
    cfx = build(revenue=[q(*NEW, 5, "2026-08-05")])
    cfx["cik"] = "abc"
    del cfx["entityName"]
    out = E.earnings_facts(cfx, date(2026, 9, 1))
    assert out["cik"] is None and out["entity"] is None
    assert "companyfacts has no valid cik" in out["notes"]


# ---------------- cik_for_symbol ----------------

MAP = {"ABCD": "0000012345", "AAPL": "0000320193"}


@pytest.mark.parametrize("sym", ["ABCD", "abcd", "  abcd  "])
def test_cik_for_symbol_found(sym):
    assert E.cik_for_symbol(sym, MAP) == "0000012345"


@pytest.mark.parametrize(("sym", "m"), [
    ("ZZZZ", MAP), ("", MAP), (None, MAP), (5, MAP), ("ABCD", None), ("ABCD", []),
    ("ABCD", {"ABCD": 12345}), ("ABCD", {}),
])
def test_cik_for_symbol_none(sym, m):
    assert E.cik_for_symbol(sym, m) is None


# ---------------- fetch_company_facts ----------------

def test_fetch_company_facts_url_headers_and_limiter(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", f"  {UA}  ")
    lim, _ = limiter()
    op = Opener([load_fixture("sec_companyfacts_abcd.json")])
    out = E.fetch_company_facts(12345, op, limiter=lim)
    assert out["entityName"] == "ABCD Holdings Inc"
    (req,) = op.requests
    assert req.full_url == "https://data.sec.gov/api/xbrl/companyfacts/CIK0000012345.json"
    assert headers(req)["user-agent"] == UA
    assert len(lim._calls) == 1


def test_fetch_company_facts_uses_module_limiter_by_default(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", UA)
    lim, _ = limiter()
    monkeypatch.setattr(E, "SEC_LIMITER", lim)
    E.fetch_company_facts("0000012345", Opener([{"facts": {}}]))
    assert len(lim._calls) == 1


@pytest.mark.parametrize("value", [None, "", "   ", "Your Name you@example.com"])
def test_fetch_company_facts_ua_rules(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    else:
        monkeypatch.setenv("SEC_USER_AGENT", value)
    op = Opener([])
    lim, _ = limiter()
    with pytest.raises(RuntimeError, match="SEC_USER_AGENT"):
        E.fetch_company_facts("12345", op, limiter=lim)
    assert op.requests == [] and len(lim._calls) == 0


@pytest.mark.parametrize("cik", ["abc", 0, "-5", "", None, 12345678901, "../1"])
def test_fetch_company_facts_invalid_cik(monkeypatch, cik):
    monkeypatch.setenv("SEC_USER_AGENT", UA)
    op = Opener([])
    with pytest.raises(ValueError):
        E.fetch_company_facts(cik, op, limiter=limiter()[0])
    assert op.requests == []


@pytest.mark.parametrize("body", [[1], {"message": "nope"}, {"error": "x"}])
def test_fetch_company_facts_bad_bodies(monkeypatch, body):
    monkeypatch.setenv("SEC_USER_AGENT", UA)
    with pytest.raises(RuntimeError):
        E.fetch_company_facts("12345", Opener([body]), limiter=limiter()[0])


def test_fetch_company_facts_without_opener_hits_guard(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", UA)
    with pytest.raises(RuntimeError, match="network access in tests"):
        E.fetch_company_facts("12345", limiter=limiter()[0])


def test_fetch_company_facts_body_without_facts_is_returned_and_then_refused(monkeypatch):
    # get_json only rejects error payloads; a body lacking "facts" passes through and
    # earnings_facts is the layer that refuses it.
    monkeypatch.setenv("SEC_USER_AGENT", UA)
    out = E.fetch_company_facts("12345", Opener([{"other": 1}]), limiter=limiter()[0])
    assert E.earnings_facts(out, NOV3)["ok"] is False


# ---------------- realistic fixture: comparatives, YTD, stale concept ----------------
# sec_companyfacts_abcd_realistic.json. Revenue is under RevenueFromContract... (current);
# "Revenues" has only a 2017 quarter. Each later 10-Q repeats the prior-year quarter as a
# comparative with the LATER filing's fy/fp. 6- and 9-month YTD durations are present.
# Q1 2025 comparative was restated 1,000,000 -> 1,010,000 in the 2026-05-07 10-Q; the Q3 2025
# comparative 1,200,000 -> 1,210,000 in the 2026-11-03 10-Q.

@pytest.fixture
def real():
    return load_fixture("sec_companyfacts_abcd_realistic.json")


def by_end(out):
    return {r["end"]: r for r in out["quarters"]}


def test_b1_current_concept_beats_stale_first_concept(real):
    out = E.earnings_facts(real, NOV3, quarters=20)
    assert out["concepts"] == {
        "revenue": "RevenueFromContractWithCustomerExcludingAssessedTax",
        "net_income": "NetIncomeLoss",
        "eps_diluted": "EarningsPerShareDiluted",
        "cash": "CashAndCashEquivalentsAtCarryingValue",
        "shares_outstanding": "EntityCommonStockSharesOutstanding",
    }
    ends = [r["end"] for r in out["quarters"]]
    assert "2017-03-31" not in ends
    assert ends[0] == "2026-09-30" and out["quarters"][0]["revenue"] == "1400000"


def test_b1_concepts_are_never_mixed(real):
    out = E.earnings_facts(real, NOV3, quarters=20)
    assert all(r["revenue"] != "500000" for r in out["quarters"])  # the 2017 value


def test_b1_stale_concept_alone_is_still_used_when_nothing_newer():
    facts = build(revenue=[q("2017-01-01", "2017-03-31", 500000, "2017-05-04")])
    out = E.earnings_facts(facts, date(2017, 6, 1))
    assert out["concepts"]["revenue"] == "Revenues"
    assert out["quarters"][0]["revenue"] == "500000"


def test_b1_tie_goes_to_listed_priority():
    both = {"facts": {"us-gaap": {
        "Revenues": {"units": {"USD": [q(*NEW, 1, "2026-08-05")]}},
        "SalesRevenueNet": {"units": {"USD": [q(*NEW, 3, "2026-08-05")]}},
    }}}
    out = E.earnings_facts(both, date(2026, 9, 1))
    assert out["concepts"]["revenue"] == "Revenues" and out["quarters"][0]["revenue"] == "1"


def test_b1_newer_lower_priority_concept_wins_over_older_higher_priority():
    facts = {"facts": {"us-gaap": {
        "Revenues": {"units": {"USD": [q("2025-04-01", "2025-06-30", 1, "2025-08-05")]}},
        "SalesRevenueNet": {"units": {"USD": [q(*NEW, 3, "2026-08-05")]}},
    }}}
    out = E.earnings_facts(facts, date(2026, 9, 1))
    assert out["concepts"]["revenue"] == "SalesRevenueNet"
    assert [r["revenue"] for r in out["quarters"]] == ["3"]


def test_b1_concepts_none_when_missing():
    out = E.earnings_facts(build(revenue=[q(*NEW, 5, "2026-08-05")]), date(2026, 9, 1))
    assert out["concepts"]["net_income"] is None and out["concepts"]["cash"] is None
    assert out["concepts"]["revenue"] == "Revenues"


def test_b2_labels_come_from_the_earliest_filing(real):
    rows = by_end(E.earnings_facts(real, NOV3, quarters=20))
    q3_25 = rows["2025-09-30"]
    # first reported in the 2025-11-06 10-Q (fy 2025 Q3); repeated in the 2026-11-03 10-Q
    assert (q3_25["fy"], q3_25["fp"], q3_25["form"]) == (2025, "Q3", "10-Q")
    assert (q3_25["first_filed"], q3_25["last_filed"]) == ("2025-11-06", "2026-11-03")
    q1_25 = rows["2025-03-31"]
    assert (q1_25["fy"], q1_25["fp"]) == (2025, "Q1")  # not the 2026 Q1 label of the re-filing
    assert (q1_25["first_filed"], q1_25["last_filed"]) == ("2025-05-08", "2026-05-07")
    q2_24 = rows["2024-06-30"]
    assert (q2_24["fy"], q2_24["fp"]) == (2024, "Q2")
    assert (q2_24["first_filed"], q2_24["last_filed"]) == ("2024-08-08", "2025-08-07")
    assert "filed" not in q3_25


def test_b2_value_comes_from_the_latest_filing_known_at_as_of(real):
    after = by_end(E.earnings_facts(real, NOV3, quarters=20))
    assert after["2025-09-30"]["revenue"] == "1210000"      # restated by the 2026-11-03 10-Q
    assert after["2025-03-31"]["revenue"] == "1010000"      # restated by the 2026-05-07 10-Q
    assert after["2025-06-30"]["revenue"] == "1100000"      # comparative unchanged
    before = by_end(E.earnings_facts(real, date(2026, 11, 2), quarters=20))
    assert before["2025-09-30"]["revenue"] == "1200000"     # restatement not yet public
    assert before["2025-09-30"]["last_filed"] == "2025-11-06"
    assert "2026-09-30" not in before


def test_recast_comparative_only_when_visible_and_returned(real):
    # Issue #51: a changed comparative value from a NON-/A filing is "recast_comparative",
    # never "restatement". Q3 2025 (1,200,000 -> 1,210,000 in the 2026-11-03 10-Q) is the 5th
    # newest quarter once Q4 2025 is derived, so quarters=4 does not return it...
    assert E.earnings_facts(real, NOV3)["catalysts"] == ["recent_10q"]
    # ...and a wider window does.
    out5 = E.earnings_facts(real, NOV3, quarters=5)
    assert out5["catalysts"] == ["recast_comparative", "recent_10q"]
    # a day earlier the restated comparative is not public: no recast
    assert E.earnings_facts(real, date(2026, 11, 2), quarters=5)["catalysts"] == []
    # Q1 2025 (recast 2026-05-07) is returned only with a wider window (documented behaviour)
    oct1 = date(2026, 10, 1)
    assert E.earnings_facts(real, oct1)["catalysts"] == []
    assert E.earnings_facts(real, oct1, quarters=10)["catalysts"] == ["recast_comparative"]


def test_split_adjusted_eps_recast_is_not_a_restatement():
    # EPS 0.40 as first filed, 0.20 in a later 10-Q after a 2-for-1 split: a recast comparative.
    eps = [
        q(*OLD, 0.40, "2025-08-05", fy=2025),
        q(*NEW, 0.25, "2026-08-05"),
        q(*OLD, 0.20, "2026-08-05"),  # same period repeated, split adjusted, form 10-Q
    ]
    out = E.earnings_facts(build(eps=eps), date(2026, 9, 30))
    by = {r["end"]: r for r in out["quarters"]}
    assert by["2025-06-30"]["eps_diluted"] == "0.2"
    assert out["catalysts"] == ["recast_comparative"]
    assert "restatement" not in out["catalysts"]


def test_10q_amendment_is_a_restatement_not_a_recast():
    rev = [
        q(*NEW, 100, "2026-08-05"),
        q(*NEW, 110, "2026-08-20", form="10-Q/A"),
    ]
    out = E.earnings_facts(build(revenue=rev), date(2026, 9, 30))
    assert out["catalysts"] == ["restatement"]


def test_10k_amendment_is_a_restatement():
    rev = [
        q("2025-10-01", "2025-12-31", 100, "2026-02-25", form="10-K"),
        q("2025-10-01", "2025-12-31", 101, "2026-03-20", form="10-K/A"),
    ]
    assert E.earnings_facts(build(revenue=rev), date(2026, 6, 1))["catalysts"] == ["restatement"]


def test_same_value_in_later_filing_is_neither_recast_nor_restatement():
    rev = [q(*NEW, 100, "2026-08-05"), q(*NEW, 100, "2026-11-05")]
    assert E.earnings_facts(build(revenue=rev), date(2026, 12, 1))["catalysts"] == []


def test_restatement_window_follows_quarters_for_amendments():
    # An amended OLD quarter fires only when it is among the returned quarters.
    rev = [
        q(*OLD, 90, "2025-08-05", fy=2025), q(*OLD, 95, "2025-09-10", form="10-Q/A", fy=2025),
        q("2025-07-01", "2025-09-30", 100, "2025-11-05", fy=2025),
        q("2025-10-01", "2025-12-31", 110, "2026-02-25"),
        q("2026-01-01", "2026-03-31", 120, "2026-05-05"),
        q(*NEW, 130, "2026-08-05"),
    ]
    d = date(2026, 12, 1)
    assert "restatement" not in E.earnings_facts(build(revenue=rev), d, quarters=4)["catalysts"]
    assert "restatement" in E.earnings_facts(build(revenue=rev), d, quarters=5)["catalysts"]


def test_restatement_catalyst_for_amendment_form(cf):
    assert E.earnings_facts(cf, NOV3)["catalysts"] == ["restatement"]  # 10-Q/A supplied the value


def test_growth_uses_restated_comparative(real):
    # Q3'26 1,400,000 vs restated Q3'25 1,210,000: 190,000 / 1,210,000 * 100 = 15.7024.. -> 15.70
    g = E.earnings_facts(real, NOV3)["growth"]
    assert g == {"revenue_yoy_pct": "15.70", "net_income_yoy_pct": "25.00",
                 "eps_yoy_pct": "25.00"}
    # a day earlier: Q2'26 1,250,000 vs Q2'25 1,100,000 = 13.636.. -> 13.64 ; NI 20/110 = 18.18
    g = E.earnings_facts(real, date(2026, 11, 2))["growth"]
    assert g == {"revenue_yoy_pct": "13.64", "net_income_yoy_pct": "18.18",
                 "eps_yoy_pct": "18.18"}


@pytest.mark.parametrize(("as_of", "expected"), [
    (date(2026, 11, 3), ["recent_10q"]),   # 0 days after the 10-Q
    (date(2026, 11, 8), ["recent_10q"]),   # 5 days: still recent
    (date(2026, 11, 9), []),               # 6 days: no longer recent
    (date(2026, 11, 2), []),                              # before the filing
])
def test_recent_10q_window_is_five_days(real, as_of, expected):
    assert E.earnings_facts(real, as_of)["catalysts"] == expected


def test_recent_10q_boundaries_on_synthetic_data():
    from datetime import timedelta
    rows = [q(*NEW, 5, "2026-08-05")]
    for days, present in [(0, True), (5, True), (6, False)]:
        out = E.earnings_facts(build(revenue=rows), date(2026, 8, 5) + timedelta(days=days))
        assert ("recent_10q" in out["catalysts"]) is present, days


def test_recent_10k_from_a_recent_10k_instant(real):
    out = E.earnings_facts(real, date(2026, 2, 27))
    assert out["catalysts"] == ["recent_10k"]   # cash at 2025-12-31 came from the 10-K filed 2-25
    assert out["latest_instant"]["cash"]["form"] == "10-K"
    assert E.earnings_facts(real, date(2026, 3, 3))["catalysts"] == []  # 6 days later


def test_recent_10k_from_newest_quarter_form():
    # a 91-day period filed on a 10-K is treated as a quarter by the duration rule
    rows = [q("2025-10-01", "2025-12-31", 5, "2026-02-25", form="10-K")]
    out = E.earnings_facts(build(revenue=rows), date(2026, 2, 26))
    assert out["catalysts"] == ["recent_10k"]


def test_catalysts_are_sorted_and_from_the_allowed_set(real):
    for as_of in (NOV3, date(2026, 11, 8), date(2026, 2, 27), date(2026, 10, 1)):
        c = E.earnings_facts(real, as_of, quarters=10)["catalysts"]
        allowed = {"recent_10q", "recent_10k", "restatement", "recast_comparative"}
        assert c == sorted(c) and set(c) <= allowed


def test_ytd_durations_are_skipped(real):
    out = E.earnings_facts(real, NOV3, quarters=50)
    assert all(
        (date.fromisoformat(r["end"]) - date.fromisoformat(r["start"])).days <= 100
        for r in out["quarters"]
    )
    starts = {r["start"] for r in out["quarters"]}
    assert "2025-01-01" in starts                       # the Q1 2025 quarter, 89 days
    assert "2026-01-01" in starts                       # the Q1 2026 quarter
    revenues = {r["revenue"] for r in out["quarters"]}
    assert not revenues & {"2100000", "3300000", "4600000", "2400000", "3800000"}
    assert "220000" not in {r["net_income"] for r in out["quarters"]}
    # revenue: 6mo 2025, 9mo 2025, FY 2025 10-K, 6mo 2026, 9mo 2026 ; net income: 6mo 2026 => 6
    # (the 9-month and full-year entries are used only to derive Q4; EPS is never derived)
    assert out["notes"] == [
        "eps_diluted not derived for Q4 ending 2025-12-31 "
        "(share counts differ; EPS is never derived by subtraction)",
        "skipped 6 non-quarterly duration entries (full-year/year-to-date; "
        "used only to derive Q4 where both are filed)",
    ]


def test_ytd_count_depends_on_as_of(real):
    # at 2026-10-01 the 9-month 2026 YTD (filed 2026-11-03) is not public: 5 skipped
    out = E.earnings_facts(real, date(2026, 10, 1))
    assert out["notes"] == [
        "eps_diluted not derived for Q4 ending 2025-12-31 "
        "(share counts differ; EPS is never derived by subtraction)",
        "skipped 5 non-quarterly duration entries (full-year/year-to-date; "
        "used only to derive Q4 where both are filed)",
    ]


def test_latest_filed_is_max_first_filed(real):
    assert E.earnings_facts(real, NOV3)["latest_filed"] == "2026-11-03"
    # the restated 2025 comparatives (last_filed 2026-*) do not move it
    assert E.earnings_facts(real, date(2026, 11, 2))["latest_filed"] == "2026-08-05"


def test_instants_report_form_and_first_last_filed(real):
    out = E.earnings_facts(real, NOV3)
    assert out["latest_instant"]["cash"] == {
        "value": "600000", "end": "2026-09-30", "form": "10-Q",
        "first_filed": "2026-11-03", "last_filed": "2026-11-03"}
    assert out["latest_instant"]["shares_outstanding"]["value"] == "10200000"


def test_realistic_result_is_json_serialisable(real):
    import json
    json.dumps(E.earnings_facts(real, NOV3, quarters=20))


def test_extreme_growth_ratio_is_none_with_note():
    # (1E+999999 - 1E-999999) / 1E-999999 overflows decimal's exponent range
    rows = [q(*OLD, "1E-999999", "2025-08-05"), q(*NEW, "1E+999999", "2026-08-05")]
    out = E.earnings_facts(build(revenue=rows), date(2026, 9, 1))
    assert out["ok"] is True
    assert out["growth"]["revenue_yoy_pct"] is None
    assert "revenue_yoy_pct not computable (extreme ratio)" in out["notes"]


# ---------------- issue #54: derived Q4 = full year - 9-month YTD ----------------

FY25 = ("2025-01-01", "2025-12-31")    # 364 days
NINE25 = ("2025-01-01", "2025-09-30")  # 272 days
FY24 = ("2024-01-01", "2024-12-31")
NINE24 = ("2024-01-01", "2024-09-30")


def synth(nine_filed="2025-11-05", fy_filed="2026-02-25", extra_rev=()):
    rev = [
        q(*NINE25, 3000, nine_filed, fy=2025, fp="Q3"),
        q(*FY25, 4000, fy_filed, form="10-K", fy=2025, fp="FY"),
        q("2025-07-01", "2025-09-30", 1100, "2025-11-05", fy=2025, fp="Q3"),
        *extra_rev,
    ]
    ni = [
        q(*NINE25, 300, nine_filed, fy=2025, fp="Q3"),
        q(*FY25, 420, fy_filed, form="10-K", fy=2025, fp="FY"),
        q("2025-07-01", "2025-09-30", 110, "2025-11-05", fy=2025, fp="Q3"),
    ]
    eps = [
        q(*NINE25, 1.00, nine_filed, fy=2025, fp="Q3"),
        q(*FY25, 1.40, fy_filed, form="10-K", fy=2025, fp="FY"),
        q("2025-07-01", "2025-09-30", 0.33, "2025-11-05", fy=2025, fp="Q3"),
    ]
    return build(revenue=rev, net_income=ni, eps=eps)


def test_derived_q4_values_fields_and_sources():
    out = E.earnings_facts(synth(), date(2026, 3, 1))
    row = out["quarters"][0]
    # revenue: 4,000 (FY2025) - 3,000 (9M 2025) = 1,000 ; net income: 420 - 300 = 120
    assert (row["revenue"], row["net_income"]) == ("1000", "120")
    assert row["start"] == "2025-10-01" and row["end"] == "2025-12-31"  # 9M end + 1 day .. FY end
    assert row["fp"] == "Q4" and row["fy"] == 2025
    assert row["derived"] is True and row["derived_metrics"] == ["revenue", "net_income"]
    assert row["sources"] == {
        "full_year": {"form": "10-K", "first_filed": "2026-02-25"},
        "nine_months": {"form": "10-Q", "first_filed": "2025-11-05"},
    }
    assert row["first_filed"] == "2026-02-25" and row["last_filed"] == "2026-02-25"
    # the real quarter before it is not marked derived and carries no sources
    prev = out["quarters"][1]
    assert prev["end"] == "2025-09-30" and prev["derived"] is False
    assert prev["derived_metrics"] == [] and "sources" not in prev


def test_derived_q4_eps_is_none_with_a_note():
    out = E.earnings_facts(synth(), date(2026, 3, 1))
    assert out["quarters"][0]["eps_diluted"] is None  # 1.40 - 1.00 would be wrong: shares differ
    assert "eps_diluted" not in out["quarters"][0]["derived_metrics"]
    assert (
        "eps_diluted not derived for Q4 ending 2025-12-31 "
        "(share counts differ; EPS is never derived by subtraction)"
    ) in out["notes"]


def test_q4_not_derived_when_a_real_quarter_exists():
    real_q4 = q("2025-10-01", "2025-12-31", 1050, "2026-02-25", form="10-K", fy=2025, fp="Q4")
    out = E.earnings_facts(synth(extra_rev=[real_q4]), date(2026, 3, 1))
    row = out["quarters"][0]
    assert row["end"] == "2025-12-31" and row["revenue"] == "1050"  # not 1,000
    # net income has no real Q4, so only that metric is derived on the same period
    assert row["derived_metrics"] == ["net_income"] and row["net_income"] == "120"
    assert row["derived"] is True
    only_rev = build(revenue=[
        q(*NINE25, 3000, "2025-11-05"), q(*FY25, 4000, "2026-02-25", form="10-K"), real_q4])
    out = E.earnings_facts(only_rev, date(2026, 3, 1))
    assert out["quarters"][0]["revenue"] == "1050"
    assert out["quarters"][0]["derived"] is False and "sources" not in out["quarters"][0]


def test_q4_not_derived_when_nine_month_filed_after_as_of():
    late = synth(nine_filed="2026-03-10")
    out = E.earnings_facts(late, date(2026, 3, 1))
    assert [r["end"] for r in out["quarters"]] == ["2025-09-30"]  # nothing derived
    assert not any(r["derived"] for r in out["quarters"])
    out = E.earnings_facts(late, date(2026, 3, 11))  # now both are public
    row = out["quarters"][0]
    assert row["derived"] is True and row["revenue"] == "1000"
    assert row["first_filed"] == "2026-03-10"  # the later of the two sources


def test_q4_not_derived_when_full_year_not_yet_filed():
    out = E.earnings_facts(synth(), date(2026, 2, 24))  # 10-K filed 2026-02-25
    assert [r["end"] for r in out["quarters"]] == ["2025-09-30"]
    assert not any(r["derived"] for r in out["quarters"])


def test_q4_not_derived_without_matching_start_dates():
    rev = [
        q("2025-02-01", "2025-09-30", 3000, "2025-11-05"),   # 9M starts a month late
        q(*FY25, 4000, "2026-02-25", form="10-K"),
        q("2025-07-01", "2025-09-30", 1100, "2025-11-05"),
    ]
    out = E.earnings_facts(build(revenue=rev), date(2026, 3, 1))
    assert not any(r["derived"] for r in out["quarters"])


def test_yoy_growth_uses_derived_rows():
    rev = [
        q(*NINE24, 2700, "2024-11-05", fy=2024), q(*FY24, 3700, "2025-02-25", form="10-K"),
        q(*NINE25, 3000, "2025-11-05"), q(*FY25, 4000, "2026-02-25", form="10-K"),
    ]
    ni = [
        q(*NINE24, 300, "2024-11-05", fy=2024), q(*FY24, 400, "2025-02-25", form="10-K"),
        q(*NINE25, 300, "2025-11-05"), q(*FY25, 420, "2026-02-25", form="10-K"),
    ]
    out = E.earnings_facts(build(revenue=rev, net_income=ni), date(2026, 3, 1))
    new, old = out["quarters"][0], out["quarters"][1]
    assert (new["end"], new["derived"], new["revenue"]) == ("2025-12-31", True, "1000")
    assert (old["end"], old["derived"], old["revenue"]) == ("2024-12-31", True, "1000")
    # revenue Q4'25 = 4,000 - 3,000 = 1,000 ; Q4'24 = 3,700 - 2,700 = 1,000 -> 0.00%
    assert out["growth"]["revenue_yoy_pct"] == "0.00"
    # net income Q4'25 = 420 - 300 = 120 ; Q4'24 = 400 - 300 = 100 -> (120-100)/100 = 20.00%
    assert out["growth"]["net_income_yoy_pct"] == "20.00"
    assert out["growth"]["eps_yoy_pct"] is None  # no EPS series at all


def test_yoy_growth_against_a_derived_prior_year_quarter():
    # newest quarter is a REAL Q4'25; the year-ago Q4'24 is derived: 3,700 - 2,700 = 1,000
    rev = [
        q(*NINE24, 2700, "2024-11-05", fy=2024), q(*FY24, 3700, "2025-02-25", form="10-K"),
        q("2025-10-01", "2025-12-31", 1250, "2026-02-25"),
    ]
    out = E.earnings_facts(build(revenue=rev), date(2026, 3, 1))
    assert out["quarters"][1]["derived"] is True
    assert out["growth"]["revenue_yoy_pct"] == "25.00"  # (1,250 - 1,000) / 1,000


def test_derived_q4_on_realistic_fixture():
    real = load_fixture("sec_companyfacts_abcd_realistic.json")
    out = E.earnings_facts(real, NOV3)
    row = out["quarters"][3]
    # revenue FY2025 10-K 4,600,000 - 9M 2025 3,300,000 = 1,300,000
    assert (row["end"], row["revenue"], row["fp"], row["derived"]) == (
        "2025-12-31", "1300000", "Q4", True)
    assert row["net_income"] is None and row["eps_diluted"] is None  # no FY net income there
    assert row["derived_metrics"] == ["revenue"]
    assert row["sources"]["full_year"] == {"form": "10-K", "first_filed": "2026-02-25"}
    assert row["sources"]["nine_months"] == {"form": "10-Q", "first_filed": "2025-11-06"}
    # point in time: before the 10-K there is no Q4 and Q3'25 is the newest 2025 quarter
    early = E.earnings_facts(real, date(2026, 2, 24))
    assert early["quarters"][0]["end"] == "2025-09-30" and not early["quarters"][0]["derived"]


def test_derived_result_is_json_serialisable():
    import json
    json.dumps(E.earnings_facts(synth(), date(2026, 3, 1)))


# ---------------- #54 follow-ups: recast guard, non-positive revenue, odd shapes ----------------

def recast_note(metric, end):
    return (
        f"Q4 not derived for {metric} ending {end}: full-year figures were recast; "
        "9-month and full-year values may be on different bases"
    )


def fyq(start, end, val, filed, form="10-K", fy=2025, fp="FY"):
    return q(start, end, val, filed, form=form, fy=fy, fp=fp)


def test_discontinued_ops_recast_blocks_derivation_and_uses_real_quarters():
    # FY2025 10-K (filed 2026-02-15) moves a business to discontinued ops: FY2025 is reported
    # as 1,005 and the FY2024 comparative is recast from 1,220 to 915. The 9M 2025 figure
    # (990) is still on the OLD basis, so 1,005 - 990 = 15 would be nonsense (true Q4 is ~263).
    rev = [
        q("2024-01-01", "2024-09-30", 900, "2024-11-01", fy=2024, fp="Q3"),
        q("2024-07-01", "2024-09-30", 300, "2024-11-01", fy=2024, fp="Q3"),
        fyq("2024-01-01", "2024-12-31", 1220, "2025-02-15", fy=2024),
        q("2025-01-01", "2025-03-31", 330, "2025-05-01", fy=2025, fp="Q1"),
        q("2025-04-01", "2025-06-30", 330, "2025-08-01", fy=2025, fp="Q2"),
        q("2025-07-01", "2025-09-30", 330, "2025-11-01", fy=2025, fp="Q3"),
        q("2025-01-01", "2025-09-30", 990, "2025-11-01", fy=2025, fp="Q3"),
        q("2024-01-01", "2024-09-30", 900, "2025-11-01", fy=2025, fp="Q3"),
        fyq("2025-01-01", "2025-12-31", 1005, "2026-02-15"),
        fyq("2024-01-01", "2024-12-31", 915, "2026-02-15"),
    ]
    out = E.earnings_facts(build(revenue=rev), date(2026, 2, 20), quarters=4)
    assert not any(r["derived"] for r in out["quarters"])
    assert [r["end"] for r in out["quarters"]] == [
        "2025-09-30", "2025-06-30", "2025-03-31", "2024-09-30"]
    assert recast_note("revenue", "2025-12-31") in out["notes"]
    # newest row and growth come from real quarters: Q3 2025 330 vs Q3 2024 300 -> 10.00%
    assert out["quarters"][0]["revenue"] == "330"
    assert out["growth"]["revenue_yoy_pct"] == "10.00"


def test_recast_guard_rule_a_changed_full_year_value_blocks():
    # the 10-K/A changes FY2025 from 1,300 to 1,310: two distinct FY values -> no derivation
    rev = [
        q("2025-07-01", "2025-09-30", 330, "2025-11-01"),
        q("2025-01-01", "2025-09-30", 990, "2025-11-01"),
        fyq("2025-01-01", "2025-12-31", 1300, "2026-02-15"),
        fyq("2025-01-01", "2025-12-31", 1310, "2026-03-15", form="10-K/A"),
    ]
    out = E.earnings_facts(build(revenue=rev), date(2026, 3, 20))
    assert [r["end"] for r in out["quarters"]] == ["2025-09-30"]
    assert recast_note("revenue", "2025-12-31") in out["notes"]


def test_recast_guard_rule_a_same_value_10ka_still_derives():
    # the 10-K/A repeats FY2025 = 1,300 unchanged: one distinct value, so Q4 = 1,300 - 990 = 310
    rev = [
        q("2025-07-01", "2025-09-30", 330, "2025-11-01"),
        q("2025-01-01", "2025-09-30", 990, "2025-11-01"),
        fyq("2025-01-01", "2025-12-31", 1300, "2026-02-15"),
        fyq("2025-01-01", "2025-12-31", 1300, "2026-03-15", form="10-K/A"),
    ]
    out = E.earnings_facts(build(revenue=rev), date(2026, 3, 20))
    row = out["quarters"][0]
    assert (row["end"], row["revenue"], row["derived"]) == ("2025-12-31", "310", True)
    assert not any("not derived for revenue" in n for n in out["notes"])
    assert "restatement" in out["catalysts"]  # a /A filing supplied the full-year value


def test_blocked_q4_amended_10ka_flags_restatement_inside_window():
    # The 10-K/A changes FY2025 revenue, so Q4 is not derived (no Q4 row). The blocked
    # Q4 is still a returned quarter here, so its /A full-year source must flag restatement.
    rev = [
        q("2025-07-01", "2025-09-30", 330, "2025-11-01"),
        q("2025-01-01", "2025-09-30", 990, "2025-11-01"),
        fyq("2025-01-01", "2025-12-31", 1300, "2026-02-15"),
        fyq("2025-01-01", "2025-12-31", 1350, "2026-03-15", form="10-K/A"),
    ]
    out = E.earnings_facts(build(revenue=rev), date(2026, 3, 20), quarters=4)
    assert [r["end"] for r in out["quarters"]] == ["2025-09-30"]
    assert any("not derived for revenue" in n for n in out["notes"])
    assert "restatement" in out["catalysts"]


def test_blocked_q4_amended_10ka_outside_window_does_not_flag():
    rev = [
        q("2025-07-01", "2025-09-30", 330, "2025-11-01"),
        q("2025-01-01", "2025-09-30", 990, "2025-11-01"),
        fyq("2025-01-01", "2025-12-31", 1300, "2026-02-15"),
        fyq("2025-01-01", "2025-12-31", 1350, "2026-03-15", form="10-K/A"),
        q("2026-01-01", "2026-03-31", 400, "2026-05-05"),
    ]
    out = E.earnings_facts(build(revenue=rev), date(2026, 6, 1), quarters=1)
    assert [r["end"] for r in out["quarters"]] == ["2026-03-31"]
    assert "restatement" not in out["catalysts"]


def test_recast_guard_rule_b_prior_year_recast_in_the_10k_blocks():
    # FY2025 is unchanged at 1,300, but the same 10-K recasts FY2024 from 1,200 to 1,100:
    # the 10-K is on a new basis, the 9M (990, old 10-Q) may not be -> no derivation
    rev = [
        fyq("2024-01-01", "2024-12-31", 1200, "2025-02-15", fy=2024),
        q("2025-07-01", "2025-09-30", 330, "2025-11-01"),
        q("2025-01-01", "2025-09-30", 990, "2025-11-01"),
        fyq("2025-01-01", "2025-12-31", 1300, "2026-02-15"),
        fyq("2024-01-01", "2024-12-31", 1100, "2026-02-15"),
    ]
    out = E.earnings_facts(build(revenue=rev), date(2026, 2, 20))
    assert [r["end"] for r in out["quarters"]] == ["2025-09-30"]
    assert recast_note("revenue", "2025-12-31") in out["notes"]


def test_recast_guard_clean_company_still_derives():
    # no recast anywhere: FY2024 stays 1,200; Q4 2025 = 1,300 - 990 = 310
    rev = [
        fyq("2024-01-01", "2024-12-31", 1200, "2025-02-15", fy=2024),
        q("2025-07-01", "2025-09-30", 330, "2025-11-01"),
        q("2025-01-01", "2025-09-30", 990, "2025-11-01"),
        fyq("2025-01-01", "2025-12-31", 1300, "2026-02-15"),
    ]
    out = E.earnings_facts(build(revenue=rev), date(2026, 2, 20))
    assert out["quarters"][0]["revenue"] == "310" and out["quarters"][0]["derived"] is True
    assert not any("not derived for revenue" in n for n in out["notes"])


def test_recast_guard_point_in_time_before_the_recasting_10k():
    # a day before the 10-K (filed 2026-02-15) there is no FY2025: nothing derived, no note
    rev = [
        fyq("2024-01-01", "2024-12-31", 1200, "2025-02-15", fy=2024),
        q("2025-07-01", "2025-09-30", 330, "2025-11-01"),
        q("2025-01-01", "2025-09-30", 990, "2025-11-01"),
        fyq("2025-01-01", "2025-12-31", 1300, "2026-02-15"),
        fyq("2024-01-01", "2024-12-31", 1100, "2026-02-15"),
    ]
    out = E.earnings_facts(build(revenue=rev), date(2026, 2, 14))
    assert not any("not derived" in n and "revenue" in n for n in out["notes"])
    assert not any(r["derived"] for r in out["quarters"])


def test_recast_note_names_the_metric():
    ni = [
        q("2025-07-01", "2025-09-30", 33, "2025-11-01"),
        q("2025-01-01", "2025-09-30", 99, "2025-11-01"),
        fyq("2025-01-01", "2025-12-31", 130, "2026-02-15"),
        fyq("2025-01-01", "2025-12-31", 125, "2026-03-15", form="10-K/A"),
    ]
    out = E.earnings_facts(build(net_income=ni), date(2026, 3, 20))
    assert recast_note("net_income", "2025-12-31") in out["notes"]
    assert not any(r["derived"] for r in out["quarters"])


# ---- F3: non-positive derived revenue ----

def f3_data(fy_rev, fy_ni=60):
    rev = [
        q("2025-07-01", "2025-09-30", 330, "2025-11-01"),
        q("2025-01-01", "2025-09-30", 990, "2025-11-01"),
        fyq("2025-01-01", "2025-12-31", fy_rev, "2026-02-15"),
    ]
    ni = [
        q("2025-07-01", "2025-09-30", 33, "2025-11-01"),
        q("2025-01-01", "2025-09-30", 99, "2025-11-01"),
        fyq("2025-01-01", "2025-12-31", fy_ni, "2026-02-15"),
    ]
    return build(revenue=rev, net_income=ni)


def test_nine_months_above_full_year_gives_no_revenue_q4():
    # 900 (FY) - 990 (9M) = -90 revenue: impossible, so it is not emitted
    out = E.earnings_facts(f3_data(900), date(2026, 2, 20))
    row = out["quarters"][0]
    assert row["end"] == "2025-12-31"          # the row exists only because net income derived
    assert row["revenue"] is None
    assert "revenue" not in row["derived_metrics"]
    assert "Q4 revenue not derived for 2025-12-31: result would be -90" in out["notes"]


def test_zero_derived_revenue_is_not_emitted():
    out = E.earnings_facts(f3_data(990), date(2026, 2, 20))  # 990 - 990 = 0
    assert out["quarters"][0]["revenue"] is None
    assert "Q4 revenue not derived for 2025-12-31: result would be 0" in out["notes"]


def test_negative_derived_net_income_is_emitted():
    # net income FY 60 - 9M 99 = -39 (a loss-making Q4 is legitimate)
    out = E.earnings_facts(f3_data(900), date(2026, 2, 20))
    row = out["quarters"][0]
    assert row["net_income"] == "-39" and row["derived_metrics"] == ["net_income"]
    assert row["derived"] is True


def test_positive_derived_revenue_emitted_normally():
    out = E.earnings_facts(f3_data(1300), date(2026, 2, 20))  # 1,300 - 990 = 310
    assert out["quarters"][0]["revenue"] == "310"
    assert not any("Q4 revenue not derived" in n for n in out["notes"])


# ---- derived-Q4 shapes ----

def test_fy_from_10ka_and_nine_months_from_10qa_use_the_amended_values():
    # 9M: 990 (10-Q) then 995 (10-Q/A); FY: 1,300 (10-K) repeated unchanged by a 10-K/A.
    # The latest 9M value (995) is used: Q4 = 1,300 - 995 = 305.
    rev = [
        q("2025-01-01", "2025-09-30", 990, "2025-11-01"),
        q("2025-01-01", "2025-09-30", 995, "2025-12-01", form="10-Q/A"),
        q("2025-07-01", "2025-09-30", 330, "2025-11-01"),
        fyq("2025-01-01", "2025-12-31", 1300, "2026-02-15"),
        fyq("2025-01-01", "2025-12-31", 1300, "2026-03-15", form="10-K/A"),
    ]
    out = E.earnings_facts(build(revenue=rev), date(2026, 3, 20))
    row = out["quarters"][0]
    assert (row["end"], row["revenue"], row["derived"]) == ("2025-12-31", "305", True)
    assert "restatement" in out["catalysts"]
    # last_filed is the later source's latest filing (the 10-K/A, 2026-03-15)
    assert row["last_filed"] == "2026-03-15"


def test_fifty_three_week_non_december_year_derives_a_98_day_q4():
    # FY2025 = 2024-09-29..2025-10-04 (53 weeks); 9M = 2024-09-29..2025-06-28.
    # Q4 = 440 - 300 = 140, starting 2025-06-29, i.e. 98 days after the 9M end.
    rev = [
        q("2024-09-29", "2025-06-28", 300, "2025-08-01", fy=2025, fp="Q3"),
        q("2025-03-30", "2025-06-28", 100, "2025-08-01", fy=2025, fp="Q3"),
        fyq("2024-09-29", "2025-10-04", 440, "2025-11-15"),
    ]
    out = E.earnings_facts(build(revenue=rev), date(2025, 11, 20))
    row = out["quarters"][0]
    assert (row["start"], row["end"], row["revenue"], row["derived"]) == (
        "2025-06-29", "2025-10-04", "140", True)
    assert (date(2025, 10, 4) - date(2025, 6, 28)).days == 98
