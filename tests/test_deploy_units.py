"""deploy/ (#298 PR 7): the systemd unit templates and the ta- commands for the Linux server.

Static checks on the files Ivan installs by hand (a Claude Code session never installs,
enables or starts them, CLAUDE.md rule 6), plus ta-stop and ta-resume run on a temporary tree.
No network, no systemd, no broker."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

import pipeline.flatten as fl
import pipeline.run_day as rd

ROOT = Path(__file__).resolve().parent.parent
UNITS = ROOT / "deploy" / "systemd"
BIN = ROOT / "deploy" / "bin"
PY = "%h/trading-agents/.venv/bin/python"
MODULES = {"pipeline.run_day", "pipeline.flatten", "pipeline.watchdog", "ui.api"}
COMMANDS = ("ta-status", "ta-stop", "ta-resume", "ta-flatten-now")


def parse(path: Path) -> dict[str, dict[str, list[str]]]:
    """A systemd unit file: {section: {key: [values in order]}} (a key may repeat)."""
    sections: dict[str, dict[str, list[str]]] = {}
    current = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], {})
            continue
        assert current is not None, f"{path.name}: a key before any section: {line}"
        key, sep, value = line.partition("=")
        assert sep, f"{path.name}: not key=value: {line}"
        current.setdefault(key.strip(), []).append(value.strip())
    return sections


def one(unit: dict, section: str, key: str) -> str:
    values = unit[section][key]
    assert len(values) == 1, (section, key, values)
    return values[0]


def units(suffix: str) -> list[Path]:
    found = sorted(p for p in UNITS.iterdir() if p.name.endswith(suffix))
    assert found
    return found


def test_the_expected_units_are_there():
    assert {p.name for p in UNITS.iterdir()} == {
        "ta-run-day.service", "ta-run-day.timer",
        "ta-run-day-deadline.service", "ta-run-day-deadline.timer",
        "ta-flatten-backstop.service", "ta-flatten-backstop.timer",
        "ta-watchdog.service", "ta-watchdog.timer",
        "ta-alert@.service", "ta-ui.service"}


PYTHON_SERVICES = [p for p in units(".service") if p.name != "ta-run-day-deadline.service"]


@pytest.mark.parametrize("path", PYTHON_SERVICES, ids=lambda p: p.name)
def test_every_service_runs_the_project_venv_in_the_repo_with_no_console(path):
    unit = parse(path)
    service = unit["Service"]
    assert one(unit, "Service", "WorkingDirectory") == "%h/trading-agents"
    exe, dash_m, module, *args = one(unit, "Service", "ExecStart").split()
    assert (exe, dash_m) == (PY, "-m") and module in MODULES
    assert one(unit, "Service", "StandardInput") == "null"
    assert "PYTHONUNBUFFERED=1" in service["Environment"]
    assert "--live" not in args  # paper only (rule 1)


@pytest.mark.parametrize("path", sorted(UNITS.iterdir()), ids=lambda p: p.name)
def test_no_secret_ever_goes_in_a_unit_file(path):
    unit = parse(path)
    service = unit.get("Service", {})
    assert "EnvironmentFile" not in service  # secrets stay in .env, chmod 600 (rule 4)
    for value in service.get("Environment", []):
        name = value.partition("=")[0].upper()
        assert not any(word in name for word in ("KEY", "SECRET", "TOKEN", "TOPIC", "URL"))
    text = path.read_text(encoding="utf-8")
    assert "hc-ping.com" not in text and "ntfy.sh/" not in text


def test_run_day_restarts_only_on_a_crash_at_most_3_starts_in_2_hours():
    unit = parse(UNITS / "ta-run-day.service")
    assert one(unit, "Service", "ExecStart") == (
        f"{PY} -m pipeline.run_day --scheduled --send")
    assert one(unit, "Service", "Restart") == "on-failure"
    assert one(unit, "Service", "RestartSec") == "60"
    assert one(unit, "Unit", "StartLimitIntervalSec") == "2h"
    assert one(unit, "Unit", "StartLimitBurst") == "3"
    prevent = {int(v) for v in one(unit, "Service", "RestartPreventExitStatus").split()}
    # refused, dry run, another run_day, held: never restarted. 6 is STOPPED (#298 PR 1).
    assert {rd.REFUSED, rd.NOT_SCHEDULED, rd.ALREADY_RUNNING, rd.HELD, 6} == prevent
    assert {rd.REFUSED, rd.NOT_SCHEDULED, rd.ALREADY_RUNNING, rd.HELD} == {2, 3, 4, 5}
    assert rd.OK not in prevent


def test_run_day_stops_through_its_ctrl_c_path_and_a_stop_is_not_a_failure():
    unit = parse(UNITS / "ta-run-day.service")
    assert one(unit, "Service", "KillSignal") == "SIGTERM"  # run_day's stop path (PR 1)
    assert one(unit, "Service", "TimeoutStopSec") == "120"
    assert one(unit, "Service", "SuccessExitStatus") == "6"
    assert one(unit, "Unit", "OnFailure") == "ta-alert@%n.service"


def test_run_day_has_no_runtime_cap_counted_from_its_start():
    """RuntimeMaxSec counts from each start: a catch-up start at 06:00 (Persistent=true) would
    be stopped at 13:00, before the flat-by. The stop is on the wall clock instead."""
    assert "RuntimeMaxSec" not in parse(UNITS / "ta-run-day.service")["Service"]
    assert one(parse(UNITS / "ta-run-day.timer"), "Timer", "Persistent") == "true"


def test_the_deadline_stops_run_day_at_1625_like_a_manual_stop():
    unit = parse(UNITS / "ta-run-day-deadline.service")
    assert one(unit, "Unit", "Conflicts") == "ta-run-day.service"  # a stop job: no restart
    assert one(unit, "Service", "ExecStart") == "/bin/true"  # it starts nothing else
    assert one(unit, "Service", "Type") == "oneshot"
    assert "RemainAfterExit" not in unit["Service"]  # inactive again at once
    assert "OnFailure" not in unit["Unit"] and "Install" not in unit
    timer = parse(UNITS / "ta-run-day-deadline.timer")
    assert "Persistent" not in timer["Timer"]  # a late boot: run_day ends its own day


def test_run_day_starts_only_from_its_timer_or_by_hand_never_at_boot():
    """No [Install]: the service cannot be enabled on its own. Only its timer is."""
    assert "Install" not in parse(UNITS / "ta-run-day.service")
    assert "Install" not in parse(UNITS / "ta-flatten-backstop.service")
    assert "Install" not in parse(UNITS / "ta-watchdog.service")
    assert "Install" not in parse(UNITS / "ta-alert@.service")


def test_the_backstop_runs_now_if_past_flat_by_and_treats_the_no_ops_as_success():
    unit = parse(UNITS / "ta-flatten-backstop.service")
    assert one(unit, "Service", "ExecStart") == (
        f"{PY} -m pipeline.flatten --now --if-past-flat-by")
    assert one(unit, "Service", "Type") == "oneshot"
    success = {int(v) for v in one(unit, "Service", "SuccessExitStatus").split()}
    # run_day watching, market closed, and 6 = the flat-by has not passed yet (#298 PR 4)
    assert success == {fl.LOCK_REFUSED, fl.MARKET_CLOSED, 6}
    assert fl.NOT_FLAT not in success  # not flat fails the unit: an alert
    assert one(unit, "Unit", "OnFailure") == "ta-alert@%n.service"


def test_the_alert_unit_sends_the_failed_units_name_and_never_loops():
    unit = parse(UNITS / "ta-alert@.service")
    assert one(unit, "Service", "ExecStart") == f"{PY} -m pipeline.watchdog --unit-failed %i"
    assert "OnFailure" not in unit["Unit"]


def test_the_watchdog_is_one_check():
    unit = parse(UNITS / "ta-watchdog.service")
    assert one(unit, "Service", "ExecStart") == f"{PY} -m pipeline.watchdog"
    assert one(unit, "Service", "Type") == "oneshot"


def test_the_ui_is_capped_in_memory():
    unit = parse(UNITS / "ta-ui.service")
    assert one(unit, "Service", "ExecStart") == f"{PY} -m ui.api"  # 127.0.0.1 only, no host
    assert one(unit, "Service", "MemoryMax")


EXPECTED_CALENDARS = {
    "ta-run-day.timer": ["Mon..Fri 09:25 America/New_York"],
    "ta-flatten-backstop.timer": ["Mon..Fri 12:57 America/New_York",
                                  "Mon..Fri 15:57 America/New_York"],
    "ta-watchdog.timer": ["Mon..Fri *-*-* 09..16:00/2:00 America/New_York"],
    "ta-run-day-deadline.timer": ["Mon..Fri 16:25 America/New_York"],
}


@pytest.mark.parametrize("path", units(".timer"), ids=lambda p: p.name)
def test_every_timer_is_in_new_york_time_and_starts_its_own_unit(path):
    unit = parse(path)
    assert unit["Timer"]["OnCalendar"] == EXPECTED_CALENDARS[path.name]
    target = one(unit, "Timer", "Unit")
    assert target == path.name.replace(".timer", ".service")
    assert (UNITS / target).is_file()
    assert one(unit, "Install", "WantedBy") == "timers.target"


def test_the_backstop_runs_after_the_default_flat_by():
    """The 15:57 run must come after config/limits.json's flat_by (15:55 by default, #307)."""
    from tools.config import load_limits

    flat_by = load_limits(ROOT / "config" / "limits.example.json").flat_by
    assert flat_by.strftime("%H:%M") < "15:57"


