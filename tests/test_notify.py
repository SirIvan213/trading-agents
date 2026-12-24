"""Phone notifications (#207): pipeline/notify.py and run_day's use of it.

Offline: fake senders only (the network is blocked by tests/conftest.py). The point of most
of these tests is that a hanging or failing notifier never delays a decision, an approval, the
reconciler or the flat-by, and that no key, account number or file path reaches a message.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import pipeline.notify as nt
import pipeline.order_flow as of
import pipeline.run_day as rd
from journal.log import Journal, JournalError
from pipeline.notify import (
    DEFAULT,
    HIGH,
    URGENT,
    Message,
    Notifier,
    NotifyConfigError,
    NotifySendError,
    NtfySender,
    NullNotifier,
    TradeWatch,
    alert_key,
    alert_message,
    answer_message,
    check_topic,
    notifier_from_env,
    scrub,
    summary_message,
)
from tests.order_helpers import (
    T0,
    approved_entry,
    closed_trade,
    events_clear,
    quotes_at,
    sealed_ledger,
)
from tests.test_auto_approve import AUTO, MANUAL, Limits
from tests.test_flatten_job import CLOSE
from tests.test_orchestrator import clean_env, loopback_only  # noqa: F401  (autouse fixtures)
from tests.test_reconcile import events, keys, sent  # noqa: F401  (keys: autouse)
from tests.test_run_day import LIMITS, NY, entries, make_day
from tests.test_run_day_flatten import TUESDAY, holding, paper_day

TOPIC = "tA9_kq2-Zx81mW0pLr5s"  # 20 characters
assert len(TOPIC) == 20


# ======================= fake senders =======================

class Recording:
    def __init__(self) -> None:
        self.got: list[Message] = []

    def send(self, message: Message) -> None:
        self.got.append(message)


class Hanging:
    """A send that never returns (until the test ends)."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.started = threading.Event()
        self.got: list[Message] = []

    def send(self, message: Message) -> None:
        self.got.append(message)
        self.started.set()
        self.release.wait()


class Failing:
    def __init__(self) -> None:
        self.calls = 0

    def send(self, message: Message) -> None:
        self.calls += 1
        raise OSError(f"boom at C:\\Users\\someone\\secret.txt for {TOPIC}")


@pytest.fixture
def hanging():
    sender = Hanging()
    yield sender
    sender.release.set()  # let the worker thread go


def sender_of(kind: str, request) -> object:
    if kind == "hanging":
        sender = Hanging()
        request.addfinalizer(sender.release.set)
        return sender
    return Failing() if kind == "failing" else Recording()


def notifier(sender, logs=None, **kw) -> Notifier:
    kw.setdefault("close_wait_s", 0.2)
    kw.setdefault("env", {})
    return Notifier(sender, log=(logs if logs is not None else []).append, **kw)


def finishes(fn, timeout_s: float = 60.0):
    """Run fn in a thread; fail if it is still running after timeout_s (it was blocked)."""
    box: dict[str, object] = {}

    def run():
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            box["error"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout_s)
    assert not t.is_alive(), "blocked: a notification held up the trading path"
    if "error" in box:
        raise box["error"]  # type: ignore[misc]
    return box.get("result")


# ======================= the topic =======================

@pytest.mark.parametrize("bad", ["", "   ", "short-topic", "x" * 19, "x" * 65,
                                 "has space in it 123456", "slash/in/topic/12345678",
                                 "ünïcode-topic-12345678"])
def test_a_bad_topic_is_refused_without_showing_it(bad):
    with pytest.raises(NotifyConfigError) as exc:
        check_topic(bad)
    if bad.strip():
        assert bad.strip() not in str(exc.value)


def test_a_long_random_topic_is_accepted():
    assert check_topic(f"  {TOPIC}  ") == TOPIC
    assert check_topic("a" * 64) == "a" * 64


def test_notifications_are_off_without_a_topic_and_never_stop_the_day():
    n, line = notifier_from_env({})
    assert isinstance(n, NullNotifier) and "off" in line
    n, line = notifier_from_env({"NTFY_TOPIC": "too-short"})
    assert isinstance(n, NullNotifier) and "OFF" in line and "too-short" not in line
    n, line = notifier_from_env({"NTFY_TOPIC": TOPIC}, log=lambda _: None)
    try:
        assert isinstance(n, Notifier) and line == "phone notifications on (ntfy)"
        assert TOPIC not in line and TOPIC not in repr(n._sender)  # noqa: SLF001
    finally:
        n.close(0)


