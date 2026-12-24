"""No test may read (or write) this machine's config/limits.json, config/run_day.json or
config/evals.json (#288; evals.json: #334).

These files are git-ignored and exist only on a developer's PC, so a test that reads them can
pass there and fail in CI, or change its meaning with a local edit (approval_mode,
trading_enabled). Two layers, imported by tests/conftest.py and ui/tests/conftest.py:

  - redirect: every default config path points at a temporary folder holding ONLY copies of the
    example files, so load_limits() reads the example limits and load_run_day_config()
    finds no run_day.json, as in CI. A test that needs another config writes its own;
  - the emergency STOP file (config/STOP, #298 PR 2) is a fresh temporary path per test;
  - tripwire: opening one of the real files raises, and the test fails at teardown even
    when the code under test swallowed the error. It covers opens through Python (not another
    process, and not a raw Win32 CreateFileW such as ui/api/readers/shared_open.py, whose
    paths the redirect covers). It compares absolute paths, not resolved ones, so a symlink or
    a short name would get past it: it is the second layer, behind the redirect.
"""
from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

import evals.costs  # noqa: F401 - loaded first, so it is always redirected (#334)
import pipeline.budget  # noqa: F401 - likewise
import tools.config  # noqa: F401 - likewise

REAL_CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
LOCAL_NAMES = ("limits.json", "run_day.json", "evals.json")
_FORBIDDEN = frozenset(os.path.normcase(str(REAL_CONFIG_DIR / n)) for n in LOCAL_NAMES)

EXAMPLE_CONFIG_DIR = Path(tempfile.mkdtemp(prefix="trading-agents-test-config-"))
atexit.register(shutil.rmtree, EXAMPLE_CONFIG_DIR, ignore_errors=True)
for _name in ("limits.example.json", "run_day.example.json", "evals.example.json"):
    shutil.copyfile(REAL_CONFIG_DIR / _name, EXAMPLE_CONFIG_DIR / _name)

# Every module-level name that holds a default config location. Some are imported by value
# (`from pipeline.budget import CONFIG_PATH`), so each module is patched where it keeps one.
_REDIRECTS = (
    ("tools.config", "CONFIG_DIR", EXAMPLE_CONFIG_DIR),
    ("pipeline.budget", "CONFIG_DIR", EXAMPLE_CONFIG_DIR),
    ("pipeline.budget", "CONFIG_PATH", EXAMPLE_CONFIG_DIR / "run_day.json"),
    ("pipeline.scan_replay", "CONFIG_PATH", EXAMPLE_CONFIG_DIR / "run_day.json"),
    ("pipeline.universe_check", "CONFIG_PATH", EXAMPLE_CONFIG_DIR / "run_day.json"),
    ("ui.api.paths", "CONFIG_DIR", EXAMPLE_CONFIG_DIR),
    ("evals.costs", "CONFIG_DIR", EXAMPLE_CONFIG_DIR),
    ("evals.source", "CONFIG_DIR", EXAMPLE_CONFIG_DIR),  # its write guard
)

violations: list[str] = []


def _tripwire(event: str, args: tuple) -> None:
    if event != "open" or not args or not isinstance(args[0], str | bytes | os.PathLike):
        return
    path = os.fsdecode(args[0])
    if not path.lower().endswith(LOCAL_NAMES):  # cheap: almost every open ends here
        return
    if os.path.normcase(os.path.abspath(path)) in _FORBIDDEN:
        violations.append(path)
        raise RuntimeError(f"a test opened the local config {path} (#288)")


sys.addaudithook(_tripwire)  # at import, so module-level reads during collection count too


@pytest.fixture(autouse=True)
def _example_configs_only(monkeypatch, tmp_path_factory):
    # not yet imported modules take the patched value from tools.config / pipeline.budget
    for module, name, value in _REDIRECTS:
        if module in sys.modules:
            monkeypatch.setattr(sys.modules[module], name, value)
    # #298 PR 2: the emergency STOP file, a fresh path per test (a test that wants it set
    # creates tools.config.STOP_FILE), so a config/STOP in the working copy never counts
    monkeypatch.setattr(tools.config, "STOP_FILE", tmp_path_factory.mktemp("stop") / "STOP")
    yield
    if violations:
        seen = sorted(set(violations))
        violations.clear()
        pytest.fail(f"opened the local config, which tests must never read (#288): {seen}")
