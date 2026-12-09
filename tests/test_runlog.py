"""run_day's daily log file (pipeline/runlog.py): console copy, faulthandler, unhandled
exceptions. Offline: tmp_path logs, fake notifiers, no network.

The proof that the log never delays or changes a decision:
  - test_a_day_is_the_same_with_and_without_the_log: the same fake day, run with and without
    the log, journals exactly the same entries and makes the same decisions;
  - test_a_stuck_log_never_blocks_a_write / test_a_full_queue_drops_and_never_waits: the
    console write returns at once whatever the log's disk does;
  - test_only_run_days_command_line_imports_the_log: nothing on the trading path can read it.
"""
from __future__ import annotations

import ast
import io
import os
import subprocess
import sys
import threading
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import pipeline.run_day as rd
from pipeline import runlog
from tests.test_orchestrator import clean_env, loopback_only  # noqa: F401  (autouse fixtures)
from tests.test_run_day import LIMITS, SYMS, make_day

NY = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parent.parent
DAY = date(2026, 12, 9)


def fixed_now():
    return datetime(2026, 12, 9, 14, 35, tzinfo=NY)


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@pytest.fixture
def session(tmp_path):
    """A started log over tmp_path, always stopped (streams and hooks put back)."""
    s = runlog.start(["--scheduled", "--send"], log_dir=tmp_path, now=fixed_now)
    assert s is not None
    try:
        yield s
    finally:
        runlog.stop(s, "test")


# ======================= the file =======================

def test_prune_keeps_fourteen_days_and_nothing_else_is_touched(tmp_path):
    for back in range(0, 20):
        runlog.log_path(date.fromordinal(DAY.toordinal() - back), tmp_path).write_text("x")
    (tmp_path / "notes.txt").write_text("keep")
    (tmp_path / "run_day-garbage.log").write_text("keep")
    removed = runlog.prune(tmp_path, DAY)
    kept = sorted(p.name for p in tmp_path.glob("run_day-2026-*.log"))
    assert len(kept) == 14 and kept[0] == "run_day-2026-11-26.log"
    assert len(removed) == 6
    assert (tmp_path / "notes.txt").exists() and (tmp_path / "run_day-garbage.log").exists()


def test_lines_are_stamped_joined_and_scrubbed(tmp_path):
    f = open(tmp_path / "x.log", "a", encoding="utf-8")  # noqa: SIM115
    log = runlog.DayLog(f, env={"ALPACA_API_KEY": "sekrit-value-123"},
                        stamp=lambda: fixed_now().timestamp())
    log.put("\aALERT: key sekrit-value-123 at ")
    log.put("C:\\Users\\jane\\trading-agents\\journal\\decisions.jsonl")
    log.put(" order ta-0123456789abcdef0123456789abcdef\nnext ")
    log.put("line, half")
    log.close()
    text = read(tmp_path / "x.log")
    assert "sekrit" not in text and "jane" not in text and "ta-0123" not in text
    assert text.splitlines()[0] == ("14:35:00.000 ALERT: key [redacted] at [path] order "
                                    "[order]")
    assert text.splitlines()[1] == "14:35:00.000 next line, half"  # written at the close


def test_a_long_line_is_cut(tmp_path):
    f = open(tmp_path / "x.log", "a", encoding="utf-8")  # noqa: SIM115
    log = runlog.DayLog(f, env={})
    log.line("word " * 5000)
    log.close()
    assert len(read(tmp_path / "x.log")) < runlog.LINE_LIMIT + 100


def test_start_copies_the_console_and_stop_puts_it_back(tmp_path, capsys):
    before_out, before_err, before_hook = sys.stdout, sys.stderr, threading.excepthook
    s = runlog.start(["--scheduled"], log_dir=tmp_path, now=fixed_now)
    print("scan at 09:40")
    print("refused: something", file=sys.stderr)
    runlog.stop(s, 0)
    assert (sys.stdout, sys.stderr, threading.excepthook) == (before_out, before_err,
                                                                before_hook)
    out, err = capsys.readouterr()
    assert out == "scan at 09:40\n" and err == "refused: something\n"  # unchanged
    text = read(tmp_path / "run_day-2026-12-09.log")
    assert "run_day started: pid" in text and "arguments --scheduled" in text
    assert "scan at 09:40" in text and "refused: something" in text
    assert text.rstrip().endswith(f"exits with code 0 (pid {os.getpid()})")