def test_the_null_notifier_does_nothing():
    n = NullNotifier()
    assert n.post(Message("t", "b")) is False and n.job("x", lambda: []) is False
    assert n.close() is None and n.enabled is False


# ======================= ntfy =======================

class Reply:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_ntfy_posts_one_request_with_a_short_timeout():
    seen = []
    s = NtfySender(TOPIC, opener=lambda req, timeout: seen.append((req, timeout)) or Reply())
    s.send(Message("run_day ALERT — café", "body ünïcode", HIGH, ("warning", "x")))
    (req, timeout), = seen
    assert req.full_url == f"https://ntfy.sh/{TOPIC}" and req.get_method() == "POST"
    assert timeout == nt.SEND_TIMEOUT_S <= 5
    assert req.get_header("Title") == "run_day ALERT ? caf?"  # ASCII header
    assert req.get_header("Priority") == "high" and req.get_header("Tags") == "warning,x"
    assert req.data == "body ünïcode".encode()
    assert TOPIC not in repr(s)


@pytest.mark.parametrize("fail, why", [
    (lambda: (_ for _ in ()).throw(
        __import__("urllib.error").error.HTTPError(f"https://ntfy.sh/{TOPIC}", 429, "x", {},
                                                   None)), "HTTP 429"),
    (lambda: (_ for _ in ()).throw(OSError(f"cannot reach https://ntfy.sh/{TOPIC}")),
     "OSError"),
    (lambda: (_ for _ in ()).throw(TimeoutError()), "TimeoutError"),
    (lambda: Reply(500), "HTTP 500"),
])
def test_a_failed_send_never_shows_the_topic(fail, why):
    s = NtfySender(TOPIC, opener=lambda req, timeout: fail())
    with pytest.raises(NotifySendError) as exc:
        s.send(Message("t", "b"))
    assert str(exc.value) == why and TOPIC not in str(exc.value)
    assert exc.value.__cause__ is None  # the original error (and its URL) is not chained
    assert exc.value.__context__ is None or exc.value.__suppress_context__


def test_the_real_opener_reaches_no_network_in_tests():
    with pytest.raises(NotifySendError) as exc:
        NtfySender(TOPIC).send(Message("t", "b"))
    assert TOPIC not in str(exc.value)


def test_a_redirect_is_refused():
    handler = nt._NoRedirect()  # noqa: SLF001
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://elsewhere") is None


# ======================= scrubbing =======================

def test_scrub_removes_keys_urls_paths_and_ids_but_keeps_prices_and_times():
    env = {"ALPACA_API_KEY": "PKSECRET12345", "ALPACA_SECRET_KEY": "verysecretvalue99",
           "NTFY_TOPIC": TOPIC, "HOME": "/home/x", "ALPHA_VANTAGE_API_KEY": "short"}
    text = ("AAPL 40 shares limit 25.03 at 09:40:00 ET (B12): PKSECRET12345 verysecretvalue99 "
            f"{TOPIC} https://data.alpaca.markets/v2/x?apikey=abc C:\\Users\\ivan\\j.jsonl "
            "\\\\server\\share\\f /home/ivan/trading/journal journal/state/run_day.heartbeat.json "
            "order 1b2c3d4e-0000-4a4a-8b8b-0123456789ab ta-0123456789abcdef0123456789abcdef "
            "account PA3K7ZQ9X2B1 number 123456789012")
    out = scrub(text, env)
    for gone in ("PKSECRET12345", "verysecretvalue99", TOPIC, "alpaca.markets", "apikey",
                 "Users", "server", "/home/ivan", "heartbeat.json", "1b2c3d4e", "ta-0123",
                 "PA3K7ZQ9X2B1", "123456789012"):
        assert gone not in out, gone
    for kept in ("AAPL 40 shares limit 25.03 at 09:40:00 ET (B12)", "[redacted]", "[url]",
                 "[path]", "[id]", "[order]", "[account]", "[number]"):
        assert kept in out, kept


