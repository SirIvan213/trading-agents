"""Claude API failures in run_day: the 2026-12-14/15 invalid-key days (every decision an
api_error, a forced PASS, 0 tokens, and no alert).

Offline: SDK error objects built locally, fake inner clients behind the real MeteredClient, the
fake clock and stand-in run_decision of tests/test_run_day.py, tmp_path journal and state. No
network, no billed call, no broker.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

import pipeline.check_anthropic as ca
import pipeline.run_day as rd
from journal.log import Journal
from pipeline import api_health as ah
from pipeline.budget import CapReached
from pipeline.metering import MeteredClient
from pipeline.notify import HIGH, URGENT, summary_message
from tests.test_daily_budget import sdk_response
from tests.test_orchestrator import clean_env, loopback_only  # noqa: F401  (autouse fixtures)
from tests.test_run_day import LIMITS, NY, SYMS, Decisions, entries, make_day
from tests.test_run_day_metering import KW, budget

REQ = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
KEY = "sk-ant-test-SENTINEL-never-shown-0123456789"  # a fake key: must never be printed


def err(status: int, etype: str | None = None, code: str | None = None,
        cls: type = anthropic.APIStatusError) -> anthropic.APIStatusError:
    error: dict = {"type": etype or "api_error", "message": f"secret text {KEY}"}
    if code:
        error["details"] = {"error_code": code}
    return cls(f"HTTP {status}", response=httpx2.Response(status, request=REQ),
               body={"type": "error", "error": error})


def auth_error() -> anthropic.AuthenticationError:
    return err(401, "authentication_error", cls=anthropic.AuthenticationError)


def server_error() -> anthropic.APIStatusError:
    return err(503, "api_error")


# ======================= the failure classes =======================

@pytest.mark.parametrize("exc, cls", [
    (auth_error(), ah.AUTH),
    (err(401), ah.AUTH),  # the status alone is enough
    (err(403, "permission_error", cls=anthropic.PermissionDeniedError), ah.PERMISSION),
    (err(402, "billing_error"), ah.BILLING),
    (err(400, "billing_error"), ah.BILLING),  # the type alone is enough
    (err(429, "rate_limit_error", ah.SPEND_LIMIT_CODE, anthropic.RateLimitError), ah.SPEND_LIMIT),
    (err(429, "rate_limit_error", cls=anthropic.RateLimitError), ah.RATE_LIMITED),
    (err(429, "rate_limit_error", "contract_spend_limit_reached"), ah.SPEND_LIMIT),
    (err(429, "rate_limit_error", "linked_organization_spend_limit_reached"), ah.SPEND_LIMIT),
    (err(400, "invalid_request_error", "linked_organization_billing_unavailable"), ah.BILLING),
    (err(403, "permission_error", "user_profile_not_billable"), ah.BILLING),
    (err(403, "permission_error", "organization_on_hold"), ah.ON_HOLD),
    (err(529, "overloaded_error"), ah.OVERLOADED),
    (err(500), ah.SERVER_ERROR),
    (server_error(), ah.SERVER_ERROR),
    (err(504, "timeout_error"), ah.TIMEOUT),
    (anthropic.APITimeoutError(request=REQ), ah.TIMEOUT),
    (anthropic.APIConnectionError(request=REQ), ah.CONNECTION),
    (err(400, "invalid_request_error"), ah.REQUEST_ERROR),
    (err(404, "not_found_error"), ah.REQUEST_ERROR),
])
def test_each_api_error_has_its_class(exc, cls):
    assert ah.failure_class(exc) == cls


@pytest.mark.parametrize("exc", [CapReached("token cap"), RuntimeError("boom"), ValueError()])
def test_anything_else_is_not_an_api_failure(exc):
    assert ah.failure_class(exc) is None


def test_the_class_comes_from_the_body_on_an_sdk_without_type_or_error_code():
    e = err(429, "rate_limit_error", ah.SPEND_LIMIT_CODE)
    for attr in ("type", "error_code"):
        e.__dict__.pop(attr, None)
        setattr(e, attr, None)  # an older SDK: not set
    assert ah.failure_class(e) == ah.SPEND_LIMIT


def test_the_account_alert_names_the_cause_and_is_urgent_never_the_key():
    from pipeline.notify import alert_message
    for cls in ah.ACCOUNT_CLASSES:
        text = ah.account_alert(cls)
        assert ah.MEANINGS[cls] in text and KEY not in text
        assert alert_message(text).priority == URGENT  # MANUAL ACTION NEEDED


# ======================= the streak =======================

T0 = datetime(2026, 11, 23, 10, 0, tzinfo=NY)


def test_two_in_a_row_warn_and_three_stop():
    s = ah.ApiStreak()
    assert s.failed(T0) == (False, False)
    assert s.failed(T0) == (True, False)
    assert s.failed(T0) == (False, True)


def test_one_success_starts_the_count_again():
    s = ah.ApiStreak()
    s.failed(T0)
    s.succeeded()
    assert s.failed(T0) == (False, False) and s.count == 1


def test_the_warning_repeats_at_most_every_15_minutes():
    s = ah.ApiStreak()
    s.failed(T0)
    assert s.failed(T0) == (True, False)
    s.succeeded()
    s.failed(T0 + timedelta(minutes=5))
    assert s.failed(T0 + timedelta(minutes=14)) == (False, False)  # within 15 min: quiet
    s.succeeded()
    s.failed(T0 + timedelta(minutes=15))
    assert s.failed(T0 + timedelta(minutes=15)) == (True, False)


# ======================= the meter reports, and changes nothing else =======================

class Inner:
    """A fake Anthropic client: `outcomes` are returned or raised in order."""

    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls += 1
        out = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(out, BaseException):
            raise out
        return out


def test_a_401_is_reported_not_retried_settled_to_zero_and_raised_unchanged(tmp_path):
    seen = []
    health = ah.ApiHealth(on_account=seen.append)
    b = budget(tmp_path)
    e = auth_error()
    inner = Inner(e)
    with pytest.raises(anthropic.AuthenticationError) as raised:
        MeteredClient(inner, b, sleep=lambda s: None, health=health).beta.messages.create(**KW)
    assert raised.value is e  # the agents see the same exception
    assert inner.calls == 1  # never retried
    assert b.snapshot()["tokens_used"] == 0 and b.snapshot()["reservations"] == {}
    assert health.end().classes == (ah.AUTH,) and health.account_failure == ah.AUTH
    assert seen == [ah.AUTH]  # the urgent alert's hook, at once


def test_the_account_hook_runs_once_a_day(tmp_path):
    seen = []
    health = ah.ApiHealth(on_account=seen.append)
    m = MeteredClient(Inner(auth_error()), budget(tmp_path), sleep=lambda s: None, health=health)
    for _ in range(3):
        with pytest.raises(anthropic.AuthenticationError):
            m.with_options(timeout=5).beta.messages.create(**KW)  # with_options keeps health
    assert seen == [ah.AUTH] and health.end().classes == (ah.AUTH,) * 3


def test_a_failing_hook_never_reaches_the_agents(tmp_path):
    def broken(cls):
        raise RuntimeError("notifier down")
    health = ah.ApiHealth(on_account=broken)
    with pytest.raises(anthropic.AuthenticationError):
        MeteredClient(Inner(auth_error()), budget(tmp_path), sleep=lambda s: None,
                      health=health).beta.messages.create(**KW)
    assert health.account_failure == ah.AUTH


def test_a_5xx_is_retried_once_then_reported_once(tmp_path):
    health = ah.ApiHealth()
    inner = Inner(server_error(), server_error())
    with pytest.raises(anthropic.APIStatusError):
        MeteredClient(inner, budget(tmp_path), sleep=lambda s: None,
                      health=health).beta.messages.create(**KW)
    assert inner.calls == 2 and health.end().classes == (ah.SERVER_ERROR,)
    assert health.account_failure is None


def test_a_5xx_that_the_retry_recovers_reports_nothing(tmp_path):
    health = ah.ApiHealth()
    reply = sdk_response()
    inner = Inner(server_error(), reply)
    out = MeteredClient(inner, budget(tmp_path), sleep=lambda s: None,
                        health=health).beta.messages.create(**KW)
    api = health.end()
    assert out is reply and api.classes == () and api.replies == 1 and api.in_flight == 0


def test_a_cap_reached_is_not_an_api_failure(tmp_path):
    health = ah.ApiHealth()
    inner = Inner(sdk_response())
    with pytest.raises(CapReached):
        MeteredClient(inner, budget(tmp_path, max_tokens=10), sleep=lambda s: None,
                      health=health).beta.messages.create(**KW)
    api = health.end()
    assert inner.calls == 0 and api.classes == () and api.replies == 0
    assert api.in_flight == 0  # the call ended (refused by the cap), as no API failure


def test_with_health_a_reply_and_its_metering_are_unchanged(tmp_path):
    reply = sdk_response()
    b1, b2 = budget(tmp_path / "a"), budget(tmp_path / "b")
    plain = MeteredClient(Inner(reply), b1, sleep=lambda s: None).beta.messages.create(**KW)
    watched = MeteredClient(Inner(reply), b2, sleep=lambda s: None,
                            health=ah.ApiHealth()).beta.messages.create(**KW)
    assert plain is watched is reply
    assert b1.snapshot()["tokens_used"] == b2.snapshot()["tokens_used"] > 0


# ======================= a real decision on an invalid key =======================

def _decision(tmp_path, monkeypatch, inner, health):
    import agents.orchestrator as orch
    import pipeline.order_flow as of
    from pipeline.decide import run_decision
    from tests.fakes import FakeAllData
    from tests.order_helpers import QuotingData, StepClock
    from tests.test_phase4b_proofs import NOON, SYMBOL

    monkeypatch.setattr(orch, "load_limits", lambda *a, **k: LIMITS)
    monkeypatch.setattr(of, "load_checked_limits", lambda *a, **k: LIMITS)
    b = budget(tmp_path / "state")
    metered = MeteredClient(inner, b, sleep=lambda s: None, health=health)
    clock = StepClock(NOON, NOON, NOON + timedelta(seconds=20), NOON + timedelta(seconds=40))
    asked = []
    result = run_decision(SYMBOL, data=QuotingData(FakeAllData(), clock, SYMBOL, "103.10"),
                          clients=metered, journal=Journal(tmp_path / "j.jsonl"), clock=clock,
                          ask=lambda p: asked.append(p) or "no", rounds=1, timeout_s=10)
    return result, b, asked


def test_a_real_decision_on_a_401_is_a_forced_pass_that_names_the_cause(tmp_path, monkeypatch):
    """The Dec 14/15 decision: the real run_decision (three analysts in threads, the debate,
    the Trader) over a key the API refuses. A forced PASS, 0 tokens, no ticket, and the
    day's ApiHealth knows why at once."""
    seen = []
    health = ah.ApiHealth(on_account=seen.append)
    health.begin()
    result, b, asked = _decision(tmp_path, monkeypatch, Inner(auth_error()), health)
    assert result.trader.ok is False and result.trader.decision.action == "PASS"
    assert result.proposal is None and result.outcome is None and asked == []
    assert b.snapshot()["tokens_used"] == 0
    api = health.end()
    assert api.classes and set(api.classes) == {ah.AUTH} and seen == [ah.AUTH]
    assert api.replies == 0 and api.in_flight == 0