def test_a_log_that_cannot_be_opened_is_off_and_changes_nothing(tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    before = sys.stdout
    assert runlog.start([], log_dir=blocker / "logs", now=fixed_now) is None
    assert sys.stdout is before
    assert "run_day log off" in capsys.readouterr().err
    runlog.stop(None, 0)  # nothing to stop


# ======================= never delays =======================

class StuckFile(io.StringIO):
    """A log file whose write hangs until released: a disk that stopped answering."""

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()

    def write(self, s):
        self.release.wait()
        return super().write(s)

    def close(self):
        self.text = self.getvalue()  # what was written, kept past the close
        super().close()


def test_a_stuck_log_never_blocks_a_write():
    stuck = StuckFile()
    log = runlog.DayLog(stuck, env={}, queue_max=50)
    console = io.StringIO()
    tee = runlog.Tee(console, log)
    t0 = time.perf_counter()
    for i in range(2000):
        assert tee.write(f"line {i}\n") == len(f"line {i}\n")
    assert time.perf_counter() - t0 < 1.0  # 2000 writes while the log is stuck
    assert console.getvalue().count("\n") == 2000  # the console got every line, unchanged
    stuck.release.set()
    log.close()


def test_a_full_queue_drops_and_never_waits(tmp_path):
    stuck = StuckFile()
    log = runlog.DayLog(stuck, env={}, queue_max=3)
    for i in range(10):
        log.put(f"{i}\n")  # returns at once even though nothing is written
    assert log._dropped >= 1  # the writer took at most a few before it stuck
    stuck.release.set()
    log.close()
    assert "pieces of output were dropped" in stuck.text


def test_a_broken_log_never_reaches_the_writer():
    class Broken(io.StringIO):
        def write(self, s):
            raise OSError("disk full")

    log = runlog.DayLog(Broken(), env={})
    console = io.StringIO()
    tee = runlog.Tee(console, log)
    assert tee.write("hello\n") == 6
    log.close()
    assert console.getvalue() == "hello\n"


def test_a_day_is_the_same_with_and_without_the_log(tmp_path, monkeypatch):
    """The same fake day (12 symbols, the decision cap, the scans, the heartbeat) journals the
    same entries and makes the same decisions with the log on as with it off."""
    def one_day(where: Path, with_log: bool):
        where.mkdir()
        day, clock, dec, out = make_day(where, monkeypatch, universe=SYMS)
        day.write = print  # the console, so the log copies every line run_day writes
        s = runlog.start([], log_dir=where / "logs", now=fixed_now) if with_log else None
        try:
            code = rd.run_day(day, limits=LIMITS)
        finally:
            runlog.stop(s, "test")
        return code, list(day.journal.entries()), dec.calls

    off = one_day(tmp_path / "off", False)
    on = one_day(tmp_path / "on", True)
    assert on == off
    assert on[0] == rd.OK and len(on[2]) == 10
    text = read(tmp_path / "on" / "logs" / "run_day-2026-12-09.log")
    assert "=== decision: SA at" in text and "run_day ends: decision cap reached" in text


def test_only_run_days_command_line_imports_the_log():
    """No module on the trading path imports pipeline.runlog: only run_day's cli()."""
    importers = []
    for top in ("agents", "evals", "journal", "pipeline", "tools", "ui"):
        for path in (ROOT / top).rglob("*.py"):
            rel = path.relative_to(ROOT)
            if "node_modules" in rel.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.ImportFrom):  # also `from . import runlog`
                    names = [node.module or ""] + [a.name for a in node.names]
                elif isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                if any(n == "runlog" or n.endswith(".runlog") for n in names):
                    importers.append((str(rel).replace("\\", "/"), node))
    assert [r for r, _ in importers] == ["pipeline/run_day.py"]
    (node,) = [n for _, n in importers]
    cli = next(n for n in ast.parse((ROOT / "pipeline/run_day.py").read_text(
        encoding="utf-8")).body if isinstance(n, ast.FunctionDef) and n.name == "cli")
    assert cli.lineno <= node.lineno <= cli.end_lineno  # imported inside cli() only