def test_scrub_keeps_ordinary_words():
    msg = ("PARTIALLY filled; PASS; not flat 3 minutes before the close: SPY position "
           "(1 shares); realized P&L -3.80; 15:55 ET/12:55 ET")
    assert scrub(msg, {}) == msg


def test_scrub_keeps_recorded_money_whole():
    msg = ("avg price 187.123456789; realized P&L -12345678.00; total +123456789.5; "
           "tokens 600000")
    assert scrub(msg, {}) == msg


def test_scrub_removes_ids_emails_and_whole_local_paths():
    home = "C:\\Users\\jane doe"  # a home folder with a space in its name
    env = {"SEC_USER_AGENT": "Jane Doe jane@example.com", "USERPROFILE": home}
    text = (f"cannot write '{home}\\trading-agents-dev\\journal\\cache' "
            f"id 0123456789abcdef0123456789abcdef by someone@example.org; "
            f"agent Jane Doe jane@example.com; 'C:\\x\\j.jsonl' end")
    out = scrub(text, env)
    for gone in (home, "doe", "journal\\cache", "0123456789abcdef", "someone@",
                 "jane@", "Jane Doe", "j.jsonl"):
        assert gone not in out, gone
    assert "'[path]'" in out and out.endswith("end") and "[id]" in out and "[email]" in out


def test_a_short_local_folder_is_matched_only_as_a_whole_name(monkeypatch):
    env = {"HOME": "/app"}
    out = scrub("buy/apple at /app/x/j and s/approved; AAPL@187.50", env)
    assert out == "buy/apple at [path] and s/approved; AAPL@187.50"


def test_scrub_works_without_a_home_folder(monkeypatch):
    from pathlib import Path

    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", no_home)
    assert scrub("ok 25.03", {}) == "ok 25.03"


@pytest.mark.parametrize("bad", ["a-" * 20000 + "/b", "1." * 20000, "a." * 20000 + "@",
                                 "1" * 20000 + ".5"])
def test_a_huge_text_is_cut_before_the_patterns(bad):
    t0 = time.perf_counter()
    out = scrub(bad + " PKSECRET12345", {"X_KEY": "PKSECRET12345"},
                limit=2 * nt.MAX_BODY)
    assert time.perf_counter() - t0 < 5.0
    assert len(out) <= 2 * nt.MAX_BODY + 10 and "PKSECRET12345" not in out


def test_a_long_body_fits_ntfys_byte_limit():
    rec = Recording()
    n = notifier(rec)
    n.post(Message("t", "€" * 5000))
    n.close(5)
    (m,) = rec.got
    assert len(m.body.encode("utf-8")) <= nt.MAX_BODY_BYTES and len(m.body) <= nt.MAX_BODY


def test_the_worker_scrubs_every_message():
    rec = Recording()
    n = notifier(rec, env={"FMP_API_KEY": "fmpkey123456"})
    n.post(Message("C:\\x\\y.txt fmpkey123456", "fmpkey123456 at /home/a/b/c"))
    n.close(5)
    (m,) = rec.got
    assert "fmpkey123456" not in m.title + m.body and "/home/a" not in m.body


# ======================= the queue: never blocks, never raises =======================

def test_post_never_blocks_on_a_hanging_sender(hanging):
    logs: list[str] = []
    n = notifier(hanging, logs, queue_max=5)
    assert n.post(Message("t", "the worker takes this one and hangs"))
    assert hanging.started.wait(5)
    t0 = time.perf_counter()
    results = [n.post(Message("t", f"m{i}")) for i in range(1000)]
    assert time.perf_counter() - t0 < 1.0
    assert results.count(True) == 5 and results[:5] == [True] * 5  # the queue's size
    assert sum("dropped" in line for line in logs) == 1  # one line, not 995
    t0 = time.perf_counter()
    n.close()
    assert time.perf_counter() - t0 < 2.0  # waits close_wait_s, never the sender
    assert n.post(Message("t", "after close")) is False


def test_a_failing_sender_is_logged_by_type_and_dropped():
    logs: list[str] = []
    f = Failing()
    n = notifier(f, logs)
    assert n.post(Message("a", "1")) and n.post(Message("b", "2"))
    n.close(5)
    assert f.calls == 2 and logs == ["notification not sent (OSError); dropped"] * 2


