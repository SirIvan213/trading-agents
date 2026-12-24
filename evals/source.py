"""Reading a journal COPY and its decision records, and writing reports (#334). Read only.

The journal is read as plain text: no lock is taken, nothing is appended, and a copy taken
while run_day was writing may end in a cut-off line, which is left out with a note. The live
journal under this repo's journal/ is refused: Phase 6 scores a copy (Ivan keeps one outside
the repo), so a report can never hold up, or be confused with, a trading write. No output is
ever written under journal/.
"""
from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
LIVE_JOURNAL_DIR = REPO / "journal"
CONFIG_DIR = REPO / "config"
LOCK_SUFFIX = ".lock"  # journal.log.Journal.lock_path: <journal file>.lock beside a live one
_INPUTS: set[Path] = set()  # what load() read: a report never overwrites its own input


class EvalsError(ValueError):
    """An input the evals tools cannot use: say what, never guess."""


def _inside(path: Path, folder: Path) -> bool:
    """`path` is `folder` or under it. Fails closed: a path that cannot be resolved counts
    as inside, so it is refused."""
    try:
        return Path(path).resolve().is_relative_to(folder.resolve())
    except (OSError, RuntimeError, ValueError):
        return True


def check_copy(path: Path) -> Path:
    """`path` unless it is a live journal: under this repo's journal/, or a journal file
    with its lock file beside it (journal/ of another checkout). Pass a copy."""
    path = Path(path)
    if _inside(path, LIVE_JOURNAL_DIR) or path.with_name(path.name + LOCK_SUFFIX).exists():
        raise EvalsError("refused: that looks like a live journal (under the repo's journal/ "
                         "folder, or with a journal lock file beside it). Pass a COPY of the "
                         "journal (for example in C:\\Users\\<you>\\ta-data)")
    return path


def check_output(path: Path) -> Path:
    """`path` unless it lies under this repo's journal/ or config/, or is (or is under) an
    input this run read: evals never writes there."""
    if _inside(path, LIVE_JOURNAL_DIR) or _inside(path, CONFIG_DIR):
        raise EvalsError("refused: evals never writes under the repo's journal/ or config/ "
                         "folders")
    if any(_inside(path, read) for read in _INPUTS):
        raise EvalsError("refused: that would overwrite an input of this run (the journal "
                         "copy or its records)")
    return Path(path)


def write_text(path: Path, text: str) -> None:
    path = check_output(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def read_entries(path: Path) -> tuple[list[dict], list[str]]:
    """The journal copy's entries, oldest first, and notes. Raises EvalsError for a missing
    file or a malformed line other than a cut-off last one."""
    path = check_copy(path)
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise EvalsError(f"no journal copy at {path}") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise EvalsError(f"the journal copy cannot be read ({type(exc).__name__})") from None
    lines = text.split("\n")
    last = max((n for n, line in enumerate(lines) if line.strip()), default=-1)
    entries: list[dict] = []
    notes: list[str] = []
    for n, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            if n == last and not text.endswith("\n"):
                notes.append(f"journal line {n + 1} is cut off (the copy was taken mid-write): "
                             "left out")
                continue
            raise EvalsError(f"journal line {n + 1} is not JSON") from None
        if not isinstance(obj, dict):
            raise EvalsError(f"journal line {n + 1} is not a JSON object")
        entries.append(obj)
    return entries, notes


def read_records(folder: Path | None) -> tuple[dict[str, dict], list[str]]:
    """The decision records under `folder` (<date>/<run_id>.json), by run id, and notes. A
    missing folder or an unreadable record is a note, never an error: records only add
    context."""
    if folder is None:
        return {}, []
    folder = check_copy(folder)
    if not folder.is_dir():
        return {}, [f"no records folder at {folder}: setup, labels and tokens are empty"]
    records: dict[str, dict] = {}
    notes: list[str] = []
    for f in sorted(folder.glob("*/*.json")):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            notes.append(f"record {f.parent.name}/{f.name} cannot be read "
                         f"({type(exc).__name__}): left out")
            continue
        run_id = rec.get("run_id") if isinstance(rec, dict) else None
        if not isinstance(run_id, str) or not run_id:
            notes.append(f"record {f.parent.name}/{f.name} has no run_id: left out")
        elif run_id in records:
            notes.append(f"record {run_id} appears twice: the first is used")
        else:
            records[run_id] = rec
    return records, notes


@dataclass
class Source:
    """One journal copy and its records, read once."""

    entries: list[dict]
    records: dict[str, dict]
    notes: list[str] = field(default_factory=list)


def load(journal: Path, records: Path | None = None) -> Source:
    """The journal copy at `journal` and its records (default: `records` next to it, as
    run_day lays them out)."""
    entries, notes = read_entries(Path(journal))
    folder = Path(records) if records is not None else Path(journal).parent / "records"
    recs, more = read_records(folder)
    _INPUTS.update({Path(journal), folder})
    return Source(entries, recs, notes + more)


# ---- values ---------------------------------------------------------------------------

def dec(value: object) -> Decimal | None:
    """A finite Decimal from a recorded value (a string or a number), or None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def aware(value: object) -> datetime | None:
    """An aware datetime from an ISO string ("Z" accepted), or None."""
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo is not None and when.utcoffset() is not None else None


def jsonable(value: Any) -> Any:
    """`value` with Decimals and times as strings, for a JSON or CSV report."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [jsonable(v) for v in value]
    return value


def to_json(value: Any) -> str:
    return json.dumps(jsonable(value), indent=2, sort_keys=False) + "\n"


def to_csv(rows: Iterable[Mapping[str, Any]], columns: list[str]) -> str:
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=columns, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    for row in rows:
        w.writerow({k: ("" if v is None else v) for k, v in jsonable(dict(row)).items()})
    return out.getvalue()
