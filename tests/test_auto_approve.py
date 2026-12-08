"""approval_mode auto_paper (#285): run_day answers its own tickets, on the PAPER account only.

Offline: hand-built sealed ledgers, tmp_path journals and fake clocks. No model, no network.
Everything after the answer (the re-check, the caps, the kill switch) must be exactly what it
is in manual mode; only who answers changes.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest

import pipeline.order_flow as of
import pipeline.run_day as rd
import tools.config as tc
from journal.log import APPROVED, Journal, JournalError
from pipeline.order_flow import (
    AUTO_YES_LINE,
    HUMAN_APPROVER,
    AutoPaperApprover,
    approve,
    auto_paper_refusal,
    propose,
)
from tests.order_helpers import (
    AS_OF,
    T0,
    events_clear,
    events_of,
    plan,
    quotes_at,
    raw_lines,
    sealed_ledger,
)
from tests.test_orchestrator import clean_env, loopback_only  # noqa: F401  (autouse fixtures)
from tests.test_run_day import EXAMPLE, entries, make_day
from tools.config import (
    APPROVAL_MODES,
    AUTO_PAPER_APPROVAL,
    CONFIG_DIR,
    MANUAL_APPROVAL,
    limits_from_dict,
    load_limits,
)

EXAMPLE_LIMITS = json.loads((CONFIG_DIR / "limits.example.json").read_text(encoding="utf-8"))
MANUAL = load_limits(CONFIG_DIR / "limits.example.json")
AUTO = limits_from_dict({**EXAMPLE_LIMITS, "approval_mode": "auto_paper"})


class Limits:
    """What load_checked_limits returns, switchable mid-test (an edit to limits.json)."""

    def __init__(self, limits) -> None:
        self.now = limits
        self.calls = 0

    def __call__(self, *a, **k):
        self.calls += 1
        if isinstance(self.now, Exception):
            raise self.now
        return self.now


@pytest.fixture
def limits(monkeypatch):
    cfg = Limits(AUTO)
    monkeypatch.setattr(of, "load_checked_limits", cfg)
    return cfg


@pytest.fixture
def journal(tmp_path):
    return Journal(tmp_path / "decisions.jsonl")


@pytest.fixture
def ledger():
    return sealed_ledger()


def at(t):
    return lambda: t


def never_ask(_prompt: str) -> str:
    raise AssertionError("the human must not be asked")


class Console:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, text: str) -> None:
        self.lines.append(text)


def proposed(ledger, journal, t=T0):
    p = propose(ledger, "plan-1", journal=journal, clock=at(t), quotes=quotes_at(t),
                events=events_clear())
    assert p.ok, p.reason
    return p


def auto_approve(p, ledger, journal, *, t=T0 + timedelta(seconds=20), ask=never_ask,
                 console=None, events=None, quotes=None):
    approver = AutoPaperApprover(console if console is not None else Console())
    out = approve(p, ledger, journal=journal, ask=ask, clock=at(t),
                  quotes=quotes or quotes_at(t), events=events or events_clear(),
                  approver=approver)
    return out, approver


# ======================= 1. the setting =======================

def test_the_modes_and_the_default():
    assert APPROVAL_MODES == ("manual", "auto_paper")
    assert MANUAL_APPROVAL == "manual" and AUTO_PAPER_APPROVAL == "auto_paper"
    assert tc.Limits.__dataclass_fields__["approval_mode"].default == "manual"


def test_a_missing_key_means_manual():
    d = {k: v for k, v in EXAMPLE_LIMITS.items() if k != "approval_mode"}
    assert limits_from_dict(d).approval_mode == "manual"


def test_the_example_config_ships_manual():
    assert EXAMPLE_LIMITS["approval_mode"] == "manual" and MANUAL.approval_mode == "manual"
    assert EXAMPLE_LIMITS["paper"] is True


def test_auto_paper_is_accepted_with_paper_true():
    assert AUTO.approval_mode == "auto_paper" and AUTO.paper is True


@pytest.mark.parametrize("bad", ["auto", "AUTO_PAPER", "Manual", " manual", "", "live", "auto_live",
                                 None, True, 1, ["auto_paper"]])
def test_any_other_value_is_refused(bad):
    with pytest.raises(ValueError, match="approval_mode must be one of manual, auto_paper"):
        limits_from_dict({**EXAMPLE_LIMITS, "approval_mode": bad})


def test_auto_paper_with_paper_false_is_an_invalid_config():
    with pytest.raises(ValueError, match="approval_mode auto_paper requires paper true"):
        limits_from_dict({**EXAMPLE_LIMITS, "paper": False, "approval_mode": "auto_paper"})


def test_manual_with_paper_false_is_still_a_valid_config():
    # unchanged by #285: paper false is refused by run_day and risk_check, not the loader
    assert limits_from_dict({**EXAMPLE_LIMITS, "paper": False}).approval_mode == "manual"


# ======================= 2. paper only, never live =======================

def test_refusal_allows_auto_paper_on_paper():
    assert auto_paper_refusal(AUTO) is None


def test_refusal_never_with_a_live_flag():
    assert auto_paper_refusal(AUTO, live=True) == "auto_paper never runs with a live flag"


def test_refusal_without_paper_true():
    for paper in (False, None, "true", 1):
        assert auto_paper_refusal(replace(AUTO, paper=paper)) == "auto_paper requires paper true"


def test_refusal_in_manual_mode():
    assert "approval_mode is 'manual'" in auto_paper_refusal(MANUAL)


def test_run_day_refuses_auto_paper_with_paper_false(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA"])
    assert rd.run_day(day, limits=replace(AUTO, paper=False)) == rd.REFUSED
    assert out[-1] == "refused: limits config is invalid"  # the loader refuses it first
    assert dec.calls == [] and not (tmp_path / "j.jsonl").exists()
    assert not (tmp_path / "state").exists()  # refused before the lock and the budget


def test_run_day_refuses_a_live_flag_in_auto_paper(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA"])
    day.live = True
    assert rd.run_day(day, limits=AUTO) == rd.REFUSED
    assert out[-1] == "refused: run_day is paper only and never runs with a live flag"
    assert dec.calls == [] and not (tmp_path / "j.jsonl").exists()
    assert not (tmp_path / "state").exists()


def test_run_day_refuses_a_live_flag_in_manual_too(tmp_path, monkeypatch):
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA"])
    day.live = True
    assert rd.run_day(day, limits=MANUAL) == rd.REFUSED
    assert out[-1] == "refused: run_day is paper only and never runs with a live flag"
    assert dec.calls == [] and not (tmp_path / "j.jsonl").exists()
    assert not (tmp_path / "state").exists()


def test_main_refuses_a_live_flag_before_anything_is_built(tmp_path, monkeypatch, capsys):
    import pipeline.budget as pb
    (tmp_path / "run_day.json").write_text(json.dumps(EXAMPLE), encoding="utf-8")
    monkeypatch.setattr(pb, "CONFIG_PATH", tmp_path / "run_day.json")

    def build(*a, **k):
        raise AssertionError("nothing may be built with --live")

    with pytest.raises(SystemExit) as exc:
        rd.main(["--scheduled", "--send", "--live"], build=build)
    assert exc.value.code == 2
    assert "unrecognized arguments: --live" in capsys.readouterr().err


def test_a_live_day_is_not_the_default():
    assert rd.Day.__dataclass_fields__["live"].default is False


# ======================= 3. only who answers changes =======================

def test_auto_paper_approves_without_asking_and_prints_the_ticket(ledger, journal, limits):
    console = Console()
    p = proposed(ledger, journal)
    out, approver = auto_approve(p, ledger, journal, console=console)
    assert out.status == APPROVED and approver.last_answer == "yes"
    ticket, said = console.lines
    assert "plan-1" in ticket or "TSLA" in ticket
    assert said == AUTO_YES_LINE and "PAPER" in AUTO_YES_LINE
    (e,) = raw_lines(journal)
    assert e["status"] == APPROVED and e["approved_by"] == "auto_paper"
    assert e["ticket"] == ticket  # journaled exactly as printed
    assert limits.calls >= 2  # the ticket's own read, then the re-check's


def test_auto_and_manual_approve_the_identical_order(tmp_path, limits):
    led = sealed_ledger()
    j_auto, j_man = Journal(tmp_path / "a.jsonl"), Journal(tmp_path / "m.jsonl")
    auto_approve(proposed(led, j_auto), led, j_auto)
    limits.now = MANUAL
    approve(proposed(led, j_man), led, journal=j_man, ask=lambda _q: "yes",
            clock=at(T0 + timedelta(seconds=20)), quotes=quotes_at(T0 + timedelta(seconds=20)),
            events=events_clear())
    (a,), (m,) = raw_lines(j_auto), raw_lines(j_man)
    assert m["approved_by"] == HUMAN_APPROVER == "ivan" and a["approved_by"] == "auto_paper"
    same = {k: v for k, v in a.items() if k != "approved_by"}
    assert same == {k: v for k, v in m.items() if k != "approved_by"}


def test_a_human_decline_journals_the_ticket(ledger, journal, limits):
    limits.now = MANUAL
    p = proposed(ledger, journal)
    out = approve(p, ledger, journal=journal, ask=lambda _q: "no", clock=at(T0),
                  quotes=quotes_at(T0), events=events_clear())
    assert out.status == "declined"
    (e,) = raw_lines(journal)
    assert e["status"] == "declined" and "ORDER" in e["ticket"].upper()
    assert "approved_by" not in e


def test_a_refused_proposal_is_never_answered(ledger, journal, limits):
    console = Console()
    p = propose(ledger, "plan-9", journal=journal, clock=at(T0), quotes=quotes_at(T0),
                events=events_clear())
    out, approver = auto_approve(p, ledger, journal, console=console)
    assert out.status == "no_order" and approver.last_answer is None and console.lines == []
    assert [e["status"] for e in raw_lines(journal)] == ["no_order"]


def test_the_plan_expiry_still_refuses(ledger, journal, limits):
    p = proposed(ledger, journal)
    late = AS_OF + timedelta(seconds=AUTO.max_plan_age_s + 1)
    out, _ = auto_approve(p, ledger, journal, t=late)
    assert out.status == "refused_after_approval" and "re-check failed at size" in out.reason
    (e,) = raw_lines(journal)
    assert e["status"] == "refused_after_approval" and e["approved_by"] == "auto_paper"


def test_a_stale_quote_still_refuses(ledger, journal, limits):
    p = proposed(ledger, journal)
    t = T0 + timedelta(seconds=20)
    stale = quotes_at(t - timedelta(seconds=AUTO.max_order_quote_age_s + 5))
    out, _ = auto_approve(p, ledger, journal, t=t, quotes=stale)
    assert out.status == "refused_after_approval" and "live quote is" in out.reason
    assert APPROVED not in [e["status"] for e in raw_lines(journal)]


def test_the_event_gate_still_refuses_at_the_re_check(ledger, journal, limits):
    p = proposed(ledger, journal)
    blocked = events_of(halts={"ok": False, "reason": "halt feed unavailable"})
    out, _ = auto_approve(p, ledger, journal, events=blocked)
    assert out.status == "refused_after_approval" and "event gate UNKNOWN" in out.reason
    assert APPROVED not in [e["status"] for e in raw_lines(journal)]


def test_a_changed_plan_still_refuses(ledger, journal, limits):
    p = proposed(ledger, journal)
    other = sealed_ledger([plan(entry="364.00", stop="358.14", risk_per_share="5.86",
                                target="369.86", last_close="364.00")])
    out, _ = auto_approve(p, other, journal)
    assert out.status == "changed_after_approval"
    (e,) = raw_lines(journal)
    assert e["approved_by"] == "auto_paper"


def test_risk_check_still_runs_at_the_re_check(ledger, journal, limits):
    p = proposed(ledger, journal)
    limits.now = replace(AUTO, max_trades_per_day=1)
    journal.append({"status": APPROVED, **_filler()})  # a trade already taken today
    out, _ = auto_approve(p, ledger, journal)
    assert out.status == "refused_after_approval"
    assert "re-check failed at risk" in out.reason and "open position" in out.reason


def _filler() -> dict:
    from tests.order_helpers import approved_entry
    e = approved_entry(T0)
    e.pop("status")
    return e


# ======================= 4. switching modes mid-day =======================

def test_switched_back_to_manual_asks_the_human(ledger, journal, limits):
    p = proposed(ledger, journal)
    limits.now = MANUAL
    asked: list[str] = []
    console = Console()

    def human(q):
        asked.append(q)
        return "yes"

    out, approver = auto_approve(p, ledger, journal, ask=human, console=console)
    assert out.status == APPROVED and len(asked) == 1 and console.lines == []
    assert approver.last_answer is None
    (e,) = raw_lines(journal)
    assert e["approved_by"] == "ivan" and e["ticket"] == asked[0]


def test_switched_back_to_manual_and_the_human_declines(ledger, journal, limits):
    p = proposed(ledger, journal)
    limits.now = MANUAL
    out, _ = auto_approve(p, ledger, journal, ask=lambda _q: "")
    assert out.status == "declined" and out.reason == "not approved"


def test_an_unreadable_config_at_the_ticket_approves_nothing(ledger, journal, limits):
    console = Console()
    p = proposed(ledger, journal)
    limits.now = ValueError("limits config is invalid")
    out, approver = auto_approve(p, ledger, journal, console=console)
    assert out.status == "declined"
    assert out.reason == "auto approval refused: limits config is invalid"
    assert approver.last_answer is None and console.lines[-1].startswith("no order: ")
    (e,) = raw_lines(journal)
    assert e["status"] == "declined" and e["reason"] == out.reason and e["ticket"]
    assert e["approval_mode"] == "auto_paper"  # never reads as a human's no


def test_paper_not_true_at_the_ticket_approves_nothing(ledger, journal, limits):
    p = proposed(ledger, journal)
    limits.now = replace(AUTO, paper=False)  # hand-built, past the loader's own check
    out, _ = auto_approve(p, ledger, journal)
    assert out.status == "declined" and out.reason.endswith("auto_paper requires paper true")
    assert APPROVED not in [e["status"] for e in raw_lines(journal)]


def test_a_journal_failure_after_an_auto_yes_is_not_journaled_as_approved(ledger, journal,
                                                                          limits, monkeypatch):
    p = proposed(ledger, journal)

    def fail(*a, **k):
        raise JournalError("disk full")

    monkeypatch.setattr(Journal, "append", fail)
    approver = AutoPaperApprover(Console())
    with pytest.raises(JournalError):
        approve(p, ledger, journal=journal, ask=never_ask, clock=at(T0), quotes=quotes_at(T0),
                events=events_clear(), approver=approver)
    # run_decision reads this to say the failure came "after a yes" (#192)
    assert approver.last_answer == "yes"


# ======================= 5. the kill switch =======================

def test_kill_switch_stops_a_new_entry_before_any_answer(ledger, journal, limits):
    limits.now = replace(AUTO, trading_enabled=False)
    console = Console()
    p = propose(ledger, "plan-1", journal=journal, clock=at(T0), quotes=quotes_at(T0),
                events=events_clear())
    assert not p.ok and "kill switch" in p.reason
    out, approver = auto_approve(p, ledger, journal, console=console)
    assert out.status == "no_order" and console.lines == [] and approver.last_answer is None
    assert [e["status"] for e in raw_lines(journal)] == ["no_order"]


def test_kill_switch_set_after_the_ticket_stops_it_at_the_re_check(ledger, journal, limits):
    p = proposed(ledger, journal)
    limits.now = replace(AUTO, trading_enabled=False)
    out, approver = auto_approve(p, ledger, journal)
    assert approver.last_answer == "yes"  # auto_paper answered; the re-check still refuses
    assert out.status == "refused_after_approval" and "kill switch" in out.reason
    assert APPROVED not in [e["status"] for e in raw_lines(journal)]


def test_the_documented_edit_stops_auto_paper(tmp_path, monkeypatch):
    """The one config edit docs/run_day_task_scheduler.md documents: set "trading_enabled"
    to false in config/limits.json. Read from the real file, through the real loaders."""
    monkeypatch.setattr(tc, "CONFIG_DIR", tmp_path)
    path = tmp_path / "limits.json"
    cfg = {**EXAMPLE_LIMITS, "approval_mode": "auto_paper"}
    path.write_text(json.dumps(cfg), encoding="utf-8")
    led = sealed_ledger()
    journal = Journal(tmp_path / "j.jsonl")
    out, _ = auto_approve(proposed(led, journal), led, journal)
    assert out.status == APPROVED  # auto_paper on, from the file

    path.write_text(json.dumps({**cfg, "trading_enabled": False}), encoding="utf-8")
    led2 = sealed_ledger(symbol="AAPL", plans=[plan(symbol="AAPL")])
    console = Console()
    p = propose(led2, "plan-1", journal=journal, clock=at(T0), quotes=quotes_at(T0),
                events=events_clear())
    out, approver = auto_approve(p, led2, journal, console=console)
    assert out.status == "no_order" and "kill switch" in (out.reason or "")
    assert console.lines == [] and approver.last_answer is None


def test_switching_back_to_manual_by_file_asks_the_human(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "CONFIG_DIR", tmp_path)
    path = tmp_path / "limits.json"
    path.write_text(json.dumps({**EXAMPLE_LIMITS, "approval_mode": "auto_paper"}),
                    encoding="utf-8")
    led = sealed_ledger()
    journal = Journal(tmp_path / "j.jsonl")
    p = proposed(led, journal)
    path.write_text(json.dumps({**EXAMPLE_LIMITS, "approval_mode": "manual"}), encoding="utf-8")
    out, _ = auto_approve(p, led, journal, ask=lambda _q: "no")
    assert out.status == "declined" and out.reason == "not approved"


# ======================= run_day wiring =======================

class Recording:
    """A stand-in for run_decision that keeps the approver run_day passed."""

    def __init__(self) -> None:
        self.approvers: list[object] = []

    def __call__(self, symbol, *, before_analysts, ask, approver=None, **kw):
        from types import SimpleNamespace
        before_analysts()
        self.approvers.append(approver)
        return SimpleNamespace(outcome=SimpleNamespace(status="pass", reason=None),
                               record_error=None, ledger_run_id=f"run-{symbol}")


def test_run_day_in_auto_paper_passes_an_approver_and_records_the_mode(tmp_path, monkeypatch):
    rec = Recording()
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA"], decisions=rec)
    assert rd.run_day(day, limits=AUTO) == rd.OK
    assert rec.approvers and all(isinstance(a, AutoPaperApprover) for a in rec.approvers)
    assert rec.approvers[0].write == day.write
    assert any("approval_mode auto_paper" in line and "trading_enabled false" in line
               for line in out)
    (start,) = entries(day, "run_day_start")
    assert start["approval_mode"] == "auto_paper"


def test_run_day_in_manual_passes_no_approver(tmp_path, monkeypatch):
    rec = Recording()
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA"], decisions=rec)
    assert rd.run_day(day, limits=MANUAL) == rd.OK
    assert rec.approvers and all(a is None for a in rec.approvers)
    assert not any("auto_paper" in line for line in out)
    (start,) = entries(day, "run_day_start")
    assert start["approval_mode"] == "manual"


def test_only_run_day_builds_an_approver():
    """pipeline.decide, the smoke scripts and every other caller always ask a human."""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    users = sorted(str(p.relative_to(root)).replace("\\", "/")
                   for d in ("pipeline", "agents", "tools", "journal", "evals")
                   for p in (root / d).rglob("*.py")
                   if "AutoPaperApprover(" in p.read_text(encoding="utf-8"))
    assert users == ["pipeline/run_day.py"]


# ======================= a whole decision (pipeline.decide.run_decision) =======================

def test_a_whole_decision_in_auto_paper_asks_nobody(tmp_path, monkeypatch, limits):
    from tests.test_phase5_gate_d import run_scenario
    console = Console()
    result, journal, asked, _ = run_scenario(monkeypatch, tmp_path, "clean-buy",
                                             answers=never_ask,
                                             approver=AutoPaperApprover(console))
    assert asked == [] and result.outcome.status == APPROVED
    (e,) = [x for x in raw_lines(journal) if x["status"] == APPROVED]
    assert e["approved_by"] == "auto_paper" and e["ticket"] == console.lines[0]


def test_a_journal_lock_timeout_after_an_auto_yes_says_after_a_yes(tmp_path, monkeypatch, limits):
    """#129/#192 in auto_paper: the lock is held elsewhere from the auto yes on. Nothing is
    approved, and the record says the failure came after a yes, as it does for a human's."""
    import threading

    import journal.log as jl
    import pipeline.decide as decide
    from tests.test_phase5_gate_d import run_scenario
    monkeypatch.setattr(jl, "LOCK_TIMEOUT_S", 0.3)
    holder = Journal(tmp_path / "clean-buy.jsonl")
    hold, release = threading.Event(), threading.Event()

    def keep_lock():
        with holder.exclusive():
            hold.set()
            release.wait(5)

    def write(text):
        if text == AUTO_YES_LINE:
            threading.Thread(target=keep_lock, daemon=True).start()
            hold.wait(5)

    real_append = Journal.append

    def append_spy(self, entry):
        if entry["status"] == decide.JOURNAL_LOCKED:
            release.set()
        return real_append(self, entry)

    monkeypatch.setattr(Journal, "append", append_spy)
    result, journal, asked, _ = run_scenario(monkeypatch, tmp_path, "clean-buy",
                                             answers=never_ask,
                                             approver=AutoPaperApprover(write))
    release.set()
    assert asked == [] and result.outcome.status == decide.JOURNAL_LOCKED
    assert "after a yes" in result.outcome.reason and "nothing approved" in result.outcome.reason
    statuses = [e["status"] for e in raw_lines(journal)]
    assert decide.JOURNAL_LOCKED in statuses and APPROVED not in statuses