def test_a_send_error_is_logged_with_its_safe_text():
    class Http:
        def send(self, m):
            raise NotifySendError("HTTP 429")
    logs: list[str] = []
    n = notifier(Http(), logs)
    n.post(Message("a", "1"))
    n.close(5)
    assert logs == ["notification not sent (HTTP 429); dropped"]


def test_post_never_raises_even_when_the_queue_is_broken():
    n = notifier(Recording())
    n._queue = None  # noqa: SLF001 - anything at all going wrong inside post
    assert n.post(Message("t", "b")) is False and n.job("x", lambda: []) is False
    n.close(0)


def test_a_repeated_alert_is_sent_once_per_window():
    clock = [0.0]
    rec = Recording()
    n = notifier(rec, monotonic=lambda: clock[0])
    first = "the reconciler's last pass was 61 s ago"
    assert n.post(alert_message(first), key=alert_key(first))
    again = "the reconciler's last pass was 75 s ago"  # only digits differ: a repeat
    assert not n.post(alert_message(again), key=alert_key(again))
    clock[0] = nt.DEDUPE_S - 1
    assert not n.post(alert_message(again), key=alert_key(again))
    other = "SPY: something else"
    assert n.post(alert_message(other), key=alert_key(other))
    clock[0] = nt.DEDUPE_S + 1
    assert n.post(alert_message(again), key=alert_key(again))
    n.close(5)
    assert [m.body for m in rec.got] == [first, other, again]


def test_two_different_blocks_are_two_alerts_and_times_and_ages_fold():
    a = "new entries blocked (rb-3 orphan): SPY position (2 shares) at 10:01:02"
    b = "new entries blocked (rb-4 orphan): SPY position (2 shares) at 10:01:02"
    assert alert_key(a) != alert_key(b)
    assert alert_key("SPY: not flat (since 10:01:02), 15 s") == alert_key(
        "SPY: not flat (since 10:07:40), 415 s")
    assert alert_key("SPY position (2 shares)") != alert_key("SPY position (3 shares)")


def test_an_alert_the_full_queue_dropped_is_not_counted_as_sent(hanging):
    n = notifier(hanging, queue_max=1)
    assert n.post(Message("t", "the worker hangs on this"))
    assert hanging.started.wait(5)
    assert n.post(Message("t", "fills the queue"))
    text = "MANUAL ACTION NEEDED: SPY"
    assert not n.post(alert_message(text), key=alert_key(text))  # dropped: queue full
    hanging.release.set()
    deadline = time.perf_counter() + 5
    while not n.post(alert_message(text), key=alert_key(text)):  # the queue drains
        assert time.perf_counter() < deadline, "a dropped alert blocked its repeat"
        time.sleep(0.01)


def test_jobs_run_in_the_worker_and_coalesce(hanging):
    n = notifier(hanging)
    n.post(Message("t", "holds the worker"))
    assert hanging.started.wait(5)
    ran: list[str] = []
    assert n.job("trades", lambda: ran.append("1") or [])
    assert not n.job("trades", lambda: ran.append("2") or [])  # one waits already
    assert n.job("summary", lambda: [])
    assert ran == []  # nothing ran in the caller's thread
    hanging.release.set()
    n.close(5)
    assert ran == ["1"]


def test_a_failing_job_is_logged_and_the_worker_goes_on():
    logs: list[str] = []
    rec = Recording()
    n = notifier(rec, logs)
    n.job("bad", lambda: 1 / 0)
    n.post(Message("t", "after"))
    n.close(5)
    assert logs == ["notification job bad failed (ZeroDivisionError)"]
    assert [m.body for m in rec.got] == ["after"]


# ======================= the messages =======================

def test_manual_action_is_urgent_and_other_alerts_are_high():
    assert alert_message("MANUAL ACTION NEEDED in the Alpaca paper dashboard").priority == URGENT
    for text in ("new entries blocked (B1 orphan): x", "held: run_day will not watch",
                 "the market-data request was refused (SIP)", "journal note failed"):
        assert alert_message(text).priority == HIGH