def test_every_on_failure_target_exists():
    for path in sorted(UNITS.iterdir()):
        for target in parse(path).get("Unit", {}).get("OnFailure", []):
            assert target == "ta-alert@%n.service"
            assert (UNITS / "ta-alert@.service").is_file()


# ---------------------------------------------------------------------------- deploy/bin


@pytest.mark.parametrize("name", COMMANDS)
def test_every_command_is_bash_with_lf_endings(name):
    raw = (BIN / name).read_bytes()
    assert raw.startswith(b"#!/usr/bin/env bash\n")
    assert b"\r" not in raw  # .gitattributes keeps deploy/ LF on a Windows checkout


def code(name: str) -> str:
    """A command's lines without its comments (the comments may name what it never runs)."""
    lines = (BIN / name).read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


@pytest.mark.parametrize("name", COMMANDS)
def test_no_command_starts_run_day_or_changes_a_unit(name):
    """Starting, enabling or resetting run_day is Ivan's alone (rule 6); --live never."""
    text = code(name)
    assert "pipeline.run_day" not in text and "--live" not in text
    for verb in ("start", "restart", "enable", "reset-failed", "daemon-reload", "kill"):
        assert f"systemctl --user {verb}" not in text


def test_only_ta_flatten_now_stops_run_day_and_it_asks_first():
    for name in COMMANDS:
        text = code(name)
        assert ("systemctl --user stop" in text) == (name == "ta-flatten-now")
        assert ("pipeline.flatten --now" in text) == (name == "ta-flatten-now")
    text = code("ta-flatten-now")
    assert text.index("read -r -p") < text.index("ta-stop\"") < text.index("systemctl --user stop")


BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None or os.name == "nt",
                                reason="runs the scripts under a POSIX bash")


def test_every_systemctl_call_names_a_known_verb_first():
    """`systemctl --user --failed 'ta-*'` reads 'ta-*' as a verb and lists nothing."""
    import re

    verbs = {"stop", "is-active", "list-units", "list-timers"}
    for name in COMMANDS:
        for call in re.findall(r"systemctl --user ([^\n]*)", code(name)):
            first = next(w for w in call.split() if not w.startswith("--"))
            assert first in verbs, (name, call)


@needs_bash
@pytest.mark.parametrize("name", COMMANDS)
def test_every_command_parses(name):
    subprocess.run([BASH, "-n", str(BIN / name)], check=True, timeout=30)


@pytest.fixture
def tree(tmp_path):
    """A copy of deploy/bin in an empty project tree: the scripts find it from their path."""
    (tmp_path / "config").mkdir()
    shutil.copytree(BIN, tmp_path / "deploy" / "bin")
    return tmp_path


def sh(tree: Path, name: str, *args: str, path: str | None = None,
       stdin: str | None = None, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run([BASH, str(tree / "deploy" / "bin" / name), *args], input=stdin,
                          capture_output=True, text=True, timeout=30,
                          env={"PATH": path or os.environ.get("PATH", ""), **env})


FAKE = """#!/usr/bin/env bash
echo "$(basename "$0") $*" >> "$FAKE_LOG"
exit "${FAKE_RC:-0}"
"""


@pytest.fixture
def fakes(tree):
    """A fake systemctl first on PATH and a fake .venv/bin/python: both log their calls."""
    fake_bin = tree / "fakebin"
    fake_bin.mkdir()
    venv = tree / ".venv" / "bin"
    venv.mkdir(parents=True)
    for exe in (fake_bin / "systemctl", venv / "python"):
        exe.write_text(FAKE, encoding="utf-8", newline="\n")
        exe.chmod(0o755)
    log = tree / "calls.log"
    return f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}", log


