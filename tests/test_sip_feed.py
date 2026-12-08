"""#271: one market-data feed setting (limits.market_data_feed, default "sip"), followed by the
scan snapshots, the order-time quote, the bars, the analysts' scan tool and the probe; the
feed recorded on run_day_scan entries and order records; a refused SIP request fails safe
(empty scan, no quote, an alert that the subscription may have lapsed), never an IEX
fallback. #21: the fetchers accept only known feeds. #212: bounded rejected_by_reason counts.

Offline. Every Alpaca reply here is SYNTHETIC, small and shaped like the real one (the SIP data
is licensed for personal use; no real reply is committed).
"""
from __future__ import annotations

import dataclasses
import io
import json
import urllib.error
import urllib.parse
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import pipeline.data as pdata
import pipeline.order_flow as of
import pipeline.probe_broker as pb
import pipeline.run_day as rd
from pipeline.order_flow import FeedQuotes, approve, propose, quote_feed, quotes_from
from tests.order_helpers import T0, events_clear, fresh_quote, sealed_ledger
from tests.test_orchestrator import clean_env, loopback_only  # noqa: F401  (autouse fixtures)
from tests.test_run_day import LIMITS as RD_LIMITS
from tests.test_run_day import SYMS, Clock, Data, entries, make_day
from tools import bars as B
from tools import scan as S
from tools.broker import BrokerError
from tools.config import (
    CONFIG_DIR,
    DEFAULT_MARKET_DATA_FEED,
    MARKET_DATA_FEEDS,
    limits_from_dict,
    load_limits,
)
from tools.feed import REQUEST_FEEDS, SIP_LAPSE_HINT, check_request_feed, sip_refusal

NY = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")
EXAMPLE_LIMITS = json.loads((CONFIG_DIR / "limits.example.json").read_text(encoding="utf-8"))
LIMITS = load_limits(CONFIG_DIR / "limits.example.json")


def limits_with(**over):
    return limits_from_dict({**EXAMPLE_LIMITS, **over})


def refused_403(path="/v2/stocks/snapshots"):
    """What tools.http raises for Alpaca's HTTP 403 (no SIP entitlement)."""
    return RuntimeError(f"HTTP 403 from {path}")


# ======================= the setting =======================

def test_the_default_feed_is_sip_and_the_example_config_says_so():
    assert DEFAULT_MARKET_DATA_FEED == "sip" and MARKET_DATA_FEEDS == ("sip", "iex")
    assert EXAMPLE_LIMITS["market_data_feed"] == "sip"
    assert LIMITS.market_data_feed == "sip"
    without = {k: v for k, v in EXAMPLE_LIMITS.items() if k != "market_data_feed"}
    assert limits_from_dict(without).market_data_feed == "sip"  # a missing key means sip


def test_iex_is_still_allowed():
    assert limits_with(market_data_feed="iex").market_data_feed == "iex"


@pytest.mark.parametrize("bad", ["SIP", "delayed_sip", "otc", "", None, 1, True, ["sip"]])
def test_any_other_feed_makes_the_limits_invalid(bad):
    with pytest.raises(ValueError, match="market_data_feed must be one of sip, iex"):
        limits_with(market_data_feed=bad)


def test_the_feed_is_among_the_last_limits_fields():
    # new fields at the end keep every positional Limits(...) in tests valid; approval_mode
    # (#285) came after the feed
    assert [f.name for f in dataclasses.fields(type(LIMITS))][-2:] == ["market_data_feed",
                                                                       "approval_mode"]


# ======================= #21: the fetchers accept only known feeds =======================

class Reply:
    def __init__(self, body: dict) -> None:
        self._raw = json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n=None):
        return self._raw