def test_answer_messages_name_who_answered():
    order = {"qty": 8, "stop_loss": "358.32", "take_profit": "370.04"}
    m = answer_message("TSLA", "approved_not_sent", None, approved_by="auto_paper",
                       order=order, limit="364.68", sent="submitted")
    assert m.priority == DEFAULT and "approved by auto_paper" in m.body
    assert "8 shares, limit 364.68, stop 358.32, target 370.04" in m.body
    assert "submitted" in m.body
    m = answer_message("TSLA", "declined", "not approved", approved_by="ivan", order=order,
                       limit=None, sent=None)
    assert "declined (not approved)" in m.body
    m = answer_message("TSLA", "refused_after_approval", "re-check failed at risk: x",
                       approved_by="ivan", order=order, limit=None, sent=None)
    assert "ivan said yes" in m.body and "re-check failed" in m.body
    m = answer_message("TSLA", "journal_error", "journal unavailable", approved_by="ivan",
                       order=None, limit=None, sent=None)
    assert m.priority == HIGH and "journal" in m.title


def test_trade_watch_announces_new_fills_and_closes_only(tmp_path):
    j = Journal(tmp_path / "j.jsonl")
    when = datetime(2026, 11, 24, 10, 0, tzinfo=NY)
    for e in closed_trade(when, pnl="-3.80", symbol="TSLA"):  # before the baseline
        j.append(e)
    watch = TradeWatch(j)
    watch.baseline()
    assert watch() == []
    cid = sent(j, symbol="SPY", qty=2, at=when)
    assert watch() == []  # sent, nothing filled yet
    j.record_order_event(cid, "partially_filled", when + timedelta(seconds=5), filled_qty=1,
                         avg_price="718.30")
    (m,) = watch()
    assert "SPY: entry partly filled, 1 of 2 shares at an average 718.30" in m.body
    j.record_order_event(cid, "filled", when + timedelta(seconds=6), filled_qty=2,
                         avg_price="718.31")
    (m,) = watch()
    assert "entry filled, 2 of 2" in m.body
    j.record_order_event(cid, "closed", when + timedelta(minutes=5), closed_by="target",
                         realized_pnl="6.70")
    (m,) = watch()
    assert "SPY: closed by target, 2 shares; realized P&L 6.70" in m.body
    assert watch() == []


def test_trade_watch_skips_a_journal_it_cannot_read(tmp_path):
    j = Journal(tmp_path / "j.jsonl")
    watch = TradeWatch(j)
    watch.baseline()
    (tmp_path / "j.jsonl").write_text('{"status": "x"}', encoding="utf-8")  # cut off
    assert watch() == []


def test_the_summary_counts_the_day(tmp_path):
    j = Journal(tmp_path / "j.jsonl")
    day = datetime(2026, 11, 24, 10, 0, tzinfo=NY)
    iso = day.isoformat()
    yesterday = (day - timedelta(days=1)).isoformat()
    for e in [{"status": "pass", "run_id": "r1", "symbol": "AA", "checked_at": iso},
              {"status": "pass", "run_id": "r2", "symbol": "BB", "checked_at": iso},
              {"status": "pass", "run_id": "r0", "symbol": "ZZ", "checked_at": yesterday},
              {"status": "skipped", "run_id": "r3", "symbol": "CC", "checked_at": iso},
              {"status": "declined", "run_id": "r4", "symbol": "DD", "checked_at": iso},
              {"status": "no_order", "run_id": "r5", "symbol": "EE", "checked_at": iso}]:
        j.append(e)
    trade = closed_trade(day, pnl="-3.80", symbol="TSLA")
    trade[0]["checked_at"] = iso
    for e in trade:
        j.append(e)
    win = closed_trade(day, pnl="12.40", symbol="NVDA")
    win[0]["checked_at"] = iso
    for e in win:
        j.append(e)
    j.append(approved_entry(day, symbol="AMD") | {"checked_at": iso})  # approved, not sent
    j.add_block("orphan", "start-of-day:XYZ", "a position", day, symbol="XYZ")
    entries_, orders = nt._read_orders(j)  # noqa: SLF001
    m = summary_message(entries_, orders, day.date(), {"decisions": 6, "tokens_used": 123456},
                        "entry window closed")
    lines = m.body.splitlines()
    assert lines[0] == "Day 2026-11-24 ended: entry window closed."
    assert lines[1] == "Decisions 6: BUY 5, PASS 2, failed 0, skipped 1."
    assert lines[2] == "Trades sent 2, closed today 2, still open 0."
    assert lines[3] == "Realized P&L +8.60 (TSLA -3.80; NVDA 12.40)"
    assert lines[4] == ("Drawdown since auto_paper began: auto_paper has not approved an "
                        "order yet.")  # #334, tests/test_notify_drawdown.py
    assert lines[5] == "Tokens used 123456."
    assert lines[6].startswith("Open blocks 1: ") and "orphan XYZ" in lines[6]
    assert m.priority == HIGH  # an open block