def test_nothing_on_the_order_path_changes_for_a_healthy_decision(tmp_path, monkeypatch):
    """With ApiHealth watching, a healthy decision goes through the same ticket, approval and
    journal as before, and nothing is recorded."""
    from tests.test_phase4b_proofs import Router, scripts

    def run(sub, health):
        router = Router(scripts())

        class WithUsage:
            def __init__(self):
                self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

            def create(self, **kw):
                r = router.beta.messages.create(**kw)
                r.usage = SimpleNamespace(input_tokens=100, output_tokens=50,
                                          cache_creation_input_tokens=0,
                                          cache_read_input_tokens=0, iterations=None)
                return r
        result, _b, asked = _decision(tmp_path / sub, monkeypatch, WithUsage(), health)
        statuses = [e["status"] for e in Journal(tmp_path / sub / "j.jsonl").entries()]
        return result, asked, statuses

    health = ah.ApiHealth()
    health.begin()
    plain, plain_asked, plain_journal = run("plain", None)
    watched, watched_asked, watched_journal = run("watched", health)
    assert watched.trader.ok and watched.trader.decision == plain.trader.decision
    assert watched.outcome.status == plain.outcome.status == "declined"
    assert len(watched_asked) == len(plain_asked) == 1
    assert watched_journal == plain_journal
    api = health.end()
    assert api.classes == () and api.replies > 0 and health.account_failure is None


