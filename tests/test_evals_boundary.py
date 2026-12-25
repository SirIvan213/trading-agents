"""evals/ never reaches anything that can place, change or approve an order (#334 section 7).

Two checks over every module in evals/:
  1. statically, every import (each form, relative ones too), followed transitively through
     the project's modules, avoids the deny-list and the network clients below. Dynamic
     imports and code (in evals/ and in every project module it reaches), process launches
     and loader modules are refused, since the static check could not see through them;
  2. at run time, importing the module in a fresh interpreter loads none of the denied
     modules and no network client.
The network: no evals module reaches a network client, directly or through another module.
Four modules reach tools.bars, which holds the Alpaca bars client, each only along the
import edges listed in GATEWAY_EDGES: evals.bars (the bars fetcher, #334 PR 3); evals.baseline
(B0, PR 4), which imports only tools.bars's pure Bar and summarize and never its fetch_bars;
evals.weekly (PR 5) and evals.passes (PR 7), which import only the names GATEWAY_NAMES lists
from evals.baseline and nothing from tools.bars (checked on the module's syntax tree). Any
other module that imports one of them is flagged.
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
# module -> the (importer, gateway) edges along which it may reach tools.bars, and through
# it the network. evals.bars fetches Alpaca's flat-fee bars (rule 6) through
# tools.bars.fetch_bars, and imports evals.baseline for --baseline; evals.baseline needs
# tools.bars's pure summarize (the Technical analyst's bar summary); evals.weekly runs B0
# through evals.baseline. A gateway counts only along its edge: evals.weekly importing
# tools.bars itself, or evals.baseline through another module, is flagged. A network client
# reached any other way (tools.earnings, tools.news, pipeline.events: paid or capped
# sources) is still flagged, and so is any other module that imports one of these.
_B0_EDGE = ("evals.baseline", "tools.bars")
GATEWAY_EDGES: dict[str, frozenset[tuple[str, str]]] = {
    "evals.bars": frozenset({("evals.bars", "tools.bars"), ("evals.bars", "evals.baseline"),
                             _B0_EDGE}),
    "evals.baseline": frozenset({_B0_EDGE}),
    "evals.weekly": frozenset({("evals.weekly", "evals.baseline"), _B0_EDGE}),
    "evals.passes": frozenset({("evals.passes", "evals.baseline"), _B0_EDGE})}
# module -> its gateway modules
NETWORK_ALLOWED: dict[str, tuple[str, ...]] = {
    m: tuple(sorted({g for _, g in edges})) for m, edges in GATEWAY_EDGES.items()}
# module -> {gateway: the only names it may import from it}; a module not listed here may
# import any name from its gateway (evals.bars, the one fetcher)
GATEWAY_NAMES: dict[str, dict[str, frozenset[str]]] = {
    "evals.baseline": {"tools.bars": frozenset({"Bar", "summarize"})},
    "evals.weekly": {"evals.baseline": frozenset({"MAX_DECISIONS", "PER_CYCLE", "cycle_scans",
                                                 "report"}),
                     "tools.bars": frozenset()},
    "evals.passes": {"evals.baseline": frozenset({"choose", "menu", "money", "run",
                                                 "simulate"}),
                     "tools.bars": frozenset()}}
DYNAMIC = ("exec", "eval", "compile", "__import__", "import_module", "run_module",
           "run_path")
# modules that launch processes or load code by name: refused in evals/ itself
LAUNCHERS = ("subprocess", "builtins", "pkgutil", "ctypes", "multiprocessing", "runpy",
             "importlib", "os.system", "pty")
PROCESS_ATTRS = ("system", "popen", "startfile", "fork", "forkpty", "execv", "execve",
                 "execl", "execlp", "execvp", "spawnl", "spawnv", "spawnve", "posix_spawn")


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
            elif isinstance(f, ast.Attribute) and f.attr in PROCESS_ATTRS:
                bad.append(f"{f.attr}() (launches a process)")
    return mods, bad


def launchers(source: str) -> list[str]:
    """The process-launching or code-loading modules `source` imports."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if _matches(a.name, LAUNCHERS)]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            mod = node.module or ""
            found += [f"{mod}.{a.name}" for a in node.names
                      if _matches(mod, LAUNCHERS) or _matches(f"{mod}.{a.name}", LAUNCHERS)]
    return [f"{m} (launches processes or loads code)" for m in found]


