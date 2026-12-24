"""evals/ never reaches anything that can place, change or approve an order (#334 section 7).

Two checks over every module in evals/:
  1. statically, every import (each form, relative ones too), followed transitively through
     the project's modules, avoids the deny-list below; dynamic imports and code are refused,
     so the static check cannot be bypassed;
  2. at run time, importing the module in a fresh interpreter loads none of the denied
     project modules.
Also: evals/ imports no network client (the bars tool, a later PR, is the one planned
exception and must be added here explicitly).
"""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
EVALS = REPO / "evals"
PROJECT = ("agents", "journal", "pipeline", "tools", "ui", "evals")

# Code that can place, change or approve an order, run a decision, call Claude, write the
# journal or the budget, or notify.
DENY = (
    "tools.broker", "pipeline.send", "pipeline.orders", "pipeline.order_flow",
    "pipeline.decide", "pipeline.run_day", "pipeline.probe_broker", "pipeline.flatten",
    "pipeline.reconcile", "pipeline.metering", "pipeline.budget", "pipeline.notify",
    "pipeline.debate", "pipeline.analysts", "pipeline.smoke_debate", "pipeline.watchdog",
    "journal.log", "journal.repair", "journal.resolve",
    "agents", "anthropic",
)
NETWORK = ("urllib.request", "http.client", "socket", "ssl", "requests", "httpx", "urllib3",
           "aiohttp", "websockets", "tools.http")
NETWORK_ALLOWED: dict[str, tuple[str, ...]] = {}  # module -> network modules it may import
DYNAMIC = ("exec", "eval", "compile", "__import__", "import_module", "run_module",
           "run_path")


def _matches(module: str, names: tuple[str, ...]) -> bool:
    return any(module == d or module.startswith(d + ".") for d in names)


def _module_file(module: str, root: Path = REPO) -> Path | None:
    base = root.joinpath(*module.split("."))
    for f in (base.with_suffix(".py"), base / "__init__.py"):
        if f.is_file():
            return f
    return None


def _package_of(path: Path, root: Path = REPO) -> str:
    return ".".join(path.relative_to(root).with_suffix("").parts[:-1])


def imports_of(source: str, package: str, root: Path = REPO) -> tuple[list[str], list[str]]:
    """(modules `source` imports, dynamic-code problems)."""
    mods: list[str] = []
    bad: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            mods += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                mod = ".".join(parts[: len(parts) - node.level + 1]
                               + ([node.module] if node.module else []))
            else:
                mod = node.module or ""
            mods.append(mod)
            for a in node.names:
                full = f"{mod}.{a.name}"
                if a.name == "*" and mod.split(".")[0] in PROJECT:
                    bad.append(f"{mod}.* (star import from the project)")
                elif _module_file(full, root) or _matches(full, DENY + NETWORK):
                    mods.append(full)
        elif isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(
                f, ast.Attribute) else None
            if name in DYNAMIC and not (name == "compile" and isinstance(f, ast.Attribute)
                                        and isinstance(f.value, ast.Name)
                                        and f.value.id == "re"):
                bad.append(f"{name}() (dynamic code)")
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
            if any(n in ("importlib", "runpy") or n.startswith("importlib.") for n in names):
                bad.append("importlib/runpy (dynamic import)")
    return mods, bad


def violations(source: str, package: str, module: str = "", root: Path = REPO) -> list[str]:
    """Why a module of `package` breaks the boundary: a chain like "evals.x -> pipeline.y ->
    tools.broker", a network import, or dynamic code."""
    mods, bad = imports_of(source, package, root)
    allowed_net = NETWORK_ALLOWED.get(module, ())
    bad += [f"{m} (network)" for m in mods
            if _matches(m, NETWORK) and not _matches(m, allowed_net)]
    seen: dict[str, str | None] = {}
    queue: list[tuple[str, str | None]] = [(m, None) for m in mods]
    while queue:
        mod, via = queue.pop(0)
        parts = mod.split(".")
        for m in (".".join(parts[:i]) for i in range(1, len(parts) + 1)):
            if m in seen:
                continue
            seen[m] = via
            if _matches(m, DENY):
                chain = [m]
                while seen.get(chain[-1]):
                    chain.append(seen[chain[-1]])  # type: ignore[arg-type]
                bad.append(" -> ".join(reversed(chain)))
                break
            if m.split(".")[0] not in PROJECT:
                continue
            f = _module_file(m, root)
            if f is not None:
                sub, _ = imports_of(f.read_text(encoding="utf-8"), _package_of(f, root), root)
                queue += [(s, m) for s in sub]
    return bad


def evals_modules() -> list[Path]:
    files = sorted(EVALS.rglob("*.py"))
    assert files, "evals/ has no modules"
    return files


def _name(f: Path) -> str:
    return ".".join(f.relative_to(REPO).with_suffix("").parts).removesuffix(".__init__")


# ---- the rules over the real tree ----------------------------------------------------

def test_evals_imports_nothing_that_can_place_an_order():
    found = {str(f.relative_to(REPO)): v for f in evals_modules()
             if (v := violations(f.read_text(encoding="utf-8"), _package_of(f), _name(f)))}
    assert found == {}


@pytest.mark.parametrize("module", [_name(f) for f in sorted(EVALS.rglob("*.py"))])
def test_importing_an_evals_module_loads_no_denied_module(module):
    code = ("import json, sys, importlib; importlib.import_module(sys.argv[1]); "
            "print(json.dumps(sorted(sys.modules)))")
    out = subprocess.run([sys.executable, "-c", code, module], cwd=REPO, capture_output=True,
                         text=True, timeout=120, check=True).stdout
    loaded = json.loads(out)
    assert [m for m in loaded if _matches(m, DENY)] == []


# ---- the checker itself, on a fake tree ----------------------------------------------

def test_the_checker_catches_every_import_form():
    assert violations("import tools.broker", "evals")
    assert violations("from tools import broker", "evals")
    assert violations("from pipeline.order_flow import approve", "evals")
    assert violations("import agents.trader", "evals")
    assert violations("import anthropic", "evals")
    assert violations("from journal.log import Journal", "evals")
    assert violations("import urllib.request", "evals")
    assert violations("from tools.http import get_json", "evals")
    assert violations("import importlib", "evals")
    assert violations("__import__('tools.broker')", "evals")
    assert violations("exec('x')", "evals")
    assert violations("from journal.orders import replay", "evals") == []
    assert violations("import re\nre.compile('x')", "evals") == []


def test_the_checker_follows_project_imports_transitively(tmp_path):
    for rel, text in {"evals/__init__.py": "", "evals/a.py": "from evals.b import f\n",
                      "evals/b.py": "from . import c\n",
                      "evals/c.py": "import pipeline.send\n",
                      "pipeline/__init__.py": "", "pipeline/send.py": ""}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    bad = violations("from evals.b import f\n", "evals", root=tmp_path)
    assert bad == ["evals.b -> evals.c -> pipeline.send"]