ORDER_PATH = ("tools/risk_check.py", "tools/size.py", "tools/broker.py", "tools/exit_plan.py",
              "pipeline/orders.py", "pipeline/order_flow.py", "pipeline/send.py",
              "pipeline/decide.py", "pipeline/reconcile.py", "pipeline/flatten.py",
              "agents/runner.py", "agents/trader.py")
ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("path", ORDER_PATH)
def test_the_order_path_never_reads_api_health(path):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                 else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
        assert not any("api_health" in n or "run_day" in n for n in names), path


# ======================= run_day =======================

class Posts:
    """A notifier that keeps what it is given."""

    enabled = True

    def __init__(self) -> None:
        self.posted: list = []

    def post(self, message, *, key=None):
        self.posted.append(message)
        return True

    def job(self, name, fn):
        return True

    def close(self, wait_s=None):
        return None


class ApiDecisions(Decisions):
    """Each decision makes one Claude call through the real MeteredClient (with the day's
    ApiHealth, as _build_live wires it), over an inner client that gives that decision's
    outcome on every request (the meter's retry included; the last outcome repeats). A failure
    ends the decision the way the runner does (api_error, a forced PASS); a reply is the
    Trader's model PASS."""

    def __init__(self, clock, outcomes) -> None:
        super().__init__(clock)
        self.outcomes = list(outcomes)
        self.day: rd.Day | None = None

    def __call__(self, symbol, *, before_analysts, ask, broker=None, **kw):
        before_analysts()
        self.calls.append((symbol, self.clock()))
        assert self.day is not None and self.budget is not None
        out = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        metered = MeteredClient(Inner(out), self.budget, sleep=lambda s: None,
                                health=self.day.api_health)
        try:
            metered.beta.messages.create(**KW)
            ok = True
        except Exception:  # noqa: BLE001 - the runner's api_error
            ok = False
        self.clock.advance(self.minutes * 60)
        return SimpleNamespace(outcome=SimpleNamespace(status="pass", reason=None),
                               record_error=None, ledger_run_id=f"run-{symbol}",
                               trader=SimpleNamespace(ok=ok))


