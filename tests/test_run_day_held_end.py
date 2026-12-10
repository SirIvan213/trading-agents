"""#296: a held day still ends its record. A journal that cannot be read at the start-of-day
check holds the day like any other held day: no decision, an alert, and then `_end`, which
journals `run_day_end` (best effort), sends the day's summary and marks the heartbeat "ended"
(so the watchdog does not page for a day that is over). Fake clock, tmp journal and state, a
recording notifier; no network, no billed call."""
from __future__ import annotations

import json
from datetime import datetime

import pytest

import pipeline.run_day as rd
from journal.log import JournalError
from pipeline.notify import HIGH, URGENT
from tests.order_helpers import sent_order
from tests.test_notify import Recording, notifier, run_quietly
from tests.test_reconcile import keys  # noqa: F401  (autouse)
from tests.test_run_day import LIMITS, NY, entries, make_day
from tests.test_run_day_flatten import paper_day

REASON = "held: the journal cannot be read at the start of day"


def unreadable_at_the_check(day, monkeypatch):
    def refuse(now):
        raise JournalError("journal read failed (PermissionError)")

    monkeypatch.setattr(day.journal, "expire_unsent", refuse)


def summaries(rec):
    return [m for m in rec.got if m.title.startswith("run_day summary")]


def phase(day):
    return json.loads(day.heartbeat_path.read_text(encoding="utf-8"))["phase"]


def test_an_unreadable_journal_at_the_check_ends_the_day_with_its_summary(tmp_path,
                                                                          monkeypatch):
    day, _clock, dec, out = make_day(tmp_path, monkeypatch)
    rec = Recording()
    day.notifier = notifier(rec, close_wait_s=5)
    unreadable_at_the_check(day, monkeypatch)
    assert run_quietly(day, limits=LIMITS) == rd.HELD
    assert dec.calls == []
    (end,) = entries(day, "run_day_end")
    assert end["reason"] == REASON and end["decisions"] == 0
    (alert,) = [e["message"] for e in entries(day, "run_day_alert")]
    assert alert.startswith("journal unreadable at the start of day: journal read failed")
    assert "No decisions today (fail closed)" in alert
    assert "MANUAL ACTION" not in alert  # no broker: nothing to watch
    (summary,) = summaries(rec)
    assert REASON in summary.body
    assert phase(day) == "ended" and day.ended
    assert any(line.startswith(f"run_day ends: {REASON}") for line in out)


def test_a_journal_that_cannot_be_written_either_still_sends_the_summary(tmp_path,
                                                                         monkeypatch):
    """The journal fails after run_day_start: the end entry cannot be written (a journal
    error notification says so), the summary still goes out, built without the journal."""
    day, _clock, _dec, out = make_day(tmp_path, monkeypatch)
    rec = Recording()
    day.notifier = notifier(rec, close_wait_s=5)
    broken = {"now": False}  # the journal breaks at the start-of-day check, not before
    real_append, real_entries = day.journal.append, day.journal._read_entries

    def refuse(now):
        broken["now"] = True
        raise JournalError("journal read failed (PermissionError)")

    def append(entry):
        if broken["now"]:
            raise JournalError("journal write failed (PermissionError)")
        return real_append(entry)

    def read():
        if broken["now"]:
            raise JournalError("journal read failed (PermissionError)")
        return real_entries()

    monkeypatch.setattr(day.journal, "expire_unsent", refuse)
    monkeypatch.setattr(day.journal, "append", append)
    monkeypatch.setattr(day.journal, "entries", read)
    monkeypatch.setattr(day.journal, "_read_entries", read)  # the summary's lock-free read
    assert run_quietly(day, limits=LIMITS) == rd.HELD
    (summary,) = summaries(rec)
    assert summary.priority == HIGH and REASON in summary.body
    assert "could not be read for the summary" in summary.body
    assert any("run_day_end entry was not journaled" in m.body for m in rec.got)
    assert any("journal note failed (run_day_end)" in line for line in out)
    assert phase(day) == "ended"


def test_with_a_broker_it_says_nothing_watches_today(tmp_path, monkeypatch):
    sim, _faulty, day, _clock, dec, _out = paper_day(tmp_path, monkeypatch)
    rec = Recording()
    day.notifier = notifier(rec, close_wait_s=5)
    unreadable_at_the_check(day, monkeypatch)
    assert run_quietly(day, limits=LIMITS) == rd.HELD
    assert dec.calls == [] and day.reconcile_thread is None and sim.writes == []
    (alert,) = [m for m in rec.got if "journal unreadable at the start of day" in m.body]
    assert alert.priority == URGENT  # MANUAL ACTION NEEDED
    assert "will not watch or flatten any position today" in alert.body
    (end,) = entries(day, "run_day_end")
    assert end["reason"] == REASON
    assert len(summaries(rec)) == 1 and phase(day) == "ended"


@pytest.mark.parametrize("how", ["earlier day", "unreadable journal"])
def test_every_held_day_writes_one_end_and_one_summary(tmp_path, monkeypatch, how):
    day, _clock, _dec, _out = make_day(tmp_path, monkeypatch)
    rec = Recording()
    day.notifier = notifier(rec, close_wait_s=5)
    if how == "earlier day":
        for e in sent_order(datetime(2026, 11, 20, 10, 0, tzinfo=NY)):
            day.journal.append(e)
    else:
        unreadable_at_the_check(day, monkeypatch)
    assert run_quietly(day, limits=LIMITS) == rd.HELD
    assert len(entries(day, "run_day_end")) == 1
    assert len(summaries(rec)) == 1 and "held" in summaries(rec)[0].body