class Opener:
    """Records each request URL; answers with `body`, or raises HTTP `status`."""

    def __init__(self, body: dict | None = None, status: int | None = None) -> None:
        self.body = body if body is not None else {}
        self.status = status
        self.urls: list[str] = []

    def __call__(self, req, timeout):
        self.urls.append(req.full_url)
        if self.status is not None:
            raise urllib.error.HTTPError(req.full_url, self.status, "Forbidden", None,
                                         io.BytesIO(b'{"message": "forbidden"}'))
        return Reply(self.body)

    def feeds(self) -> list[str]:
        return [urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)["feed"][0]
                for u in self.urls]


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "dummy-key-id")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "dummy-secret")


START = datetime(2026, 11, 23, 9, 30, tzinfo=NY)
END = datetime(2026, 11, 23, 10, 0, tzinfo=NY)


def test_the_fetchers_default_to_sip(keys):
    op = Opener({"AAPL": None})
    S.fetch_snapshots(["AAPL"], opener=op)
    bop = Opener({"bars": [], "next_page_token": None})
    B.fetch_bars("AAPL", START, END, opener=bop)
    assert op.feeds() == ["sip"] and bop.feeds() == ["sip"]


@pytest.mark.parametrize("feed", REQUEST_FEEDS)
def test_the_fetchers_send_the_feed_they_are_given(keys, feed):
    op = Opener({"AAPL": None})
    S.fetch_snapshots(["AAPL"], feed=feed, opener=op)
    bop = Opener({"bars": [], "next_page_token": None})
    B.fetch_bars("AAPL", START, END, feed=feed, opener=bop)
    assert op.feeds() == [feed] and bop.feeds() == [feed]


@pytest.mark.parametrize("bad", ["SIP", "otc", "", "sip&x=1", None, 1])
def test_an_unknown_feed_is_refused_before_any_request(keys, bad):
    op = Opener({"AAPL": None})
    with pytest.raises(ValueError, match="feed must be one of"):
        S.fetch_snapshots(["AAPL"], feed=bad, opener=op)
    with pytest.raises(ValueError, match="feed must be one of"):
        B.fetch_bars("AAPL", START, END, feed=bad, opener=op)
    assert op.urls == []
    with pytest.raises(ValueError):
        check_request_feed(bad)


def test_a_refused_sip_request_raises_and_is_never_retried_on_iex(keys):
    op = Opener(status=403)
    with pytest.raises(RuntimeError, match="HTTP 403"):
        S.fetch_snapshots(["AAPL"], feed="sip", opener=op)
    bop = Opener(status=403)
    with pytest.raises(RuntimeError, match="HTTP 403"):
        B.fetch_bars("AAPL", START, END, feed="sip", opener=bop)
    assert op.feeds() == ["sip"] and bop.feeds() == ["sip"]  # one request, no IEX retry


# ======================= sip_refusal =======================

@pytest.mark.parametrize("code", [401, 403])
def test_sip_refusal_names_the_lapse_for_401_and_403_on_sip(code):
    msg = sip_refusal(RuntimeError(f"HTTP {code} from /v2/stocks/snapshots"), "sip")
    assert msg is not None and SIP_LAPSE_HINT in msg and f"HTTP {code}" in msg
    assert "no IEX fallback" in msg


@pytest.mark.parametrize("exc,feed", [
    (RuntimeError("HTTP 403 from /v2/stocks/snapshots"), "iex"),
    (RuntimeError("HTTP 403 from /v2/stocks/snapshots"), None),
    (RuntimeError("HTTP 500 from /v2/stocks/snapshots"), "sip"),
    (RuntimeError("HTTP 4030 from /x"), "sip"),
    (RuntimeError("request to /v2/stocks/snapshots timed out"), "sip"),
    (ValueError("bad"), "sip"),
])
def test_sip_refusal_is_none_for_anything_else(exc, feed):
    assert sip_refusal(exc, feed) is None


# ======================= LiveData follows the setting =======================