def test_the_summary_of_a_quiet_day():
    m = summary_message([], {}, datetime(2026, 11, 24).date(), {}, "no session (Thanksgiving)")
    assert "Realized P&L: no trade closed today." in m.body and "Open blocks: none." in m.body
    assert "Decisions n/a: BUY 0, PASS 0, failed 0, skipped 0." in m.body and m.priority == DEFAULT


def test_the_summary_job_survives_an_unreadable_journal(tmp_path):
    j = Journal(tmp_path / "j.jsonl")
    (tmp_path / "j.jsonl").write_text("not json\n", encoding="utf-8")
    (m,) = nt.summary_job(j, datetime(2026, 11, 24).date(), {"decisions": 2}, "x")()
    assert "could not be read" in m.body and "Decisions 2" in m.body


# ======================= the self-test command =======================

def test_self_test_sends_one_message(capsys):
    rec = Recording()
    assert nt.main(["--test"], sender=rec) == 0
    (m,) = rec.got
    assert m is nt.TEST_MESSAGE and "sent" in capsys.readouterr().out


def test_self_test_reports_a_failed_send(capsys):
    assert nt.main(["--test"], sender=Failing()) == 1
    err = capsys.readouterr().err
    assert err.strip() == "not sent: OSError" and TOPIC not in err


@pytest.mark.parametrize("env, says", [({}, "NTFY_TOPIC is not set"),
                                       ({"NTFY_TOPIC": "abc"}, "shorter than 20")])
def test_self_test_without_an_accepted_topic(env, says, capsys):
    assert nt.main(["--test"], env=env) == 2
    err = capsys.readouterr().err
    assert says in err and "abc" not in err


def test_self_test_needs_the_flag(capsys):
    assert nt.main([], sender=Recording()) == 2


def test_self_test_with_a_topic_reaches_no_network_in_tests(capsys):
    assert nt.main(["--test"], env={"NTFY_TOPIC": TOPIC}) == 1
    captured = capsys.readouterr()
    assert TOPIC not in captured.out + captured.err


# ======================= run_day: never delayed, and what it sends =======================

def run_quietly(day, **kw):
    return finishes(lambda: rd.run_day(day, **kw))


@pytest.mark.parametrize("kind", ["hanging", "failing"])
def test_a_bad_notifier_never_changes_or_delays_the_decisions(tmp_path, monkeypatch, request,
                                                               kind):
    """The same day twice: notifications off, then with a notifier that hangs or fails. The
    decisions start at the same (fake) times and the journal reads the same."""
    syms = ["SA", "SB", "SC"]
    base, clock0, dec0, _ = make_day(tmp_path / "a", monkeypatch, universe=syms,
                                     ask_after_s=LIMITS.max_plan_age_s, crash=("SB",))
    assert run_quietly(base, limits=LIMITS) == rd.OK
    day, clock1, dec1, _ = make_day(tmp_path / "b", monkeypatch, universe=syms,
                                    ask_after_s=LIMITS.max_plan_age_s, crash=("SB",))
    day.notifier = notifier(sender_of(kind, request), queue_max=2)
    assert run_quietly(day, limits=LIMITS) == rd.OK
    assert dec1.calls == dec0.calls and dec1.calls
    strip = lambda d: [{k: v for k, v in e.items() if k != "pid"}  # noqa: E731
                       for e in d.journal.entries()]
    assert strip(day) == strip(base)


