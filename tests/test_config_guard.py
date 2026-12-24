"""The guard of tests/config_guard.py (#288): tests see the example configs only."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import evals.costs as evals_costs
import pipeline.budget as budget
import pipeline.scan_replay as scan_replay
import pipeline.universe_check as universe_check
import tools.config as tc
from tests import config_guard as guard
from ui.api.paths import Paths


def test_default_paths_point_away_from_the_real_config_folder():
    assert tc.CONFIG_DIR == guard.EXAMPLE_CONFIG_DIR != guard.REAL_CONFIG_DIR
    run_day = guard.EXAMPLE_CONFIG_DIR / "run_day.json"
    assert budget.CONFIG_PATH == run_day
    assert scan_replay.CONFIG_PATH == run_day and universe_check.CONFIG_PATH == run_day
    assert Paths.default().config_dir == guard.EXAMPLE_CONFIG_DIR
    assert evals_costs.CONFIG_DIR == guard.EXAMPLE_CONFIG_DIR  # #334: the evals fee rates
    assert sorted(p.name for p in guard.EXAMPLE_CONFIG_DIR.iterdir()) == [
        "evals.example.json", "limits.example.json", "run_day.example.json"]


def test_no_project_module_still_holds_a_real_config_path():
    """A new module that copies CONFIG_DIR or CONFIG_PATH at import must join
    config_guard._REDIRECTS: the tripwire alone cannot see a mere exists() check."""
    real = {guard.REAL_CONFIG_DIR, *(guard.REAL_CONFIG_DIR / n for n in guard.LOCAL_NAMES)}
    roots = ("agents", "evals", "journal", "pipeline", "tools", "ui")
    held = [f"{name}.{attr}"
            for name, module in list(sys.modules.items())
            if name.split(".")[0] in roots and not name.startswith("ui.tests")
            for attr, value in list(vars(module).items())
            if isinstance(value, Path) and value in real]
    assert held == []


def test_the_default_loaders_see_the_example_limits_and_no_run_day_json():
    example = json.loads((guard.REAL_CONFIG_DIR / "limits.example.json")
                         .read_text(encoding="utf-8"))
    assert tc.load_limits() == tc.limits_from_dict(example)
    with pytest.raises(budget.RunDayConfigError):
        budget.load_run_day_config()  # as in CI: a test that needs one writes its own


@pytest.mark.parametrize("name", guard.LOCAL_NAMES)
def test_opening_a_real_local_config_is_refused_and_recorded(name):
    path = guard.REAL_CONFIG_DIR / name
    before = path.exists()
    with pytest.raises(RuntimeError, match="#288"):
        path.read_text(encoding="utf-8")
    with pytest.raises(RuntimeError, match="#288"):
        open(path, "r+b")  # opening for writing is refused too; r+ never creates a file
    assert path.exists() == before
    assert guard.violations == [str(path), str(path)]
    guard.violations.clear()  # these two were on purpose


def test_a_swallowed_read_is_still_recorded():
    try:
        tc.load_limits(guard.REAL_CONFIG_DIR / "limits.json")
    except Exception:  # noqa: BLE001 - as load_checked_limits does
        pass
    assert len(guard.violations) == 1  # the fixture would fail the test on this
    guard.violations.clear()


def test_the_example_files_and_temp_configs_stay_readable(tmp_path):
    (guard.REAL_CONFIG_DIR / "limits.example.json").read_text(encoding="utf-8")
    own = tmp_path / "limits.json"
    own.write_text("{}", encoding="utf-8")
    assert own.read_text(encoding="utf-8") == "{}" and guard.violations == []