# ======================= review follow-ups =======================

def test_without_an_approver_the_human_is_asked_even_in_auto_paper(ledger, journal, limits):
    """pipeline.decide's CLI and the smoke scripts pass no approver: a human answers, whatever
    the config says."""
    assert limits.now.approval_mode == "auto_paper"
    asked: list[str] = []
    p = proposed(ledger, journal)
    out = approve(p, ledger, journal=journal, ask=lambda q: asked.append(q) or "yes",
                  clock=at(T0 + timedelta(seconds=20)),
                  quotes=quotes_at(T0 + timedelta(seconds=20)), events=events_clear())
    assert len(asked) == 1 and out.status == APPROVED
    (e,) = raw_lines(journal)
    assert e["approved_by"] == "ivan"


def test_check_before_send_still_blocks_an_auto_approved_order(ledger, journal, limits):
    from pipeline.order_flow import check_before_send
    out, _ = auto_approve(proposed(ledger, journal), ledger, journal)
    assert out.status == APPROVED
    now = T0 + timedelta(seconds=25)
    assert check_before_send(out.recheck, journal=journal, now=now)["verdict"] == "PASS"
    limits.now = replace(AUTO, trading_enabled=False)  # the kill switch before the send
    verdict = check_before_send(out.recheck, journal=journal, now=now)
    assert verdict["verdict"] == "BLOCK"
    assert any("kill switch" in r for r in verdict["reasons"])


