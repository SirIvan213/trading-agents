"""run_day's daily log file: its console output, native crashes and unhandled exceptions.

On 2026-12-09 run_day's console window closed mid-day and its output went with it. From now
on `python -m pipeline.run_day` also writes what it prints to

    journal/logs/run_day-YYYY-MM-DD.log     (the New York date the run started)

  - every line written to stdout or stderr, stamped with its New York time, after the same
    scrub() the phone notifications use (pipeline/notify.py: no secret environment values,
    URLs, file paths, email addresses, account or order ids, long digit runs). A line is cut
    to LINE_LIMIT characters before the patterns run;
  - a "started" line (pid, arguments) and an "exits with code N" line. A log that stops
    without its exit line means the process was killed from outside (Task Scheduler, a
    closed console, TerminateProcess), which no handler can catch;
  - a native crash: Python's faulthandler writes the traceback of every thread straight into
    the file. The interpreter writes those lines itself at the crash, so they are not
    scrubbed: they hold file paths, line numbers and function names, never a value;
  - an unhandled exception: its full traceback (frames as module names, not paths), then a
    phone notification (MANUAL ACTION NEEDED) before the process exits. An unhandled
    exception in a thread is logged in full too.
Files older than KEEP_DAYS days are deleted when run_day starts.

Why it never delays or changes a decision:
  - nothing on the trading path reads the log or this module. Only run_day's command line
    (pipeline.run_day.cli) starts it; tests/test_runlog.py checks that no other module
    imports it;
  - the console streams are wrapped by Tee: it writes to the real stream first, exactly as
    before, and returns that stream's result. Then it puts the text on a bounded queue with
    put_nowait. It never blocks and never raises: a full queue drops the text (the log
    notes how much), a broken log is ignored;
  - one daemon thread scrubs and writes. A slow or failing disk only slows that thread;
  - the one exception is faulthandler: at a fatal error it writes every thread's stack from
    the failing thread, directly to the file. On Windows it also does so for a handled
    native exception with the error bit set (an access violation a library catches, say).
    Nothing in run_day is known to raise one; it would cost one write of a few lines;
  - a log that cannot be opened turns the log off with one line on stderr. run_day runs as
    before.
"""
from __future__ import annotations

import faulthandler
import os
import queue
import re
import sys
import threading
import time
import traceback
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO
from zoneinfo import ZoneInfo

from pipeline.notify import MANUAL_ACTION, alert_message, notifier_from_env, scrub

NY = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "journal" / "logs"
PREFIX = "run_day-"
KEEP_DAYS = 14
QUEUE_MAX = 10_000  # pieces of text waiting for the writer; more are dropped, never waited on
LINE_LIMIT = 4000  # characters of one line kept (scrub's patterns run on at most this)
CLOSE_WAIT_S = 2.0  # at the exit, the longest wait for the writer to finish
_NAME = re.compile(r"^run_day-(\d{4}-\d{2}-\d{2})\.log$")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")  # the bell, \r and the like; not \t


def log_path(day: date, log_dir: Path = LOG_DIR) -> Path:
    return log_dir / f"{PREFIX}{day.isoformat()}.log"


def prune(log_dir: Path, today: date, keep_days: int = KEEP_DAYS) -> list[Path]:
    """Delete run_day logs dated keep_days or more days before `today` (so today and the
    keep_days - 1 days before it stay). Other files are never touched. Never raises."""
    removed: list[Path] = []
    oldest = today - timedelta(days=keep_days - 1)
    try:
        names = list(log_dir.iterdir())
    except OSError:
        return removed
    for path in names:
        m = _NAME.match(path.name)
        if not m:
            continue
        try:
            if date.fromisoformat(m.group(1)) < oldest:
                path.unlink()
                removed.append(path)
        except (ValueError, OSError):
            continue
    return removed


