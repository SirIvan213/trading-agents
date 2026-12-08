"""pipeline.check_sip (#271): one feed=sip snapshot, printing only whether SIP was allowed and
how old the quote is. Offline: an injected fetch and SYNTHETIC replies shaped like Alpaca's."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import pipeline.check_sip as cs
from tools.config import CONFIG_DIR, load_limits
from tools.feed import SIP_LAPSE_HINT

NY = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")
IN_SESSION = datetime(2026, 11, 23, 11, 0, tzinfo=NY)  # a Monday
KEY, SECRET = "PKTESTKEYDONOTPRINT", "secret-do-not-print-123"


def stamp(now: datetime, age_s: float) -> str:
    return (now - timedelta(seconds=age_s)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def reply(now, quote_age=0.4, trade_age=0.2, symbol="SPY"):
    snap = {"latestQuote": {"ap": 1.01, "bp": 1.0, "as": 1, "bs": 1, "ax": "V", "bx": "V",
                            "c": ["R"], "z": "B", "t": stamp(now, quote_age)},
            "latestTrade": {"p": 1.0, "s": 100, "x": "V", "c": ["@"], "i": 1, "z": "B",
                            "t": stamp(now, trade_age)}}
    return {symbol: snap}


class Fetch:
    def __init__(self, result=None, exc=None):
        self.result, self.exc = result, exc
        self.calls: list[tuple] = []

    def __call__(self, symbols, *, feed):
        self.calls.append((list(symbols), feed))
        if self.exc is not None:
            raise self.exc
        return self.result


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", KEY)
    monkeypatch.setenv("ALPACA_SECRET_KEY", SECRET)
    # the example limits, whatever config/limits.json holds on this machine
    monkeypatch.setattr(cs, "load_limits",
                        lambda: load_limits(CONFIG_DIR / "limits.example.json"))


def run(capsys, fetch, now=IN_SESSION, argv=("--no-dotenv",)):
    code = cs.main(list(argv), fetch=fetch, clock=lambda: now)
    out = capsys.readouterr()
    text = out.out + out.err
    assert KEY not in text and SECRET not in text  # never the keys
    assert "1.01" not in text and "1.0 " not in text  # never a price
    return code, text


def test_allowed_and_real_time(capsys):
    fetch = Fetch(reply(IN_SESSION))
    code, text = run(capsys, fetch)
    assert code == cs.OK
    assert fetch.calls == [(["SPY"], "sip")]  # ONE request, on SIP
    assert "SIP: allowed" in text and "quote 1 s old" in text and "real time: yes" in text


@pytest.mark.parametrize("status", [401, 403])
def test_refused_says_the_subscription_may_have_lapsed(capsys, status):
    fetch = Fetch(exc=RuntimeError(f"HTTP {status} from /v2/stocks/snapshots"))
    code, text = run(capsys, fetch)
    assert code == cs.REFUSED_SIP and SIP_LAPSE_HINT in text and "REFUSED" in text
    assert len(fetch.calls) == 1  # never retried on IEX


@pytest.mark.parametrize("exc", [RuntimeError("HTTP 500 from /v2/stocks/snapshots"),
                                 RuntimeError("request to /v2/stocks/snapshots timed out")])
def test_another_failure_says_nothing_is_known(capsys, exc):
    code, text = run(capsys, Fetch(exc=exc))
    assert code == cs.FAILED and SIP_LAPSE_HINT not in text and "nothing is known" in text


def test_a_delayed_quote_is_not_real_time(capsys):
    code, text = run(capsys, Fetch(reply(IN_SESSION, quote_age=15 * 60 + 3)))
    assert code == cs.NOT_CONFIRMED and "DELAYED SIP" in text


def test_a_quote_just_over_the_order_limit_is_not_confirmed(capsys):
    code, text = run(capsys, Fetch(reply(IN_SESSION, quote_age=16)))
    assert code == cs.NOT_CONFIRMED and "older than 15 s" in text and "DELAYED" not in text


def test_a_quote_at_the_order_limit_is_real_time(capsys):
    code, _ = run(capsys, Fetch(reply(IN_SESSION, quote_age=15)))
    assert code == cs.OK


@pytest.mark.parametrize("now", [datetime(2026, 11, 23, 9, 29, tzinfo=NY),
                                 datetime(2026, 11, 23, 16, 0, tzinfo=NY),
                                 datetime(2026, 11, 22, 12, 0, tzinfo=NY),  # Sunday
                                 datetime(2026, 11, 26, 12, 0, tzinfo=NY)])  # Thanksgiving
def test_outside_the_session_real_time_is_not_confirmed(capsys, now):
    code, text = run(capsys, Fetch(reply(now)), now=now)
    assert code == cs.NOT_CONFIRMED and "SIP: allowed" in text and "market hours" in text


@pytest.mark.parametrize("result", [{}, {"SPY": None}, {"SPY": {"latestTrade": {}}}, None])
def test_no_quote_is_not_confirmed(capsys, result):
    code, text = run(capsys, Fetch(result))
    assert code == cs.NOT_CONFIRMED and "quote missing" in text


def test_missing_keys_refuse_before_any_request(capsys, monkeypatch):
    monkeypatch.delenv("ALPACA_SECRET_KEY")
    fetch = Fetch(reply(IN_SESSION))
    code, _ = run(capsys, fetch)
    assert code == cs.REFUSED and fetch.calls == []


@pytest.mark.parametrize("exc", [ValueError("invalid limits"), AttributeError("list"),
                                 OSError("unreadable")])
def test_an_unreadable_limits_config_refuses_before_any_request(capsys, monkeypatch, exc):
    def broken():
        raise exc
    monkeypatch.setattr(cs, "load_limits", broken)
    fetch = Fetch(reply(IN_SESSION))
    code, text = run(capsys, fetch)
    assert code == cs.REFUSED and fetch.calls == [] and "limits config" in text


def test_a_sip_refusal_never_exits_1():
    # Python exits 1 on a crash; that must never read as "SIP refused"
    assert 1 not in (cs.OK, cs.REFUSED, cs.FAILED, cs.NOT_CONFIRMED, cs.REFUSED_SIP)


def test_a_bad_symbol_refuses_before_any_request(capsys):
    fetch = Fetch(reply(IN_SESSION))
    code, _ = run(capsys, fetch, argv=("--no-dotenv", "--symbol", "NOT A TICKER"))
    assert code == cs.REFUSED and fetch.calls == []


def test_another_symbol(capsys):
    fetch = Fetch(reply(IN_SESSION, symbol="QQQ"))
    code, text = run(capsys, fetch, argv=("--no-dotenv", "--symbol", "qqq"))
    assert code == cs.OK and fetch.calls == [(["QQQ"], "sip")]


def test_the_default_fetch_is_the_scans_fetcher():
    import inspect

    from tools.scan import fetch_snapshots
    assert inspect.signature(cs.main).parameters["fetch"].default is fetch_snapshots