class YesTerminal:
    """The watched console, answering yes at once (the real one waits in real time)."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.last_timed_out = False

    def asker(self, deadline, clock):
        def ask(prompt):
            self.asked.append(prompt)
            return "yes"
        return ask


class Approving:
    """run_decision's approval step for real: propose() and approve() on a sealed ledger,
    with the ask and the approver run_day passes."""

    def __init__(self) -> None:
        self.ledger = sealed_ledger()
        self.outcomes: list[object] = []

    def __call__(self, symbol, *, before_analysts, ask, journal, approver=None, **kw):
        before_analysts()
        p = of.propose(self.ledger, "plan-1", journal=journal, clock=lambda: T0,
                       quotes=quotes_at(T0), events=events_clear())
        t = T0 + timedelta(seconds=20)
        out = of.approve(p, self.ledger, journal=journal, ask=ask, clock=lambda: t,
                         quotes=quotes_at(t), events=events_clear(), approver=approver)
        self.outcomes.append(out)
        return SimpleNamespace(outcome=out, record_error=None, ledger_run_id=p.run_id,
                               sent=None)


@pytest.mark.parametrize("mode", ["manual", "auto_paper"])
@pytest.mark.parametrize("kind", ["hanging", "failing", "recording"])
def test_an_approval_is_never_delayed_and_its_answer_is_sent(tmp_path, monkeypatch, request,
                                                             mode, kind):
    limits = MANUAL if mode == "manual" else AUTO
    monkeypatch.setattr(of, "load_checked_limits", Limits(limits))
    approving = Approving()
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA"], decisions=approving)
    day.terminal = YesTerminal()
    sender = sender_of(kind, request)
    day.notifier = notifier(sender, close_wait_s=5 if kind == "recording" else 0.2)
    assert run_quietly(day, limits=limits) == rd.OK
    (outcome,) = approving.outcomes
    assert outcome.status == "approved_not_sent"
    (approved,) = entries(day, "approved_not_sent")
    assert approved["approved_by"] == ("ivan" if mode == "manual" else "auto_paper")
    assert len(day.terminal.asked) == (1 if mode == "manual" else 0)
    if kind != "recording":
        return
    tickets = [m for m in sender.got if "BUY ticket" in m.title]
    answers = [m for m in sender.got if "approved" in m.title]
    assert len(tickets) == (1 if mode == "manual" else 0)
    if tickets:
        assert "answer in the run_day console by" in tickets[0].body
    (answer,) = answers
    o = outcome.recheck.order
    assert f"approved by {approved['approved_by']}." in answer.body
    assert (f"{o['qty']} shares, limit {of.limit_price(outcome.recheck)}, stop "
            f"{o['stop_loss']}, target {o['take_profit']}.") in answer.body
    # (the stand-in approves at the fixtures' T0, another day: test_the_summary_counts_the_day
    # covers the BUY count)
    (summary,) = [m for m in sender.got if m.title.startswith("run_day summary")]
    assert "Decisions 1:" in summary.body


@pytest.mark.parametrize("kind", ["hanging", "failing"])
def test_a_bad_notifier_never_delays_the_reconciler_or_the_flat_by(tmp_path, monkeypatch,
                                                                    request, kind):
    """tests/test_run_day_flatten.py's day, with a notifier that hangs or fails: the
    reconciler still flattens at the flat-by, and run_day still waits for it."""
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch)
    day.notifier = notifier(sender_of(kind, request), queue_max=2)
    cid = holding(sim, day, TUESDAY - timedelta(minutes=20))
    assert run_quietly(day, limits=LIMITS) == rd.OK
    assert sim.positions == {} and sim.writes.count(CLOSE) == 1
    (end,) = entries(day, "run_day_end")
    assert datetime.fromisoformat(end["at"]) >= TUESDAY.replace(minute=55)
    assert events(day.journal, cid)[-1]["status"] == "closed"
    assert finishes(lambda: rd.reconcile_pass(day), timeout_s=30) is True


def test_a_day_of_fills_and_closes_on_the_phone(tmp_path, monkeypatch):
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch)
    rec = Recording()
    day.notifier = notifier(rec, close_wait_s=10)
    cid = sent(day.journal, at=TUESDAY - timedelta(seconds=5))
    sim.add_entry(cid)  # working at the start; it fills during the watch
    pass_sleep = day.sleep

    def sleep(s):
        if sim.entries[cid]["filled_qty"] == "0":
            sim.fill(cid)  # between two reconcile passes, after the baseline
        pass_sleep(s)

    day.sleep = sleep
    assert run_quietly(day, limits=LIMITS) == rd.OK
    close = events(day.journal, cid)[-1]
    assert close["status"] == "closed"
    bodies = [m.body for m in rec.got]
    assert any(b.startswith("SPY: entry filled, 1 of 1 shares at an average") for b in bodies)
    assert any(f"SPY: closed by flatten, 1 shares; realized P&L {close['realized_pnl']}" in b
               for b in bodies)
    (summary,) = [m for m in rec.got if m.title.startswith("run_day summary")]
    assert "Trades sent 1, closed today 1, still open 0." in summary.body
    assert f"(SPY {close['realized_pnl']})" in summary.body


def test_manual_action_at_the_exit_is_urgent_and_repeats_are_dropped(tmp_path, monkeypatch):
    import pipeline.flatten as fl
    monkeypatch.setattr(fl, "CONFIRM_WAIT_S", 0.0)
    sim, faulty, day, clock, dec, out = paper_day(tmp_path, monkeypatch)
    rec = Recording()
    day.notifier = notifier(rec, close_wait_s=10)
    holding(sim, day, TUESDAY - timedelta(minutes=20))
    sim.close_fills = False  # the close never fills
    assert run_quietly(day, limits=LIMITS) == rd.OK
    exits = [m for m in rec.got if "run_day exits with this still open" in m.body]
    assert len(exits) == 1 and exits[0].priority == URGENT
    assert any("not flat 3 minutes before the close" in m.body and m.priority == HIGH
               for m in rec.got)
    keys_ = [alert_key(m.body) for m in rec.got if m.priority in (HIGH, URGENT)
             and not m.title.startswith("run_day summary")]
    assert len(keys_) == len(set(keys_))  # each alert at most once in the window
    reconcile_alerts = [e["message"] for e in entries(day, "reconcile_alert")]
    assert len(reconcile_alerts) > len(keys_)  # the console and journal keep every repeat


def test_a_held_day_is_a_priority_notification(tmp_path, monkeypatch):
    from tests.order_helpers import sent_order
    day, clock, dec, out = make_day(tmp_path, monkeypatch)
    for e in sent_order(datetime(2026, 11, 20, 10, 0, tzinfo=NY)):
        day.journal.append(e)
    rec = Recording()
    day.notifier = notifier(rec, close_wait_s=5)
    assert run_quietly(day, limits=LIMITS) == rd.HELD
    held = [m for m in rec.got if "earlier day may still hold a position" in m.body]
    assert len(held) == 1 and held[0].priority == HIGH
    assert any(m.title.startswith("run_day summary") and "held" in m.body for m in rec.got)


def test_a_refused_start_is_a_priority_notification(tmp_path, monkeypatch):
    from dataclasses import replace
    day, clock, dec, out = make_day(tmp_path, monkeypatch)
    rec = Recording()
    day.notifier = notifier(rec, close_wait_s=5)
    monkeypatch.setattr(rd, "load_checked_limits", lambda limits=None: replace(LIMITS,
                                                                                paper=False))
    assert rd.run_day(day) == rd.REFUSED
    (m,) = rec.got
    assert m.priority == HIGH and "paper must be true" in m.body
    assert out == ["refused: paper must be true (CLAUDE.md rule 6)"]


def test_a_journal_error_is_a_priority_notification(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch)
    rec = Recording()
    day.notifier = notifier(rec, close_wait_s=5)

    def refuse(entry):
        raise JournalError("journal write failed (PermissionError)")

    monkeypatch.setattr(day.journal, "append", refuse)
    day.note("run_day_scan", ok=True)
    day.notifier.close(5)
    (m,) = rec.got
    assert m.priority == HIGH and "run_day_scan entry was not journaled" in m.body


def test_a_sip_refusal_is_sent_once(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch)
    rec = Recording()
    day.notifier = notifier(rec, close_wait_s=5)
    day.feed_alert("the SIP request was refused: check the subscription")
    day.feed_alert("the SIP request was refused again")
    day.notifier.close(5)
    (m,) = rec.got
    assert m.priority == HIGH and "SIP" in m.body


def test_the_live_build_reads_the_topic_from_the_environment():
    """run_day builds its notifier only from NTFY_TOPIC (notifier_from_env), and a test day
    has notifications off."""
    import inspect
    assert "notifier_from_env()" in inspect.getsource(rd._build_live)  # noqa: SLF001
    assert rd.Day.__dataclass_fields__["notifier"].default is nt.NULL_NOTIFIER