class DayLog:
    """The log file and its writer thread. put() never blocks and never raises."""

    def __init__(self, file: TextIO, *, env: Mapping[str, str] | None = None,
                 stamp: Callable[[], float] = time.time, queue_max: int = QUEUE_MAX) -> None:
        self.file = file
        self._env = env
        self._stamp = stamp
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=queue_max)
        self._dropped = 0  # pieces dropped since the last note (read and set without a lock:
        # a race only miscounts the note)
        self._partial: tuple[float, str] | None = None  # a line not ended yet (writer only)
        self._closed = False
        self._worker = threading.Thread(target=self._run, daemon=True, name="run-day-log")
        self._worker.start()

    # ---- callers: any thread, never blocks, never raises ----------------------------------
    def put(self, text: str) -> None:
        try:
            if self._closed or not text:
                return
            self._queue.put_nowait((self._stamp(), str(text)))
        except queue.Full:
            self._dropped += 1
        except Exception:  # noqa: BLE001 - the log never reaches the caller
            pass

    def line(self, text: str) -> None:
        self.put(text if text.endswith("\n") else text + "\n")

    def close(self, wait_s: float = CLOSE_WAIT_S) -> None:
        """Stop taking text, wait at most wait_s for the writer, then close the file (the
        writer is then left behind if it is stuck: it is a daemon). Never raises."""
        try:
            self._closed = True
            try:
                self._queue.put(None, timeout=max(wait_s, 0.0))
            except queue.Full:
                pass
            self._worker.join(max(wait_s, 0.0))
            if not self._worker.is_alive():
                self.file.close()
        except Exception:  # noqa: BLE001
            pass

    # ---- the writer -----------------------------------------------------------------------
    def _run(self) -> None:
        while True:
            item = self._queue.get()
            batch = [item]
            while item is not None:  # drain what is waiting, then write it in one go
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                batch.append(item)
            try:
                self._write(batch)
            except Exception:  # noqa: BLE001 - a failed write loses those lines, nothing more
                pass
            if batch[-1] is None:
                return

    def _write(self, batch: list[Any]) -> None:
        out: list[str] = []
        if self._dropped:
            n, self._dropped = self._dropped, 0
            out.append(self._format(time.time(), f"[run_day log: {n} pieces of output were "
                                                 "dropped: the log writer fell behind]"))
        for item in batch:
            if item is None:  # closing: an unfinished line is written as it is
                if self._partial is not None:
                    out.append(self._format(*self._partial))
                    self._partial = None
                continue
            stamp, text = item
            if self._partial is not None:
                stamp, text = self._partial[0], self._partial[1] + text
                self._partial = None
            *lines, rest = text.split("\n")
            out.extend(self._format(stamp, line) for line in lines)
            if rest:
                self._partial = (stamp, rest)
        if out:
            self.file.write("".join(out))
            self.file.flush()

    def _format(self, stamp: float, line: str) -> str:
        clean = scrub(_CONTROL.sub("", line), self._env, limit=LINE_LIMIT)
        at = datetime.fromtimestamp(stamp, NY).strftime("%H:%M:%S.%f")[:-3]
        return f"{at} {clean}\n"


class Tee:
    """A console stream that also copies what it is given to the log. write() writes to the
    real stream first and returns its result, exactly as before; the copy never blocks or
    raises. Everything else is the real stream's."""

    def __init__(self, stream: TextIO | None, log: DayLog) -> None:
        self._stream = stream
        self._log = log

    def write(self, text: str) -> int:
        n = self._stream.write(text) if self._stream is not None else len(text)
        self._log.put(text)
        return n

    def writelines(self, lines: Any) -> None:
        for text in lines:
            self.write(text)

    def flush(self) -> None:
        if self._stream is not None:
            self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


# ------------------------------------------------------------------------------------------
# Tracebacks without paths
# ------------------------------------------------------------------------------------------

def _module_name(filename: str) -> str:
    """A frame's file as a dotted module name (pipeline.run_day, urllib.request), so a
    traceback stays readable after scrub() removes paths."""
    path = Path(filename)
    parts = list(path.parts)
    lowered = [p.lower() for p in parts]
    if "site-packages" in lowered:  # a library, also one in the repo's .venv
        parts = parts[len(lowered) - lowered[::-1].index("site-packages"):]
    else:
        try:
            parts = list(path.resolve().relative_to(ROOT).parts)
        except (ValueError, OSError):
            if "lib" in lowered:  # the standard library
                parts = parts[len(lowered) - lowered[::-1].index("lib"):]
            else:
                parts = parts[-1:]
    if parts and parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    return ".".join(p for p in parts if p) or "?"


def format_exception(exc: BaseException) -> str:
    """The full traceback of `exc` (with its causes), frames named by module, not path."""
    te = traceback.TracebackException.from_exception(exc, capture_locals=False)
    seen: set[int] = set()
    todo = [te]
    while todo:
        t = todo.pop()
        if id(t) in seen:
            continue
        seen.add(id(t))
        for frame in t.stack:
            frame.filename = _module_name(frame.filename)
        todo.extend(x for x in (t.__cause__, t.__context__) if x is not None)
        todo.extend(getattr(t, "exceptions", None) or ())
    return "".join(te.format())


# ------------------------------------------------------------------------------------------
# Start, crash, stop
# ------------------------------------------------------------------------------------------

class Session:
    """What start() installed, so stop() can undo it."""

    def __init__(self, log: DayLog, stdout: Any, stderr: Any, thread_hook: Any) -> None:
        self.log = log
        self.stdout, self.stderr = stdout, stderr
        self.thread_hook = thread_hook
        self.faulthandler_was_on = faulthandler.is_enabled()
        self.path: Path | None = None


