"""The guard of tests/config_guard.py (#288): tests see the example configs only."""
from __future__ import annotations

import json

import pytest

import pipeline.budget as budget
import pipeline.scan_replay as scan_replay
import pipeline.universe_check as universe_check
import tools.config as tc
from tests import config_guard as guard


def test_default_paths_point_away_from_the_real_config_folder():
    assert tc.CONFIG_DIR == guard.EXAMPLE_CONFIG_DIR != guard.REAL_CONFIG_DIR
    run_day = guard.EXAMPLE_CONFIG_DIR / "run_day.json"
    assert budget.CONFIG_PATH == run_day
    assert scan_replay.CONFIG_PATH == run_day and universe_check.CONFIG_PATH == run_day
    assert sorted(p.name for p in guard.EXAMPLE_CONFIG_DIR.iterdir()) == [
        "limits.example.json", "run_day.example.json"]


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
        open(path, "a", encoding="utf-8")  # a write is refused too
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