def _fake_fetchers(monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(pdata, "fetch_snapshots",
                        lambda symbols, *, feed: seen.append(("snapshots", feed)) or {})
    monkeypatch.setattr(pdata, "fetch_bars",
                        lambda symbol, start, end, *, feed: seen.append(("bars", feed)) or {})
    return seen


@pytest.mark.parametrize("feed", MARKET_DATA_FEEDS)
def test_live_data_reads_the_configured_feed_once(monkeypatch, feed):
    reads = []
    monkeypatch.setattr(pdata, "load_limits",
                        lambda: reads.append(1) or limits_with(market_data_feed=feed))
    seen = _fake_fetchers(monkeypatch)
    data = pdata.LiveData()
    data.snapshots(["AAPL"])
    data.bars("AAPL", START, END)
    data.snapshots(["AAPL"])
    assert data.feed == feed and reads == [1]
    assert seen == [("snapshots", feed), ("bars", feed), ("snapshots", feed)]


def test_live_data_with_an_explicit_feed_reads_no_config(monkeypatch):
    monkeypatch.setattr(pdata, "load_limits", lambda: pytest.fail("config read"))
    seen = _fake_fetchers(monkeypatch)
    data = pdata.AlpacaMarketData(feed="iex")
    data.snapshots(["AAPL"])
    assert seen == [("snapshots", "iex")]


@pytest.mark.parametrize("bad", ["delayed_sip", "SIP", ""])
def test_live_data_refuses_a_feed_the_config_may_not_choose(bad):
    with pytest.raises(ValueError, match="feed must be one of sip, iex"):
        pdata.LiveData(feed=bad)


def test_live_data_with_an_invalid_limits_config_raises(monkeypatch):
    def broken():
        raise ValueError("invalid limits: market_data_feed must be one of sip, iex")
    monkeypatch.setattr(pdata, "load_limits", broken)
    with pytest.raises(ValueError):
        pdata.LiveData()


def test_metered_live_data_passes_the_feed(tmp_path):
    from pipeline.budget import Caps, DailyBudget
    from pipeline.metering import metered_live_data
    budget = DailyBudget(Caps(10, 600_000, 3, 5), START.date(), tmp_path)
    assert metered_live_data(budget, tmp_path, feed="iex").feed == "iex"
    assert metered_live_data(budget, tmp_path, feed="sip").feed == "sip"


def test_the_analysts_scan_tool_and_bars_read_the_sessions_data():
    """agents/tool_registry reads bars and snapshots only through the session's data object
    (a LiveData on the configured feed), never through a fetcher of its own."""
    import inspect

    import agents.tool_registry as tr
    src = inspect.getsource(tr)
    assert "s.data.snapshots(" in src and "s.data.bars(" in src
    assert "fetch_snapshots" not in src and "fetch_bars" not in src


# ======================= the order path records the feed =======================

@pytest.fixture
def fixed_limits(monkeypatch):
    monkeypatch.setattr(of, "load_checked_limits", lambda *a, **k: LIMITS)


class SnapData:
    """A data object on `feed` whose snapshots give a fresh synthetic quote at the clock."""

    def __init__(self, feed, now, fail=None):
        self.feed = feed
        self.now = now
        self.fail = fail
        self.calls = 0

    def snapshots(self, symbols):
        self.calls += 1
        if self.fail is not None:
            raise self.fail
        return {s: {"latestQuote": fresh_quote("364.18", self.now)} for s in symbols}


def test_quotes_from_names_the_data_feed():
    q = quotes_from(SnapData("sip", T0))
    assert isinstance(q, FeedQuotes) and quote_feed(q) == "sip"
    assert q("TSLA")["ap"] == 364.18
    assert quote_feed(quotes_from(SimpleNamespace(snapshots=lambda s: {}))) is None
    assert quote_feed(lambda s: None) is None


@pytest.mark.parametrize("feed", MARKET_DATA_FEEDS)
def test_an_approved_order_records_its_quote_feed(tmp_path, fixed_limits, feed):
    from journal.log import Journal
    journal = Journal(tmp_path / "j.jsonl")
    ledger = sealed_ledger()
    data = SnapData(feed, T0)
    quotes = quotes_from(data)
    p = propose(ledger, "plan-1", journal=journal, clock=lambda: T0, quotes=quotes,
                events=events_clear())
    assert p.ok, p.reason
    assert p.feed == feed
    out = approve(p, ledger, journal=journal, ask=lambda _: "yes", clock=lambda: T0,
                  quotes=quotes, events=events_clear())
    assert out.status == "approved_not_sent" and out.recheck.feed == feed
    assert data.calls == 2  # the proposal and the re-check, both on the feed
    (entry,) = journal.entries()
    assert entry["feed"] == feed


def test_a_declined_order_records_the_feed_too(tmp_path, fixed_limits):
    from journal.log import Journal
    journal = Journal(tmp_path / "j.jsonl")
    ledger = sealed_ledger()
    quotes = quotes_from(SnapData("sip", T0))
    p = propose(ledger, "plan-1", journal=journal, clock=lambda: T0, quotes=quotes,
                events=events_clear())
    approve(p, ledger, journal=journal, ask=lambda _: "no", clock=lambda: T0, quotes=quotes,
            events=events_clear())
    assert [e["feed"] for e in journal.entries()] == ["sip"]


def test_a_refused_sip_quote_is_no_order_and_says_the_subscription_may_have_lapsed(
        tmp_path, fixed_limits):
    from journal.log import Journal
    journal = Journal(tmp_path / "j.jsonl")
    p = propose(sealed_ledger(), "plan-1", journal=journal, clock=lambda: T0,
                quotes=quotes_from(SnapData("sip", T0, fail=refused_403())),
                events=events_clear())
    assert p.ok is False and p.stage == "quote" and p.sized is None
    assert SIP_LAPSE_HINT in p.reason and p.feed == "sip"


def test_a_refused_iex_quote_or_another_sip_error_does_not_mention_the_subscription(
        tmp_path, fixed_limits):
    from journal.log import Journal
    journal = Journal(tmp_path / "j.jsonl")
    for feed, exc in (("iex", refused_403()), ("sip", RuntimeError("HTTP 500 from /x"))):
        p = propose(sealed_ledger(), "plan-1", journal=journal, clock=lambda: T0,
                    quotes=quotes_from(SnapData(feed, T0, fail=exc)), events=events_clear())
        assert p.stage == "quote" and SIP_LAPSE_HINT not in p.reason


def test_a_failed_prefetch_keeps_the_feed(tmp_path, monkeypatch):
    """_prefetched_sources: when the clock or the limits fail before the lock, the quote
    source handed to the re-check still names its feed (the refusal records it)."""
    def broken():
        raise ValueError("limits config is invalid")
    monkeypatch.setattr(of, "load_checked_limits", broken)
    p = SimpleNamespace(plan=SimpleNamespace(symbol="TSLA"))
    q, e = of._prefetched_sources(p, lambda: T0, quotes_from(SnapData("sip", T0)),
                                  events_clear())
    assert quote_feed(q) == "sip"
    with pytest.raises(ValueError):
        q("TSLA")


def test_a_sip_refusal_at_the_re_check_is_refused_after_approval(tmp_path, fixed_limits):
    from journal.log import Journal
    journal = Journal(tmp_path / "j.jsonl")
    ledger = sealed_ledger()
    data = SnapData("sip", T0)
    quotes = quotes_from(data)
    p = propose(ledger, "plan-1", journal=journal, clock=lambda: T0, quotes=quotes,
                events=events_clear())
    assert p.ok
    data.fail = refused_403()  # the subscription lapses during the prompt
    out = approve(p, ledger, journal=journal, ask=lambda _: "yes", clock=lambda: T0,
                  quotes=quotes, events=events_clear())
    assert out.status == "refused_after_approval" and SIP_LAPSE_HINT in out.reason
    assert out.recheck.feed == "sip"
    (entry,) = journal.entries()
    assert entry["status"] == "refused_after_approval" and entry["feed"] == "sip"


# ======================= run_day =======================

class SipData(Data):
    """The run_day test data on a named feed; `fail` makes every snapshot request raise."""

    def __init__(self, clock, feed="sip", fail=None):
        super().__init__(clock)
        self.feed = feed
        self.fail = fail

    def snapshots(self, symbols):
        if self.fail is not None:
            self.snapshot_times.append(self.clock())
            raise self.fail
        return super().snapshots(symbols)


def _day(tmp_path, monkeypatch, *, feed="sip", fail=None, universe=None, **kw):
    clock = Clock(datetime(2026, 11, 23, 9, 30, tzinfo=NY))
    data = SipData(clock, feed, fail)
    day, clock2, dec, out = make_day(tmp_path, monkeypatch, universe=universe or SYMS[:2],
                                     data=data, **kw)
    day.clock = data.clock = clock2
    return day, dec, out


def test_run_day_records_the_feed_and_the_counts_on_each_scan(tmp_path, monkeypatch):
    day, dec, out = _day(tmp_path, monkeypatch, feed="sip")
    assert rd.run_day(day, limits=RD_LIMITS) == rd.OK
    assert entries(day, "run_day_start")[0]["feed"] == "sip"
    scans = entries(day, "run_day_scan")
    assert scans and all(e["ok"] is True and e["feed"] == "sip" for e in scans)
    # every symbol passes the first scan; once decided, a symbol is never rejected by the scan
    assert scans[0]["rejected"] == 0
    assert scans[0]["rejected_by_reason"] == {} and scans[0]["only_failure"] == {}
    assert not entries(day, "run_day_alert")


def test_run_day_scan_counts_explain_a_quiet_day(tmp_path, monkeypatch):
    clock = Clock(datetime(2026, 11, 23, 9, 30, tzinfo=NY))

    class Quiet(SipData):
        def snapshots(self, symbols):
            snaps = super().snapshots(symbols)
            snaps[symbols[0]]["dailyBar"]["v"] = 10  # volume only: a near miss
            snaps[symbols[1]]["dailyBar"]["o"] = 23.0  # gap only
            snaps[symbols[1]]["dailyBar"]["v"] = 10  # and volume
            return snaps

    data = Quiet(clock)
    day, clock2, dec, out = make_day(tmp_path, monkeypatch, universe=SYMS[:2], data=data)
    day.clock = data.clock = clock2
    rd.run_day(day, limits=RD_LIMITS)
    first = entries(day, "run_day_scan")[0]
    assert first["candidates"] == [] and first["rejected"] == 2
    assert first["rejected_by_reason"] == {"gap": 1, "volume": 2}
    assert first["only_failure"] == {"volume": 1}
    assert dec.calls == []


@pytest.mark.parametrize("code", [401, 403])
def test_a_refused_sip_scan_is_empty_and_alerts_once(tmp_path, monkeypatch, code):
    day, dec, out = _day(tmp_path, monkeypatch,
                         fail=RuntimeError(f"HTTP {code} from /v2/stocks/snapshots"))
    assert rd.run_day(day, limits=RD_LIMITS) == rd.OK
    assert dec.calls == []  # no candidates, no decision
    scans = entries(day, "run_day_scan")
    assert len(scans) > 2 and all(e["ok"] is False and e["feed"] == "sip" for e in scans)
    assert all(SIP_LAPSE_HINT in e["reason"] for e in scans)
    alerts = entries(day, "run_day_alert")
    assert len(alerts) == 1  # once per run, not every cycle
    assert SIP_LAPSE_HINT in alerts[0]["message"] and alerts[0]["feed"] == "sip"
    assert sum("ALERT" in line and SIP_LAPSE_HINT in line for line in out) == 1
    assert len(day.data.snapshot_times) == len(scans)  # never retried on another feed


@pytest.mark.parametrize("feed,exc", [
    ("iex", refused_403()),
    ("sip", RuntimeError("HTTP 500 from /v2/stocks/snapshots")),
    ("sip", RuntimeError("request to /v2/stocks/snapshots timed out")),
])
def test_other_scan_failures_do_not_blame_the_subscription(tmp_path, monkeypatch, feed, exc):
    day, dec, out = _day(tmp_path, monkeypatch, feed=feed, fail=exc)
    rd.run_day(day, limits=RD_LIMITS)
    scans = entries(day, "run_day_scan")
    assert scans and all(e["ok"] is False and SIP_LAPSE_HINT not in e["reason"] for e in scans)
    assert not entries(day, "run_day_alert")


def test_a_decision_refused_for_a_lapsed_sip_quote_alerts(tmp_path, monkeypatch):
    day, dec, out = _day(tmp_path, monkeypatch, universe=SYMS[:1])
    # the exact reason propose gives a refused SIP quote (checked against propose below)
    reason = f"live quote unavailable (RuntimeError): SIP refused, {SIP_LAPSE_HINT}"

    def decide(symbol, *, before_analysts, **kw):
        before_analysts()
        dec.calls.append((symbol, day.clock()))
        return SimpleNamespace(outcome=SimpleNamespace(status="no_order", reason=reason),
                               record_error=None, ledger_run_id="run-1")

    monkeypatch.setattr(rd, "run_decision", decide)
    rd.run_day(day, limits=RD_LIMITS)
    alerts = entries(day, "run_day_alert")
    assert len(alerts) == 1 and SIP_LAPSE_HINT in alerts[0]["message"]
    assert "no IEX fallback" in alerts[0]["message"] and "check_sip" in alerts[0]["message"]
    assert alerts[0]["symbol"] == SYMS[0]
    monkeypatch.setattr(of, "load_checked_limits", lambda *a, **k: LIMITS)
    from journal.log import Journal
    p = propose(sealed_ledger(), "plan-1", journal=Journal(tmp_path / "p.jsonl"),
                clock=lambda: T0, quotes=quotes_from(SnapData("sip", T0, fail=refused_403())),
                events=events_clear())
    assert p.reason == reason  # the trigger matches what propose really writes


def test_main_refuses_when_the_build_finds_an_invalid_feed(tmp_path, monkeypatch, capsys):
    import pipeline.budget as pbud
    from tests.test_run_day import EXAMPLE
    # a run_day.json of the test's own, never this machine's config (CI has none)
    (tmp_path / "run_day.json").write_text(json.dumps({**EXAMPLE, "universe": ["SA"]}),
                                           encoding="utf-8")
    monkeypatch.setattr(pbud, "CONFIG_PATH", tmp_path / "run_day.json")

    def build(config, *, clock, send):
        raise ValueError("invalid limits: market_data_feed must be one of sip, iex, got 'x'")
    clock = lambda: datetime(2026, 11, 23, 9, 0, tzinfo=NY)  # noqa: E731
    assert rd.main(["--scheduled"], clock=clock, build=build) == rd.REFUSED
    assert "market_data_feed" in capsys.readouterr().err


def test_build_live_gives_the_data_the_checked_limits_feed(tmp_path, monkeypatch):
    import agents.llm as llm
    import pipeline.smoke_common as sc
    from pipeline.budget import config_from_dict
    from tests.test_run_day import EXAMPLE

    class FakeAnthropic:
        beta = SimpleNamespace(messages=SimpleNamespace(create=lambda **k: None))

    monkeypatch.setattr(llm, "make_client", lambda **kw: FakeAnthropic())
    monkeypatch.setattr(sc, "load_dotenv", lambda path: None)  # never the real .env
    monkeypatch.setattr(rd, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(rd, "load_checked_limits",
                        lambda *a: limits_with(market_data_feed="iex"))
    config = config_from_dict({**EXAMPLE, "universe": ["SA"]})
    day = rd._build_live(config, clock=lambda: datetime(2026, 11, 23, 9, 30, tzinfo=NY),
                         send=False)
    assert day.data.feed == "iex" and day.feed == "iex"


# ======================= the probe =======================

def _snap(age_s=1):
    t = (datetime(2026, 11, 23, 15, 0, tzinfo=UTC) - timedelta(seconds=age_s))
    return {"SPY": {"latestQuote": {"ap": 600.01, "bp": 599.99,
                                    "t": t.strftime("%Y-%m-%dT%H:%M:%SZ")}}}


def test_the_probe_quote_reads_the_configured_feed(monkeypatch):
    seen = []
    monkeypatch.setattr(pb, "load_limits", lambda: limits_with(market_data_feed="iex"))
    monkeypatch.setattr(pb, "fetch_snapshots",
                        lambda symbols, *, feed: seen.append(feed) or _snap())
    now = lambda: datetime(2026, 11, 23, 15, 0, tzinfo=UTC)  # noqa: E731
    assert str(pb.live_quote("SPY", now=now)) == "600.01"
    assert str(pb.live_quote("SPY", now=now, feed="sip")) == "600.01"
    assert seen == ["iex", "sip"]


def test_a_refused_sip_probe_quote_names_the_lapse(monkeypatch):
    def refuse(symbols, *, feed):
        raise refused_403()
    monkeypatch.setattr(pb, "fetch_snapshots", refuse)
    with pytest.raises(BrokerError, match=SIP_LAPSE_HINT):
        pb.live_quote("SPY", feed="sip")
    with pytest.raises(BrokerError) as info:
        pb.live_quote("SPY", feed="iex")
    assert SIP_LAPSE_HINT not in str(info.value)


# ======================= #212: rejected_by_reason =======================

def test_rejected_by_reason_counts_symbols_per_criterion():
    rejected = [
        {"symbol": "A", "reasons": ["gap 1.00% below minimum 2.0%",
                                    "volume 10 below minimum 100000"]},
        {"symbol": "B", "reasons": ["volume 10 below minimum 100000"]},
        {"symbol": "C", "reasons": ["stale quote (200s old, max 120s)",
                                    "stale trade (200s old, max 120s)"]},
        {"symbol": "D", "reasons": ["spread 0.80% above maximum 0.50%",
                                    "spread unavailable (quote missing or crossed)"]},
        {"symbol": "E", "reasons": ["something the scan never says"]},
    ]
    out = S.rejected_by_reason(rejected)
    assert out == {
        "rejected_by_reason": {"gap": 1, "volume": 2, "spread": 1, "trade_age": 1,
                               "quote_age": 1, "other": 1},
        "only_failure": {"volume": 1, "spread": 1, "other": 1},
    }
    assert list(out["rejected_by_reason"]) == [k for k in S.REASON_KEYS
                                               if k in out["rejected_by_reason"]]


def test_rejected_by_reason_is_bounded_and_carries_no_text():
    rejected = [{"symbol": f"S{i}", "reasons": [f"volume {i} below minimum 100000 <b>x</b>"]}
                for i in range(200)]
    rejected += ["junk", {"symbol": "X"}, {"symbol": "Y", "reasons": []}]
    out = S.rejected_by_reason(rejected)
    for counts in out.values():
        assert set(counts) <= set(S.REASON_KEYS)
        assert all(isinstance(v, int) and 0 < v <= len(rejected) for v in counts.values())
    assert out["rejected_by_reason"] == {"volume": 200, "other": 3}
    assert out["only_failure"] == {"volume": 200, "other": 3}
    assert "<b>" not in json.dumps(out)
    assert S.rejected_by_reason(None) == {"rejected_by_reason": {}, "only_failure": {}}


def test_reason_key_lives_in_tools_scan_and_the_replay_uses_it():
    import pipeline.scan_replay as sr
    assert sr.reason_key is S.reason_key and sr.CRITERIA == S.REASON_KEYS