def calls(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


@needs_bash
def test_ta_stop_sets_stop_and_ta_resume_removes_it(tree):
    stop = tree / "config" / "STOP"
    r = sh(tree, "ta-stop")
    assert r.returncode == 0 and stop.is_file()
    assert "no new entries" in r.stdout
    assert sh(tree, "ta-stop").returncode == 0 and stop.is_file()  # idempotent
    r = sh(tree, "ta-resume")
    assert r.returncode == 0 and not stop.exists()
    assert "STOP removed" in r.stdout
    r = sh(tree, "ta-resume")
    assert r.returncode == 0 and "STOP was not set" in r.stdout


@needs_bash
def test_ta_resume_removes_an_empty_folder_and_refuses_a_full_one(tree):
    stop = tree / "config" / "STOP"
    stop.mkdir()
    assert sh(tree, "ta-resume").returncode == 0 and not stop.exists()
    stop.mkdir()
    (stop / "x").write_text("x")
    r = sh(tree, "ta-resume")
    assert r.returncode == 1 and stop.exists()
    assert "remove it by hand" in r.stderr


@needs_bash
def test_ta_resume_removes_a_dangling_link(tree):
    stop = tree / "config" / "STOP"
    stop.symlink_to(tree / "nowhere")
    assert sh(tree, "ta-resume").returncode == 0
    assert not stop.is_symlink()


@needs_bash
def test_ta_flatten_now_does_nothing_without_a_yes(tree):
    r = subprocess.run([BASH, str(tree / "deploy" / "bin" / "ta-flatten-now")], input="n\n",
                       capture_output=True, text=True, timeout=30,
                       env={"PATH": os.environ.get("PATH", "")})
    assert r.returncode == 0 and "Nothing was done" in r.stdout
    assert not (tree / "config" / "STOP").exists()


@needs_bash
@pytest.mark.parametrize("rc, says", [
    ("0", "Flat: no position"), ("1", "NOT FLAT"), ("2", "Refused (config"),
    ("4", "still running and watching"), ("5", "market is closed")])
def test_ta_flatten_now_stops_then_flattens_and_says_what_the_exit_means(fakes, tree, rc, says):
    path, log = fakes
    r = sh(tree, "ta-flatten-now", "--yes", path=path, FAKE_LOG=str(log), FAKE_RC=rc)
    assert r.returncode == int(rc)
    assert (tree / "config" / "STOP").is_file()  # 1. STOP first
    assert calls(log) == ["systemctl --user stop ta-run-day.service",  # 2. then the stop
                          "python -m pipeline.flatten --now"]  # 3. then the flatten
    assert says in r.stdout and "STOP stays set" in r.stdout


@needs_bash
def test_ta_flatten_now_with_no_answer_on_stdin_does_nothing(fakes, tree):
    path, log = fakes
    r = sh(tree, "ta-flatten-now", path=path, stdin="", FAKE_LOG=str(log))
    assert r.returncode == 0 and "Nothing was done" in r.stdout
    assert calls(log) == [] and not (tree / "config" / "STOP").exists()


PASS_THROUGH = """#!/usr/bin/env bash
# The inline heartbeat reader (-I -) runs on the real python; any -m module is only logged, so
# ta-status's flatten --check never reaches a broker from a test.
if [ "$1" = "-m" ]; then echo "python $*" >> "$FAKE_LOG"; exit 0; fi
exec "$REAL_PYTHON" "$@"
"""


def status(fakes, tree, heartbeat: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    path, log = fakes
    python = tree / ".venv" / "bin" / "python"
    python.write_text(PASS_THROUGH, encoding="utf-8", newline="\n")
    state = tree / "journal" / "state"
    state.mkdir(parents=True)
    (state / "run_day.heartbeat.json").write_text(heartbeat, encoding="utf-8")
    real = shutil.which("python3") or shutil.which("python")
    if real is None:
        pytest.skip("no python on PATH for ta-status's heartbeat reader")
    r = sh(tree, "ta-status", path=path, FAKE_LOG=str(log), REAL_PYTHON=real)
    return r, calls(log)


@needs_bash
def test_ta_status_reads_the_heartbeat_and_changes_nothing(fakes, tree):
    r, made = status(fakes, tree,
                     '{"at": "2026-12-08T10:00:00-05:00", "phase": "cycle scan", "pid": 42}')
    assert "phase: cycle scan" in r.stdout and "pid: 42" in r.stdout
    assert "STOP\nnot set" in r.stdout
    assert "python -m pipeline.flatten --check" in made  # read only
    assert "python -m pipeline.check_anthropic" in made  # free: one model-list request
    assert [c for c in made if c.startswith("python -m")] == [
        "python -m pipeline.flatten --check", "python -m pipeline.check_anthropic"]
    for call in made:
        words = call.split()
        if words[0] == "systemctl":
            verb = next(w for w in words[1:] if not w.startswith("--"))
            assert verb in {"is-active", "list-units", "list-timers"}, call
    assert not (tree / "config" / "STOP").exists()


@needs_bash
def test_ta_status_survives_a_heartbeat_with_no_time_zone(fakes, tree):
    r, _ = status(fakes, tree, '{"at": "2026-12-08T10:00:00"}')
    assert "cannot be read (TypeError)" in r.stdout and "Traceback" not in r.stderr