def api_day(tmp_path, monkeypatch, *outcomes):
    dec = ApiDecisions(None, outcomes)
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=SYMS, decisions=dec)
    dec.clock = clock  # make_day's clock: its sleep advances it
    dec.day = day
    day.notifier = Posts()
    watched = []
    real_watch = rd.watch_until_flat
    monkeypatch.setattr(rd, "watch_until_flat",
                        lambda d, t: (watched.append(t), real_watch(d, t)))
    return day, dec, out, watched


def test_an_invalid_key_alerts_urgently_once_and_stops_new_decisions(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    day, dec, out, watched = api_day(tmp_path, monkeypatch, auth_error())
    rd.run_day(day, limits=LIMITS)
    assert len(dec.calls) == 1  # one decision, then none: the cap and the candidates are kept
    urgent = [m for m in day.notifier.posted if m.priority == URGENT]
    assert len(urgent) == 1 and ah.MEANINGS[ah.AUTH] in urgent[0].body
    assert "MANUAL ACTION NEEDED" in urgent[0].title
    (fail,) = entries(day, "run_day_api_failure")
    assert fail["failure_class"] == ah.AUTH and fail["symbol"] == SYMS[0]
    alerts = [e["message"] for e in entries(day, "run_day_alert")]
    assert any(ah.MEANINGS[ah.AUTH] in a for a in alerts)
    (end,) = entries(day, "run_day_end")
    assert end["reason"] == "no new decisions: Claude API auth failure"
    assert watched  # the reconciler and the flat-by keep running (watch_until_flat)
    everything = [str(m) for m in day.notifier.posted] + out + [
        str(e) for e in day.journal.entries()]
    assert not any(KEY in t or "secret text" in t for t in everything)


@pytest.mark.parametrize("exc, cls", [
    (err(402, "billing_error"), ah.BILLING),
    (err(403, "permission_error"), ah.PERMISSION),
    (err(429, "rate_limit_error", ah.SPEND_LIMIT_CODE), ah.SPEND_LIMIT),
])
def test_every_account_failure_stops_at_once(tmp_path, monkeypatch, exc, cls):
    day, dec, _out, _w = api_day(tmp_path, monkeypatch, exc)
    rd.run_day(day, limits=LIMITS)
    assert len(dec.calls) == 1
    assert [m.priority for m in day.notifier.posted if ah.MEANINGS[cls] in m.body] == [URGENT]
    assert entries(day, "run_day_end")[0]["reason"] == f"no new decisions: Claude API {cls} failure"


def test_consecutive_5xx_alert_at_two_and_stop_at_three(tmp_path, monkeypatch):
    day, dec, _out, watched = api_day(tmp_path, monkeypatch, server_error())
    rd.run_day(day, limits=LIMITS)
    assert len(dec.calls) == 3
    fails = entries(day, "run_day_api_failure")
    assert [f["failure_class"] for f in fails] == [ah.SERVER_ERROR] * 3
    assert [f["in_a_row"] for f in fails] == [1, 2, 3]
    api_alerts = [m for m in day.notifier.posted if "Claude API" in m.body]
    assert [m.priority for m in api_alerts] == [HIGH, HIGH]  # the warning, then the stop
    assert "2 decisions in a row" in api_alerts[0].body
    assert "No new decisions today" in api_alerts[1].body
    assert not any(m.priority == URGENT for m in day.notifier.posted)
    assert entries(day, "run_day_end")[0]["reason"] == (
        "no new decisions: 3 decisions in a row failed on the Claude API")
    assert watched


def test_one_success_resets_the_count(tmp_path, monkeypatch):
    """fail, fail, ok, fail, fail, ok, ...: never 3 in a row, so the day runs to its decision
    cap; the count starts again after each success."""
    f, ok = server_error, sdk_response()
    day, dec, _out, _w = api_day(tmp_path, monkeypatch, f(), f(), ok, f(), f(), ok, f(), f(),
                                 ok, f(), ok)
    rd.run_day(day, limits=LIMITS)
    assert len(dec.calls) == day.config.caps.max_decisions  # 10: the cap, not an API stop
    assert [x["in_a_row"] for x in entries(day, "run_day_api_failure")] == [1, 2] * 3 + [1]
    assert entries(day, "run_day_end")[0]["reason"].startswith("decision cap")


def test_the_warning_repeats_at_most_every_15_minutes_in_a_day(tmp_path, monkeypatch):
    """Two decisions per 5-minute cycle from 09:45, one minute each: fail 09:45, fail 09:46
    (warn), ok, fail 09:51, fail 09:55 (9 min later: quiet), ok, fail 10:00, fail 10:01
    (15 min later: warn again)."""
    f, ok = server_error, sdk_response()
    day, dec, _out, _w = api_day(tmp_path, monkeypatch, f(), f(), ok, f(), f(), ok, f(), f(),
                                 ok)
    rd.run_day(day, limits=LIMITS)
    at = [t.astimezone(NY).strftime("%H:%M") for _s, t in dec.calls[:8]]
    assert at == ["09:45", "09:46", "09:50", "09:51", "09:55", "09:56", "10:00", "10:01"]
    warns = [m for m in day.notifier.posted if "decisions in a row" in m.body]
    assert len(warns) == 2
    warned = [e for e in entries(day, "run_day_alert") if "decisions in a row" in e["message"]]
    assert [e["last_symbol"] for e in warned] == [dec.calls[1][0], dec.calls[7][0]]


def test_a_model_decision_despite_a_failed_call_is_not_a_failed_decision(tmp_path, monkeypatch):
    day, dec, _out, _w = api_day(tmp_path, monkeypatch, sdk_response())
    day.api_health.record(server_error())  # e.g. an abandoned analyst's late failure
    day.api_health.begin()
    rd.run_day(day, limits=LIMITS)
    assert entries(day, "run_day_api_failure") == []


def test_an_account_failure_seen_between_decisions_stops_the_next_one(tmp_path, monkeypatch):
    day, dec, _out, _w = api_day(tmp_path, monkeypatch, sdk_response())
    day.api_health.record(auth_error())  # a late call of an abandoned thread, before the day
    rd.run_day(day, limits=LIMITS)
    assert dec.calls == []
    assert entries(day, "run_day_end")[0]["reason"] == "no new decisions: Claude API auth failure"


def test_build_live_gives_the_metered_client_the_days_api_health(tmp_path, monkeypatch):
    import agents.llm as llm
    import pipeline.smoke_common as sc
    from pipeline.budget import config_from_dict
    from tests.test_run_day import EXAMPLE

    class FakeAnthropic:
        beta = SimpleNamespace(messages=SimpleNamespace(create=lambda **k: None))

    monkeypatch.setattr(llm, "make_client", lambda **kw: FakeAnthropic())
    monkeypatch.setattr(sc, "load_dotenv", lambda path: None)
    monkeypatch.setattr(rd, "STATE_DIR", tmp_path / "state")
    now = datetime(2026, 11, 23, 9, 30, tzinfo=NY)
    day = rd._build_live(config_from_dict({**EXAMPLE, "universe": ["SA"]}), clock=lambda: now,
                         send=False)
    assert day.clients._health is day.api_health
    assert day.api_health.on_account == day.api_account_now


# ======================= the daily summary =======================

def test_the_summary_lists_failed_decisions_apart_from_real_passes():
    at = datetime(2026, 12, 15, 9, 50, tzinfo=NY).isoformat()
    es = [{"status": "pass", "run_id": "r1", "symbol": "AA", "checked_at": at},
          {"status": "run_day_api_failure", "run_id": "r1", "symbol": "AA",
           "failure_class": "auth", "at": at},
          {"status": "pass", "run_id": "r2", "symbol": "BB", "checked_at": at},
          {"status": "run_day_api_failure", "run_id": "r2", "symbol": "BB",
           "failure_class": "server", "at": at},
          {"status": "pass", "run_id": "r3", "symbol": "CC", "checked_at": at}]
    m = summary_message(es, {}, datetime(2026, 12, 15).date(), {"decisions": 3}, "x")
    lines = m.body.splitlines()
    assert lines[1] == "Decisions 3: BUY 0, PASS 1, failed 2, skipped 0."
    assert lines[2] == "Failed on the Claude API (not a PASS) 2: AA auth; BB server."
    assert m.priority == HIGH


# ======================= python -m pipeline.check_anthropic =======================

class Models:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    def list(self, **kw):
        self.calls.append(kw)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return SimpleNamespace(data=[])


def run_check(outcome):
    models = Models(outcome)
    lines: list[str] = []
    code = ca.check(lambda: SimpleNamespace(models=models), write=lines.append)
    return code, "\n".join(lines), models


@pytest.mark.parametrize("outcome, code, says", [
    (None, ca.OK, "accepted"),
    (auth_error(), ca.KEY_REFUSED, "REFUSED (HTTP 401)"),
    (err(403, "permission_error"), ca.KEY_REFUSED, "REFUSED (HTTP 403)"),
    (err(402, "billing_error"), ca.KEY_REFUSED, "REFUSED (HTTP 402)"),
    (err(429, "rate_limit_error", ah.SPEND_LIMIT_CODE), ca.KEY_REFUSED, "spend limit"),
    (err(429, "rate_limit_error"), ca.FAILED, "NOT CONFIRMED (HTTP 429)"),
    (server_error(), ca.FAILED, "NOT CONFIRMED (HTTP 503)"),
    (anthropic.APIConnectionError(request=REQ), ca.FAILED, "no HTTP answer"),
    (RuntimeError("boom"), ca.FAILED, "NOT CHECKED"),
])
def test_check_anthropic_prints_only_the_status_meaning(outcome, code, says):
    got, text, models = run_check(outcome)
    assert got == code and says in text
    assert KEY not in text and "secret text" not in text
    assert models.calls == [{"limit": 1}]  # one free model-list request


def test_check_anthropic_refuses_without_a_key(monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    made = []
    assert ca.main(["--no-dotenv"], make=lambda: made.append(1)) == ca.REFUSED
    assert made == [] and "ANTHROPIC_API_KEY is not set" in capsys.readouterr().err


def test_check_anthropic_main_never_prints_the_key(monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    models = Models(auth_error())
    assert ca.main(["--no-dotenv"], make=lambda: SimpleNamespace(models=models)) == \
        ca.KEY_REFUSED
    out = capsys.readouterr()
    assert KEY not in out.out + out.err and "REFUSED" in out.out


def test_check_anthropics_real_client_has_no_retries_and_a_timeout(monkeypatch):
    import agents.llm as llm
    seen = {}

    class Client:
        def with_options(self, **kw):
            seen["options"] = kw
            return self

    def make_client(**kw):
        seen["make"] = kw
        return Client()

    monkeypatch.setattr(llm, "make_client", make_client)
    ca._client()
    assert seen["make"] == {"max_retries": 0} and seen["options"] == {"timeout": ca.TIMEOUT_S}


# ======================= review fixes: hanging calls, late calls, crashes =======================

def test_a_call_ending_between_decisions_counts_toward_none():
    h = ah.ApiHealth()
    h.begin()
    gen = h.call_started()
    h.end()
    h.call_ended(gen, server_error())  # after end(), before the next begin()
    h.record(server_error())  # a call made between decisions
    h.begin()
    assert h.end() == ah.DecisionApi()


def test_a_call_still_waiting_when_the_decision_ends_is_in_flight_then_ignored():
    h = ah.ApiHealth()
    h.begin()
    gen = h.call_started()
    assert h.end().in_flight == 1  # the decision ended while its call still waited
    h.begin()  # the next decision
    h.call_ended(gen, anthropic.APITimeoutError(request=REQ))  # the late answer
    api = h.end()
    assert api == ah.DecisionApi() and h.account_failure is None  # never counted twice


def test_a_late_account_failure_still_counts_for_the_day():
    seen = []
    h = ah.ApiHealth(on_account=seen.append)
    h.begin()
    gen = h.call_started()
    h.end()
    h.begin()
    h.call_ended(gen, auth_error())
    assert h.end().classes == () and h.account_failure == ah.AUTH and seen == [ah.AUTH]


def test_a_real_decision_whose_api_hangs_is_caught_as_a_timeout(tmp_path, monkeypatch):
    """The analysts are given up at their timeout while their metered calls still wait (the
    call's own 120 s timeout and retry are longer): the decision is a forced PASS with nothing
    failed yet, and ApiHealth says its calls were still in flight."""
    import threading
    release = threading.Event()

    class Hanging:
        def __init__(self):
            self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

        def create(self, **kw):
            release.wait(10)
            raise anthropic.APITimeoutError(request=REQ)

    health = ah.ApiHealth()
    health.begin()
    try:
        import agents.orchestrator as orch
        import pipeline.order_flow as of
        from pipeline.decide import run_decision
        from tests.fakes import FakeAllData
        from tests.order_helpers import QuotingData, StepClock
        from tests.test_phase4b_proofs import NOON, SYMBOL
        monkeypatch.setattr(orch, "load_limits", lambda *a, **k: LIMITS)
        monkeypatch.setattr(of, "load_checked_limits", lambda *a, **k: LIMITS)
        metered = MeteredClient(Hanging(), budget(tmp_path / "state"), sleep=lambda s: None,
                                health=health)
        clock = StepClock(NOON, NOON, NOON + timedelta(seconds=20),
                          NOON + timedelta(seconds=40))
        result = run_decision(SYMBOL, data=QuotingData(FakeAllData(), clock, SYMBOL, "103.10"),
                              clients=metered, journal=Journal(tmp_path / "j.jsonl"),
                              clock=clock, ask=lambda p: "no", rounds=1, timeout_s=0.5)
        api = health.end()
        assert result.trader.ok is False and api.classes == () and api.in_flight >= 1
    finally:
        release.set()


class HangDecisions(ApiDecisions):
    """A HANG outcome: the decision's call is left waiting in a thread (an analyst given up at
    its timeout) and the decision ends as a forced PASS before the call does."""

    HANG = object()

    def __init__(self, clock, outcomes) -> None:
        super().__init__(clock, outcomes)
        import threading
        self.release = threading.Event()
        self.threads: list = []

    def __call__(self, symbol, *, before_analysts, ask, broker=None, **kw):
        if self.outcomes[0] is not self.HANG:
            return super().__call__(symbol, before_analysts=before_analysts, ask=ask,
                                    broker=broker, **kw)
        import threading
        before_analysts()
        self.calls.append((symbol, self.clock()))
        self.outcomes.pop(0) if len(self.outcomes) > 1 else None
        release = self.release

        class Hanging:
            beta = SimpleNamespace(messages=SimpleNamespace(
                create=lambda **k: (release.wait(10), sdk_response())[1]))

        metered = MeteredClient(Hanging(), self.budget, sleep=lambda s: None,
                                health=self.day.api_health)
        t = threading.Thread(target=lambda: metered.beta.messages.create(**KW), daemon=True)
        t.start()
        self.threads.append(t)
        self.clock.advance(self.minutes * 60)
        return SimpleNamespace(outcome=SimpleNamespace(status="pass", reason=None),
                               record_error=None, ledger_run_id=f"run-{symbol}",
                               trader=SimpleNamespace(ok=False))


def test_a_hanging_api_three_decisions_in_a_row_stops_the_day(tmp_path, monkeypatch):
    H = HangDecisions.HANG
    dec = HangDecisions(None, [H, H, H, sdk_response()])
    day, clock, dec, _out = make_day(tmp_path, monkeypatch, universe=SYMS, decisions=dec)
    dec.clock, dec.day = clock, day
    day.notifier = Posts()
    try:
        rd.run_day(day, limits=LIMITS)
    finally:
        dec.release.set()
        for t in dec.threads:
            t.join(5)
    assert len(dec.calls) == 3
    fails = entries(day, "run_day_api_failure")
    assert [f["failure_class"] for f in fails] == [ah.HANGING] * 3
    stop = [m for m in day.notifier.posted if "No new decisions today" in m.body]
    assert len(stop) == 1 and "analysts' time ran out" in stop[0].body
    assert entries(day, "run_day_end")[0]["reason"] == (
        "no new decisions: 3 decisions in a row failed on the Claude API")


def test_a_decision_with_no_api_reply_does_not_reset_the_count(tmp_path, monkeypatch):
    """fail, fail, then a decision that crashed before any call (no reply: unknown), then a
    fail: three failed decisions in a row once the unknown one is set aside."""
    f = server_error

    class Crashy(ApiDecisions):
        def __call__(self, symbol, **kw):
            if len(self.calls) == 2:
                kw["before_analysts"]()
                self.calls.append((symbol, self.clock()))
                raise RuntimeError("boom")  # decide_one's generic except path
            return super().__call__(symbol, **kw)

    dec = Crashy(None, [f(), f(), f()])
    day, clock, dec, _out = make_day(tmp_path, monkeypatch, universe=SYMS, decisions=dec)
    dec.clock, dec.day = clock, day
    day.notifier = Posts()
    rd.run_day(day, limits=LIMITS)
    assert len(dec.calls) == 4
    assert [x["in_a_row"] for x in entries(day, "run_day_api_failure")] == [1, 2, 3]
    assert any("failed (RuntimeError)" in e["message"] for e in entries(day, "run_day_alert"))


def test_a_crashed_decision_after_a_failed_call_is_a_failed_decision(tmp_path, monkeypatch):
    class CrashAfterCall(ApiDecisions):
        def __call__(self, symbol, **kw):
            super().__call__(symbol, **kw)
            raise RuntimeError("boom")

    dec = CrashAfterCall(None, [server_error()])
    day, clock, dec, _out = make_day(tmp_path, monkeypatch, universe=SYMS, decisions=dec)
    dec.clock, dec.day = clock, day
    day.notifier = Posts()
    rd.run_day(day, limits=LIMITS)
    fails = entries(day, "run_day_api_failure")
    assert len(dec.calls) == 3 and [x["run_id"] for x in fails] == [None] * 3


def test_api_alerts_name_the_symbol_as_last_symbol_not_as_a_decision(tmp_path, monkeypatch):
    """The UI's History turns a run_day_alert carrying `symbol` into a FAILED row: the API
    alerts carry last_symbol, so the decision is not counted twice."""
    day, dec, _out, _w = api_day(tmp_path, monkeypatch, server_error())
    rd.run_day(day, limits=LIMITS)
    api_alerts = [e for e in entries(day, "run_day_alert") if "Claude API" in e["message"]]
    assert api_alerts and all("symbol" not in e and e["last_symbol"] for e in api_alerts)


def test_check_anthropic_with_the_real_sdk_makes_one_get_of_the_model_list(monkeypatch):
    """The real anthropic client over a mock transport (no socket): exactly one GET
    /v1/models, no retry, and a 401 body is a refusal that never prints the key."""
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        return httpx2.Response(401, json={"type": "error", "error": {
            "type": "authentication_error", "message": f"invalid x-api-key {KEY}"}})

    def make():
        return anthropic.Anthropic(api_key=KEY, max_retries=0, http_client=httpx2.Client(
            transport=httpx2.MockTransport(handler)))

    lines: list[str] = []
    assert ca.check(make, write=lines.append) == ca.KEY_REFUSED
    assert seen == [("GET", "/v1/models")]
    assert KEY not in "\n".join(lines) and "invalid x-api-key" not in "\n".join(lines)