def start(argv: list[str] | None = None, *, log_dir: Path = LOG_DIR,
          now: Callable[[], datetime] = lambda: datetime.now(NY)) -> Session | None:
    """Open today's log, delete old ones, copy stdout and stderr into it, point faulthandler
    at it and log unhandled thread exceptions. None (one line on stderr) when the log cannot
    be opened: run_day then runs exactly as without it. Never raises."""
    try:
        today = now().astimezone(NY).date()
        log_dir.mkdir(parents=True, exist_ok=True)
        prune(log_dir, today)
        path = log_path(today, log_dir)
        file = open(path, "a", encoding="utf-8", errors="replace")  # noqa: SIM115
    except Exception as exc:  # noqa: BLE001 - no log never stops run_day
        try:
            print(f"run_day log off: it cannot be opened ({type(exc).__name__})",
                  file=sys.stderr, flush=True)
        except Exception:  # noqa: BLE001
            pass
        return None
    try:
        log = DayLog(file)  # starts the writer thread
    except Exception as exc:  # noqa: BLE001 - no log never stops run_day
        try:
            file.close()
            print(f"run_day log off: its writer cannot start ({type(exc).__name__})",
                  file=sys.stderr, flush=True)
        except Exception:  # noqa: BLE001
            pass
        return None
    session = Session(log, sys.stdout, sys.stderr, threading.excepthook)
    session.path = path
    log.line(f"=== run_day started: pid {os.getpid()}, arguments {' '.join(argv or []) or '-'}")
    try:
        faulthandler.enable(file=file, all_threads=True)
    except Exception as exc:  # noqa: BLE001 - the copy of the console still works
        log.line(f"faulthandler is off ({type(exc).__name__})")
    sys.stdout = Tee(session.stdout, log)  # type: ignore[assignment]
    sys.stderr = Tee(session.stderr, log)  # type: ignore[assignment]

    def thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        try:
            name = args.thread.name if args.thread is not None else "?"
            log.line(f"unhandled exception in thread {name}:\n"
                     + format_exception(args.exc_value or args.exc_type()))
        except Exception:  # noqa: BLE001
            pass
        console = session.stderr
        if console is None:  # no console: the log has it
            return
        try:  # the console still gets Python's own report (not copied: logged above)
            name = args.thread.name if args.thread is not None else "?"
            print(f"Exception in thread {name}:", file=console, flush=True)
            traceback.print_exception(args.exc_type, args.exc_value, args.exc_traceback,
                                      file=console)
        except Exception:  # noqa: BLE001
            pass

    threading.excepthook = thread_hook
    return session


CRASH_TEXT = ("run_day crashed ({what}) and exited. It no longer watches the account and will "
              "not flatten at the flat-by. " + MANUAL_ACTION + ": check the account with python "
              "-m pipeline.flatten --check, then start run_day again. The traceback is in "
              "today's run_day log in journal/logs.")


def crashed(session: Session | None, exc: BaseException, *,
            notify: Callable[[str], None] | None = None) -> None:
    """An unhandled exception is ending run_day: its full traceback into the log, then a
    phone notification (MANUAL ACTION NEEDED). Never raises."""
    what = type(exc).__name__
    try:
        what = f"{what}: {exc}" if str(exc) else what
    except Exception:  # noqa: BLE001 - an exception whose text cannot be made
        pass
    try:
        if session is not None:
            session.log.line("=== unhandled exception: run_day exits\n" + format_exception(exc))
    except Exception:  # noqa: BLE001
        pass
    text = CRASH_TEXT.format(what=what)
    try:
        (notify or _notify_crash)(text)
    except Exception:  # noqa: BLE001 - the exit goes on
        pass


def _notify_crash(text: str) -> None:
    """Send `text` as an urgent alert through a notifier of its own (the day's may be
    closed by now), waiting at most notify.CLOSE_WAIT_S for it to go out."""
    if not os.environ.get("NTFY_TOPIC"):
        from pipeline.smoke_common import load_dotenv
        try:
            load_dotenv(ROOT / ".env")
        except ValueError:
            pass
    notifier, _line = notifier_from_env()
    notifier.post(alert_message(text))
    notifier.close()


def stop(session: Session | None, code: object) -> None:
    """The exit line; then faulthandler, the console streams and the thread hook are put
    back and the log is closed. Never raises."""
    if session is None:
        return
    try:
        session.log.line(f"=== run_day exits with code {code} (pid {os.getpid()})")
        if isinstance(sys.stdout, Tee):
            sys.stdout = session.stdout
        if isinstance(sys.stderr, Tee):
            sys.stderr = session.stderr
        threading.excepthook = session.thread_hook
        faulthandler.disable()
        if session.faulthandler_was_on:  # python -X faulthandler: back to stderr
            faulthandler.enable()
    except Exception:  # noqa: BLE001
        pass
    session.log.close()