# ======================= unhandled exceptions =======================

def test_an_unhandled_exception_is_logged_in_full_and_notified(tmp_path, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(runlog, "_notify_crash", sent.append)

    def boom(argv=None, **_):
        def inner():
            raise KeyError("ALPACA_API_KEY")
        try:
            inner()
        except KeyError as exc:
            raise RuntimeError("the day broke") from exc

    monkeypatch.setattr(rd, "main", boom)
    with pytest.raises(RuntimeError, match="the day broke"):
        rd.cli(["--scheduled"], log_dir=tmp_path)
    (log,) = tmp_path.glob("run_day-*.log")
    text = read(log)
    assert "unhandled exception: run_day exits" in text
    assert "tests.test_runlog" in text and "in inner" in text and "in boom" in text
    assert "KeyError: 'ALPACA_API_KEY'" in text and "RuntimeError: the day broke" in text
    assert "direct cause" in text  # the chained exception is there too
    assert "exits with code 1 (unhandled RuntimeError)" in text
    assert len(sent) == 1 and "MANUAL ACTION NEEDED" in sent[0]
    assert "RuntimeError: the day broke" in sent[0]


def test_a_failing_notification_never_changes_the_exit(tmp_path, monkeypatch):
    def fail(text):
        raise OSError("no network")

    monkeypatch.setattr(runlog, "_notify_crash", fail)
    monkeypatch.setattr(rd, "main", lambda argv=None: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        rd.cli([], log_dir=tmp_path)
    assert "ZeroDivisionError" in read(next(tmp_path.glob("run_day-*.log")))


def test_a_normal_exit_is_logged_and_sends_nothing(tmp_path, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(runlog, "_notify_crash", sent.append)

    def fine(argv=None):
        print("run_day dry run")
        return rd.NOT_SCHEDULED

    monkeypatch.setattr(rd, "main", fine)
    assert rd.cli([], log_dir=tmp_path) == rd.NOT_SCHEDULED
    text = read(next(tmp_path.glob("run_day-*.log")))
    assert "run_day dry run" in text and f"exits with code {rd.NOT_SCHEDULED}" in text
    assert sent == []


def test_the_crash_notification_uses_the_notifier(monkeypatch):
    posted, closed = [], []

    class Fake:
        def post(self, message, key=None):
            posted.append(message)

        def close(self, wait_s=None):
            closed.append(True)

    monkeypatch.setattr(runlog, "notifier_from_env", lambda: (Fake(), "on"))
    monkeypatch.setenv("NTFY_TOPIC", "x" * 24)  # no .env read
    runlog.crashed(None, RuntimeError("boom"))
    assert posted[0].title == "run_day: MANUAL ACTION NEEDED" and closed == [True]


def test_an_unhandled_thread_exception_is_logged_in_full(session):
    session.stderr = io.StringIO()  # the console run_day had before the log

    def work():
        raise ValueError("thread broke")

    t = threading.Thread(target=work, name="run-day-reconcile")
    t.start()
    t.join()
    runlog.stop(session, 0)
    text = read(session.path)
    assert "unhandled exception in thread run-day-reconcile" in text
    assert "in work" in text and "ValueError: thread broke" in text
    assert "ValueError: thread broke" in session.stderr.getvalue()  # the console too


def test_frames_are_module_names_not_paths():
    try:
        rd.Day.wait_until(None, None, None)  # type: ignore[arg-type]
    except Exception as exc:
        text = runlog.format_exception(exc)
    assert "pipeline.run_day" in text and "\\" not in text and "/" not in text.split(
        "Error")[0].split("Traceback")[1]


# ======================= native crashes: faulthandler =======================

CRASH = """
import ctypes, faulthandler, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from pipeline import runlog
if os.name == "nt":
    ctypes.windll.kernel32.SetErrorMode(0x0002)  # no crash dialog
s = runlog.start([], log_dir=Path(sys.argv[1]))
print("about to crash", flush=True)
import time; time.sleep(0.5)  # the writer has written the line
faulthandler._sigsegv()
"""


def test_a_native_crash_leaves_a_traceback_in_the_log(tmp_path):
    proc = subprocess.run([sys.executable, "-c", CRASH, str(tmp_path), str(ROOT)],
                          capture_output=True, text=True, timeout=60)
    assert "about to crash" in proc.stdout, proc.stderr  # it got as far as the crash
    assert proc.returncode != 0
    (log,) = tmp_path.glob("run_day-*.log")
    text = read(log)
    assert "about to crash" in text
    assert "Fatal Python error" in text or "fatal exception" in text
    assert "<module>" in text  # the crashing frame
    assert "exits with code" not in text  # no exit line: the process died


# ======================= review: exits, hooks, no console =======================

def test_help_exits_as_before_and_is_logged(tmp_path, monkeypatch, capsys):
    sent: list[str] = []
    monkeypatch.setattr(runlog, "_notify_crash", sent.append)
    with pytest.raises(SystemExit) as exc:
        rd.cli(["--help"], log_dir=tmp_path)
    assert exc.value.code == 0 and sent == []
    assert "usage: python -m pipeline.run_day" in capsys.readouterr().out
    text = read(next(tmp_path.glob("run_day-*.log")))
    assert "usage: python -m pipeline.run_day" in text and "exits with code 0" in text


def test_an_interrupt_before_the_day_is_logged_not_notified(tmp_path, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(runlog, "_notify_crash", sent.append)

    def interrupted(argv=None):
        raise KeyboardInterrupt

    monkeypatch.setattr(rd, "main", interrupted)
    with pytest.raises(KeyboardInterrupt):
        rd.cli([], log_dir=tmp_path)
    assert sent == []
    assert "exits with code interrupted" in read(next(tmp_path.glob("run_day-*.log")))


def test_the_thread_hook_ignores_system_exit(session):
    session.stderr = io.StringIO()
    t = threading.Thread(target=sys.exit, name="quiet")
    t.start()
    t.join()
    runlog.stop(session, 0)
    assert "quiet" not in read(session.path) and session.stderr.getvalue() == ""


def test_the_console_gets_pythons_thread_header(session):
    session.stderr = io.StringIO()
    t = threading.Thread(target=lambda: 1 / 0, name="worker-x")
    t.start()
    t.join()
    assert session.stderr.getvalue().startswith("Exception in thread worker-x:")


def test_a_tee_without_a_console_still_logs(tmp_path):
    f = open(tmp_path / "x.log", "a", encoding="utf-8")  # noqa: SIM115
    log = runlog.DayLog(f, env={})
    tee = runlog.Tee(None, log)
    assert tee.write("headless\n") == len("headless\n")
    tee.flush()
    log.close()
    assert "headless" in read(tmp_path / "x.log")


def test_a_writer_that_cannot_start_turns_the_log_off(tmp_path, monkeypatch, capsys):
    def no_thread(*a, **k):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(runlog, "DayLog", no_thread)
    before = sys.stdout
    assert runlog.start([], log_dir=tmp_path, now=fixed_now) is None
    assert sys.stdout is before
    assert "writer cannot start" in capsys.readouterr().err


def test_an_exception_whose_text_fails_still_notifies():
    class Bad(Exception):
        def __str__(self):
            raise ValueError("no text")

    sent: list[str] = []
    runlog.crashed(None, Bad(), notify=sent.append)
    assert len(sent) == 1 and "Bad" in sent[0]


def test_library_frames_are_named_after_site_packages():
    name = runlog._module_name(str(ROOT / ".venv" / "Lib" / "site-packages" / "anthropic"
                                   / "_client.py"))
    assert name == "anthropic._client"
    assert runlog._module_name(str(ROOT / "pipeline" / "run_day.py")) == "pipeline.run_day"