def violations(source: str, package: str, module: str = "", root: Path = REPO) -> list[str]:
    """Why a module of `package` breaks the boundary: a chain like "evals.x -> pipeline.y ->
    tools.broker", a network import, or dynamic code. A module is visited once per kind of
    path: through `module`'s network gateways (each only along its GATEWAY_EDGES edge: from
    the module itself, or from a gateway so reached), or not. A network client is
    allowed only as a DIRECT import of the gateway (or of a network client so reached); every
    other project module the gateway imports is checked as if reached any other way, so a
    paid source behind the gateway (tools.news, tools.earnings) is still flagged."""
    mods, bad = imports_of(source, package, root)
    bad += launchers(source)
    gateways = NETWORK_ALLOWED.get(module, ())
    edges = GATEWAY_EDGES.get(module, frozenset())
    Key = tuple[str, bool]  # (module, reached through the gateway)
    seen: dict[Key, Key | None] = {}
    queue: list[tuple[str, Key | None]] = [(m, None) for m in mods]
    while queue:
        mod, via = queue.pop(0)
        parts = mod.split(".")
        for m in (".".join(parts[:i]) for i in range(1, len(parts) + 1)):
            # a gateway counts only along its edge, from the module or a gated gateway
            importer = module if via is None else via[0] if via[1] else None
            gated = (importer, m) in edges or (
                via is not None and via[1] and _matches(m, NETWORK)
                and (_matches(via[0], gateways) or _matches(via[0], NETWORK)))
            key = (m, gated)
            if key in seen:
                continue
            seen[key] = via
            network = _matches(m, NETWORK) and not gated
            if _matches(m, DENY) or network:
                chain: list[Key] = [key]
                while seen.get(chain[-1]):
                    chain.append(seen[chain[-1]])  # type: ignore[arg-type]
                bad.append(" -> ".join(k[0] for k in reversed(chain))
                           + (" (network)" if network else ""))
                break
            if m.split(".")[0] not in PROJECT:
                continue
            f = _module_file(m, root)
            if f is not None:
                sub, dyn = imports_of(f.read_text(encoding="utf-8"), _package_of(f, root),
                                      root)
                bad += [f"{m}: {d}" for d in dyn if f"{m}: {d}" not in bad]
                queue += [(s, key) for s in sub]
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
    # the static test above proves which path a gateway module's network clients come by
    gateway = bool(NETWORK_ALLOWED.get(module))
    assert [m for m in loaded if _matches(m, DENY)
            or (_matches(m, NETWORK) and not gateway)] == []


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
    assert violations("import subprocess", "evals")
    assert violations("from subprocess import run", "evals")
    assert violations("import builtins", "evals")
    assert violations("import pkgutil", "evals")
    assert violations("import os\nos.system('x')", "evals")
    assert violations("import tools.bars", "evals")  # reaches tools.http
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


def test_the_checker_follows_network_imports_and_dynamic_code_transitively(tmp_path):
    for rel, text in {"evals/__init__.py": "", "evals/a.py": "import tools.x\n",
                      "tools/__init__.py": "", "tools/x.py": "import tools.http\n",
                      "tools/http.py": "import urllib.request\n",
                      "tools/y.py": "__import__('tools.broker')\n"}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    assert violations("import tools.x\n", "evals", root=tmp_path) == [
        "tools.x -> tools.http (network)"]
    assert violations("import tools.y\n", "evals", root=tmp_path) == [
        "tools.y: __import__() (dynamic code)"]


def gateway_name_problems(source: str, gateway: str, allowed: frozenset[str]) -> list[str]:
    """Why `source` uses `gateway` beyond the `allowed` names: a plain `import gateway`, a
    star import, another imported name, or an attribute or name that is not allowed spelled
    the way the gateway's own functions are (fetch_*, get_json)."""
    bad = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            bad += [f"import {a.name}" for a in node.names if _matches(a.name, (gateway,))]
        elif isinstance(node, ast.ImportFrom) and node.module == gateway:
            bad += [f"from {gateway} import {a.name}" for a in node.names
                    if a.name not in allowed]
        elif isinstance(node, ast.ImportFrom) and node.module == gateway.rsplit(".", 1)[0]:
            last = gateway.rsplit(".", 1)[1]
            bad += [f"from {node.module} import {last}" for a in node.names if a.name == last]
        elif isinstance(node, ast.Name | ast.Attribute):
            name = node.id if isinstance(node, ast.Name) else node.attr
            if name.startswith("fetch_") or name == "get_json":
                bad.append(f"uses {name}")
    return bad