def test_the_kill_switch_edited_in_the_file_after_the_ticket_stops_it(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "CONFIG_DIR", tmp_path)
    path = tmp_path / "limits.json"
    cfg = {**EXAMPLE_LIMITS, "approval_mode": "auto_paper"}
    path.write_text(json.dumps(cfg), encoding="utf-8")
    led = sealed_ledger()
    journal = Journal(tmp_path / "j.jsonl")
    p = proposed(led, journal)
    path.write_text(json.dumps({**cfg, "trading_enabled": False}), encoding="utf-8")
    out, approver = auto_approve(p, led, journal)
    assert approver.last_answer == "yes"
    assert out.status == "refused_after_approval" and "kill switch" in out.reason
    assert APPROVED not in [e["status"] for e in raw_lines(journal)]


def test_a_run_started_in_manual_never_auto_approves(tmp_path, monkeypatch):
    """Started in manual, then limits.json says auto_paper before the first decision: every
    loader reads the edited file, and run_day still passes no approver."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    monkeypatch.setattr(tc, "CONFIG_DIR", cfg_dir)
    (cfg_dir / "limits.json").write_text(json.dumps(EXAMPLE_LIMITS), encoding="utf-8")

    class Edits(Recording):
        def __call__(self, symbol, **kw):
            (cfg_dir / "limits.json").write_text(
                json.dumps({**EXAMPLE_LIMITS, "approval_mode": "auto_paper"}), encoding="utf-8")
            assert of.load_checked_limits().approval_mode == "auto_paper"  # the edit is seen
            return super().__call__(symbol, **kw)

    rec = Edits()
    day, clock, dec, out = make_day(tmp_path, monkeypatch, universe=["SA", "SB"],
                                    decisions=rec)
    assert rd.run_day(day) == rd.OK  # started from the file, in manual
    assert len(rec.approvers) >= 2 and all(a is None for a in rec.approvers)