def test_a_gateway_module_imports_only_its_allowed_names():
    for module, gateways in GATEWAY_NAMES.items():
        path = REPO / Path(*module.split(".")).with_suffix(".py")
        source = path.read_text(encoding="utf-8")
        for gateway, allowed in gateways.items():
            assert gateway in NETWORK_ALLOWED[module]
            assert gateway_name_problems(source, gateway, allowed) == []
        # nor reach the network through another gateway module (evals.bars's fetcher)
        others = tuple(set(NETWORK_ALLOWED) - {module} - set(NETWORK_ALLOWED[module]))
        mods, _ = imports_of(source, "evals")
        assert [m for m in mods if _matches(m, others)] == []


def test_the_name_check_catches_every_form():
    allowed = frozenset({"Bar", "summarize"})
    ok = "from tools.bars import Bar as B\nfrom tools.bars import summarize\nsummarize([])\n"
    assert gateway_name_problems(ok, "tools.bars", allowed) == []
    for bad in ("import tools.bars", "import tools.bars as tb",
                "from tools.bars import fetch_bars", "from tools.bars import *",
                "from tools import bars", "x = fetch_bars", "m.fetch_bars(1)",
                "from tools.bars import get_json"):
        assert gateway_name_problems(bad, "tools.bars", allowed), bad


def test_only_the_four_gateways_reach_the_network_and_only_through_tools_bars(tmp_path):
    assert NETWORK_ALLOWED == {"evals.bars": ("evals.baseline", "tools.bars"),
                               "evals.baseline": ("tools.bars",),
                               "evals.weekly": ("evals.baseline", "tools.bars"),
                               "evals.passes": ("evals.baseline", "tools.bars")}
    assert violations("import evals.bars", "evals", "evals.benchmarks")
    assert violations("import evals.baseline", "evals", "evals.trades")
    assert violations("import evals.bars", "evals", "evals.weekly")  # never the fetcher
    weekly = GATEWAY_NAMES["evals.weekly"]
    for bad in ("from evals import baseline", "import evals.baseline",
                "from evals.baseline import menu", "from evals.baseline import *"):
        assert gateway_name_problems(bad, "evals.baseline", weekly["evals.baseline"]), bad
    for bad in ("import tools.bars", "from tools.bars import summarize"):
        assert gateway_name_problems(bad, "tools.bars", weekly["tools.bars"]), bad
    for rel, text in {"evals/__init__.py": "", "tools/__init__.py": "",
                      "tools/bars.py": "import tools.http\n",
                      "tools/news.py": "import tools.http\n",
                      "tools/http.py": "import urllib.request\n"}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    assert violations("import tools.bars\n", "evals", "evals.bars", root=tmp_path) == []
    assert violations("import tools.bars\nimport tools.news\n", "evals", "evals.bars",
                      root=tmp_path) == ["tools.news -> tools.http (network)"]
    assert violations("import urllib.request\n", "evals", "evals.bars", root=tmp_path)
    # a paid source reached THROUGH the gateway is still flagged
    (tmp_path / "tools/bars.py").write_text("import tools.http\nimport tools.news\n",
                                            encoding="utf-8")
    assert violations("import tools.bars\n", "evals", "evals.bars", root=tmp_path) == [
        "tools.bars -> tools.news -> tools.http (network)"]


def test_a_gateway_counts_only_along_its_edge(tmp_path):
    for rel, text in {"evals/__init__.py": "", "tools/__init__.py": "",
                      "evals/baseline.py": "import tools.bars\n",
                      "evals/x.py": "import evals.baseline\n",
                      "evals/bars.py": "import tools.bars\n",
                      "tools/bars.py": "import tools.http\n",
                      "tools/http.py": "import urllib.request\n"}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    net = "evals.baseline -> tools.bars -> tools.http (network)"
    assert violations("import evals.baseline\n", "evals", "evals.weekly", root=tmp_path) == []
    assert violations("from evals.baseline import report\n", "evals", "evals.weekly",
                      root=tmp_path) == []
    # B0 reached through another module, tools.bars imported directly, the fetcher
    assert violations("import evals.x\n", "evals", "evals.weekly", root=tmp_path) == [
        "evals.x -> " + net]
    assert violations("import tools.bars\n", "evals", "evals.weekly", root=tmp_path) == [
        "tools.bars -> tools.http (network)"]
    assert violations("import evals.bars\n", "evals", "evals.weekly", root=tmp_path) == [
        "evals.bars -> tools.bars -> tools.http (network)"]
    # any other module importing B0 is flagged; evals.bars may, along its edge
    assert violations("import evals.baseline\n", "evals", "evals.trades",
                      root=tmp_path) == [net]
    assert violations("import evals.baseline\nimport tools.bars\n", "evals", "evals.bars",
                      root=tmp_path) == []
