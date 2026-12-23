#!/usr/bin/env python3
"""Shadow selection report and post-run verdict for quick CI (MOR-5324).

SHADOW ONLY: nothing here changes which tests run, no job depends on it,
no required check waits for it, and a failure of the shadow never turns
anything red.

After the real jobs finish, the shadow-mapped-upload job re-derives the
selection the rule WOULD have run and judges whether any real failure
lay OUTSIDE that selection, printing both the selection per tier and
the verdict in its step summary.

Static checks (lint, types, build, goldens, import-linter) are never
selected away: they run on every selected leg regardless of this report,
so a failure in them is always "inside" the selection by construction.

Selection inputs are two commits; changed paths come from
``classify-quick-paths.py`` (``changed_paths`` for an explicit pair,
``merge_checkout_endpoints`` for a pull-request merge checkout, where
HEAD^2 must match the PR head). The file tree is read from git
objects at the head commit (``git ls-tree`` plus one ``git cat-file
--batch`` process), so the same code runs in CI and offline for any
commit. In CI on pull_request the pair is resolved from the merge
checkout itself (base HEAD^1, head HEAD, with HEAD^2 checked against
the PR head SHA from the event).

A missing relation is worse than a wide selection: when a file cannot be
placed, the rule chooses more, never less.
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import posixpath
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Literal

ROOT = Path(__file__).resolve().parents[2]


def _load_module(name: str, relative: str) -> ModuleType:
    path = ROOT / relative
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _classify() -> ModuleType:
    """CI's own path classifier (hyphenated file name, loaded by path)."""
    return _load_module("_shadow_classify", ".github/scripts/classify-quick-paths.py")


def _pre_push_scope() -> ModuleType:
    return _load_module("_shadow_pre_push_scope", "scripts/pre_push_scope.py")


SHA_RE = re.compile(r"[0-9a-f]{40}")


# ---------------------------------------------------------------------------
# Git object tree
# ---------------------------------------------------------------------------


class GitTree:
    """File listing and blob contents at one commit, read from git objects."""

    def __init__(self, repo: Path, head: str) -> None:
        listing = subprocess.check_output(
            ["git", "ls-tree", "-r", "-z", head, "--"], cwd=repo
        )
        self.blobs: dict[str, str] = {}
        for entry in listing.split(b"\0"):
            if not entry:
                continue
            meta, raw_path = entry.split(b"\t", 1)
            mode, kind, sha = meta.split()
            if kind == b"blob" and mode != b"120000":
                self.blobs[os.fsdecode(raw_path)] = sha.decode("ascii")
        self._cache: dict[str, bytes] = {}
        self._text: dict[str, str] = {}
        self._process = subprocess.Popen(
            ["git", "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            cwd=repo,
        )

    def blob(self, sha: str) -> bytes:
        cached = self._cache.get(sha)
        if cached is not None:
            return cached
        assert self._process.stdin is not None and self._process.stdout is not None
        self._process.stdin.write(sha.encode("ascii") + b"\n")
        self._process.stdin.flush()
        header = self._process.stdout.readline().split()
        size = int(header[2])
        data = self._process.stdout.read(size)
        self._process.stdout.read(1)
        self._cache[sha] = data
        return data

    def text(self, path: str) -> str:
        cached = self._text.get(path)
        if cached is not None:
            return cached
        decoded = self.blob(self.blobs[path]).decode("utf-8", "replace")
        self._text[path] = decoded
        return decoded

    def close(self) -> None:
        if self._process.stdin is not None:
            self._process.stdin.close()
        self._process.wait()


# ---------------------------------------------------------------------------
# Python import graph
# ---------------------------------------------------------------------------

# A test that scans the repository or starts other code runs no matter what
# changed, so any non-test Python change selects all of these.
SCANNER_RE = re.compile(
    r"\brglob\(|\.glob\(|os\.walk|ls-files|repository_python_paths"
    r"|lint-imports|importlinter|runpy|spec_from_file_location|subprocess\."
)

# A changed dotted module path inside a string constant (a monkeypatch
# target) counts as an edge only when it looks like a module path.
DOTTED_RE = re.compile(r"\.?[A-Za-z_][\w.]*")


@dataclass
class PyInfo:
    imports: list[tuple[int, str, str]]  # (level, module, name)
    dotted: set[str]
    fixtures: set[str]
    arg_names: set[str]
    scans: bool


class _PyVisitor(ast.NodeVisitor):
    """One pass collecting imports, dotted targets, fixtures and arg names."""

    def __init__(self) -> None:
        self.imports: list[tuple[int, str, str]] = []
        self.dotted: set[str] = set()
        self.fixtures: set[str] = set()
        self.arg_names: set[str] = set()
        self._type_checking = 0

    def visit_If(self, node: ast.If) -> None:
        # Nodes under `if TYPE_CHECKING:` are not runtime edges.
        if any(
            (isinstance(child, ast.Name) and child.id == "TYPE_CHECKING")
            or (isinstance(child, ast.Attribute) and child.attr == "TYPE_CHECKING")
            for child in ast.walk(node.test)
        ):
            self._type_checking += 1
            self.generic_visit(node)
            self._type_checking -= 1
        else:
            self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        if not self._type_checking:
            self.imports.extend((0, alias.name, "") for alias in node.names)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if not self._type_checking:
            self.imports.extend(
                (node.level, node.module or "", alias.name) for alias in node.names
            )

    def visit_Constant(self, node: ast.Constant) -> None:
        value = node.value
        if (
            not self._type_checking
            and isinstance(value, str)
            and len(value) < 200
            and "." in value
            and DOTTED_RE.fullmatch(value)
        ):
            self.dotted.add(value)

    def _is_fixture(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        for decorator in node.decorator_list:
            for child in ast.walk(decorator):
                if (
                    isinstance(child, ast.Name)
                    and child.id == "fixture"
                    or isinstance(child, ast.Attribute)
                    and child.attr == "fixture"
                ):
                    return True
        return False

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        for arg in (*node.args.args, *node.args.kwonlyargs):
            self.arg_names.add(arg.arg)
        if not self._type_checking and self._is_fixture(node):
            self.fixtures.add(node.name)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)


def parse_python(source: str) -> PyInfo | None:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    visitor = _PyVisitor()
    visitor.visit(tree)
    return PyInfo(
        visitor.imports,
        visitor.dotted,
        visitor.fixtures,
        visitor.arg_names,
        SCANNER_RE.search(source) is not None,
    )


_PY_ROOTS = ("src/", "tests/", "scripts/", ".github/scripts/", "rigplane_testkit/")


def _module_name(path: str) -> str | None:
    if not path.endswith(".py"):
        return None
    for root in _PY_ROOTS:
        if path.startswith(root):
            dotted = path[len(root) : -len(".py")].replace("/", ".")
            if dotted.endswith(".__init__"):
                dotted = dotted[: -len(".__init__")]
            return dotted
    return None


def _full_module_name(path: str) -> str | None:
    """Dotted path from the repository root, with no root stripped.

    Every module is known under this name as well as under the
    root-stripped `_module_name`, so `from tests.helper import x`,
    relative imports inside tests/ (which resolve to `tests.<...>`)
    and `rigplane_testkit.<module>` / `scripts.<module>` imports all
    find their file. `src/` keeps only the stripped name: nobody
    imports the `src.` prefix. `__init__.py` files keep only the
    stripped name too, so importing `a.b` never resolves to
    `a/__init__.py`.
    """
    if not path.endswith(".py") or path.startswith("src/"):
        return None
    dotted = path[: -len(".py")].replace("/", ".")
    if dotted.endswith(".__init__"):
        return None
    return dotted


class PyGraph:
    """Static import edges between Python files in one git tree."""

    def __init__(self, tree: GitTree) -> None:
        self._tree = tree
        self.paths = [p for p in tree.blobs if p.endswith(".py")]
        self.modules: dict[str, str] = {}
        for path in self.paths:
            # The implicit "importing a.b runs a/__init__" edge is NOT an
            # edge: package __init__ files run on every import and would
            # select the whole suite through them.
            name = _module_name(path)
            if name is not None:
                self.modules.setdefault(name, path)
        # The full dotted path registers second: it must never lose to a
        # root-stripped name from another root (e.g. `tests.helper`
        # from tests/helper.py beats `tests.helper` stripped from
        # src/tests/helper.py).
        for path in self.paths:
            full = _full_module_name(path)
            if full is not None:
                self.modules[full] = path
        self.lazy = self._lazy_map()
        self._info: dict[str, PyInfo | None] = {}
        self.edges: dict[str, set[str]] = {
            path: self._edges(path) for path in self.paths
        }

    def info(self, path: str) -> PyInfo | None:
        if path not in self._info:
            self._info[path] = parse_python(self._tree.text(path))
        return self._info[path]

    def _lazy_map(self) -> dict[str, str]:
        """Names re-exported through ``src/rigplane/__init__.py`` (_LAZY_MAP).

        ``from package import name`` on such a name resolves to the defining
        module, not to the package __init__.
        """
        found: dict[str, str] = {}
        init = "src/rigplane/__init__.py"
        if init not in self._tree.blobs:
            return found
        source = self._tree.text(init)
        for match in re.finditer(r'"([^"]+)"\s*:\s*\(\s*"([\w.]+)"', source):
            found[match.group(1)] = match.group(2)
        return found

    def longest(self, dotted: str) -> str | None:
        """Longest module prefix of a dotted path present in the tree."""
        while dotted:
            path = self.modules.get(dotted)
            if path is not None:
                return path
            if "." not in dotted:
                return None
            dotted = dotted.rsplit(".", 1)[0]
        return None

    def _reexport(self, init: str, name: str, depth: int = 0) -> str:
        """File defining `name` re-exported by a package __init__."""
        if depth > 4:
            return init
        info = self.info(init)
        if info is not None:
            for level, module, imported in info.imports:
                if imported == name:
                    target = self.resolve(init, level, module, imported, depth + 1)
                    if target is not None:
                        return target
        lazy = self.lazy.get(name)
        if lazy is not None:
            return self.longest(lazy) or init
        return init

    def resolve(
        self, path: str, level: int, module: str, name: str, depth: int = 0
    ) -> str | None:
        if level:
            package = path[: -len(".py")].split("/")[:-1]
            if path.startswith("src/"):
                package = package[1:]
            package = package[: len(package) - (level - 1)] if level > 1 else package
            module = ".".join([*package, module] if module else package)
        if name and f"{module}.{name}" in self.modules:
            return self.modules[f"{module}.{name}"]
        target = self.modules.get(module)
        if target is None:
            if module.startswith(("rigplane", "tests")):
                return self.longest(module)
            # A sibling import inside one tests/ directory.
            candidate = posixpath.join(
                posixpath.dirname(path), module.replace(".", "/")
            )
            for sibling in (candidate + ".py",):
                if sibling in self._tree.blobs:
                    return sibling
            return None
        if name and target.endswith("__init__.py") and name != "*":
            return self._reexport(target, name, depth)
        return target

    def _edges(self, path: str) -> set[str]:
        info = self.info(path)
        if info is None:
            return set()
        edges: set[str] = set()
        for level, module, name in info.imports:
            target = self.resolve(path, level, module, name)
            if target is not None and target != path:
                edges.add(target)
        if not path.endswith("src/rigplane/__init__.py"):
            for dotted in info.dotted:
                if not dotted.startswith("rigplane"):
                    continue
                target = self.longest(dotted)
                if (
                    target is not None
                    and target != path
                    and not target.endswith("rigplane/__init__.py")
                ):
                    edges.add(target)
        return edges

    def finish(self) -> None:
        """Fixture edges: a test using a conftest fixture points at it."""
        for conftest in [
            p
            for p in self.paths
            if p.startswith("tests/") and p.endswith("conftest.py")
        ]:
            info = self.info(conftest)
            if info is None or not info.fixtures:
                continue
            directory = posixpath.dirname(conftest)
            for path in self.paths:
                if (
                    path.startswith(directory + "/")
                    and posixpath.basename(path).startswith("test_")
                    and path.endswith(".py")
                ):
                    test = self.info(path)
                    if test is not None and test.arg_names & info.fixtures:
                        self.edges[path].add(conftest)
        self.reverse: dict[str, set[str]] = {}
        for source, targets in self.edges.items():
            for target in targets:
                self.reverse.setdefault(target, set()).add(source)
        self.tests = sorted(
            p
            for p in self.paths
            if p.startswith("tests/")
            and posixpath.basename(p).startswith("test_")
            and p.endswith(".py")
        )

    def reach(self, path: str, max_depth: int = 99) -> set[str]:
        seen = {path}
        frontier = [path]
        depth = 0
        while frontier and depth < max_depth:
            nxt: list[str] = []
            for node in frontier:
                for user in self.reverse.get(node, ()):
                    if user not in seen:
                        seen.add(user)
                        nxt.append(user)
            frontier = nxt
            depth += 1
        return seen


# ---------------------------------------------------------------------------
# Frontend import graph
# ---------------------------------------------------------------------------

# Static imports, $lib aliases, vi.mock/vi.importActual and dynamic import().
_FE_IMPORT_RE = re.compile(
    r"""(?:import|export)\s+(?:type\s+)?(?:[\w*\s{},$]+?\s+from\s+)?['"]([^'"]+)['"]"""
    r"""|import\(\s*['"]([^'"]+)['"]"""
    r"""|vi\.(?:mock|doMock|importActual|importOriginal)(?:<[^()]*>)?\(\s*['"]([^'"]+)['"]"""
)
# A unit test that reads files from disk observes the whole tree, not just
# its imports, so any shipped change selects all of these. `lintFiles`
# covers tests that read the tree through ESLint, and `node:fs` covers
# `node:fs`/`node:fs/promises` imports under any function name (but not
# `node:path`, `node:vm`, `node:buffer` or a bare `readFile` FileReader mock).
_FE_DISK_RE = re.compile(
    r"readFileSync|readdirSync|import\.meta\.glob|\?raw|execFileSync"
    r"|spawnSync|globSync|statSync|existsSync|lintFiles|node:fs"
)

_FE_EXTENSIONS = (".ts", ".svelte", ".svelte.ts", ".js", ".mjs")


def parse_frontend(source: str) -> tuple[list[str], bool]:
    match = _FE_IMPORT_RE.findall(source)
    imports = [a or b or c for a, b, c in match]
    return imports, _FE_DISK_RE.search(source) is not None


class FeGraph:
    """Static import edges between frontend files in one git tree."""

    def __init__(self, tree: GitTree) -> None:
        self._tree = tree
        self.files = [
            p
            for p in tree.blobs
            if p.startswith("frontend/")
            and p.endswith(_FE_EXTENSIONS + (".css", ".json"))
        ]
        self._parsed: dict[str, tuple[list[str], bool]] = {}
        self.reverse: dict[str, set[str]] = {}
        self.edges: dict[str, set[str]] = {}
        for path in self.files:
            if path.endswith((".css", ".json")):
                continue
            targets = set()
            for raw in self.parsed(path)[0]:
                target = self.resolve(path, raw.split("?")[0])
                if target is not None:
                    targets.add(target)
                    self.reverse.setdefault(target, set()).add(path)
            self.edges[path] = targets
        self.tests = sorted(p for p in self.files if p.endswith(".test.ts"))
        self.disk_tests = sorted(p for p in self.tests if self.parsed(p)[1])

    def parsed(self, path: str) -> tuple[list[str], bool]:
        if path not in self._parsed:
            self._parsed[path] = parse_frontend(self._tree.text(path))
        return self._parsed[path]

    def resolve(self, path: str, raw: str) -> str | None:
        if raw.startswith("$lib"):
            base = "frontend/src/lib" + raw[len("$lib") :]
        elif raw.startswith("."):
            base = posixpath.normpath(posixpath.join(posixpath.dirname(path), raw))
        elif raw.startswith("/src"):
            base = "frontend" + raw
        else:
            return None
        rewrite = re.sub(r"\.js$", ".ts", base)
        candidates = (
            base,
            base + ".ts",
            base + ".svelte",
            base + ".svelte.ts",
            base + ".js",
            base + ".mjs",
            base + "/index.ts",
            rewrite,
        )
        for candidate in candidates:
            if candidate in self._tree.blobs:
                return candidate
        return None

    def reach(self, path: str, max_depth: int = 99) -> set[str]:
        return PyGraph.reach(self, path, max_depth)


# ---------------------------------------------------------------------------
# Selection rule
# ---------------------------------------------------------------------------

# Everything selects the whole Python suite: lock/config files, any
# conftest, the shared data and harness roots, the lazy-export root, and a
# non-Python core file that no test mentions (nothing can be mapped).
FULL_PY_RE = re.compile(
    r"^(pyproject\.toml|uv\.lock|\.importlinter|tests/conftest\.py"
    r"|rigs/|contracts/|src/rigplane/__init__|rigplane_testkit/)|/conftest\.py$"
)

# Everything selects the whole frontend unit suite.
FE_FULL_RE = re.compile(
    r"^frontend/(package(-lock)?\.json|vite\.config|vitest|tsconfig"
    r"|svelte\.config|eslint|src/test)"
)

# A shipped file whose change can move pixels anywhere selects every
# journey and runs the visual leg. One named constant: 487 of the 577
# frontend source files reach the page entry, so an import graph from a
# changed file would select every journey for almost any change, and
# this hand-kept area list is used instead.
JOURNEY_WIDE_AREA = re.compile(
    r"components(-v2)?/spectrum/|lib/renderers/|scope|passband|tuning"
    r"|lib/transport/|panorama|waterfall|lib/stores/|lib/types/"
    r"|components-v2/layout/|components-v2/wiring/|skins/|App\.svelte|src/main"
)

JOURNEY_DIR = "frontend/tests/e2e/journey/"
JOURNEY_HELPERS = ("frontend/tests/e2e", "frontend/playwright")
JOURNEY_CONFIG_RE = re.compile(
    r"playwright\.journey|tests/e2e/journey_web_server|workflows/quick\.yml"
)
# Non-panorama journey specs still cover a shipped change outside the
# wide area; the panorama/waterfall/scope families only move with it.
JOURNEY_NARROW_SKIP = ("panorama-", "waterfall-", "scope-view-")


@dataclass(frozen=True)
class TierSelection:
    mode: Literal["all", "mapped", "version", "none"]
    reason: str
    # Empty when mode is "all", to keep the job output small.
    selected: list[str] = field(default_factory=list)
    total: int = 0

    def to_json_dict(self) -> dict:
        return {
            "mode": self.mode,
            "reason": self.reason,
            "selected": list(self.selected),
            "total": self.total,
        }

    @classmethod
    def parse(cls, data: object) -> TierSelection:
        if (
            not isinstance(data, dict)
            or set(data) != {"mode", "reason", "selected", "total"}
            or data["mode"] not in ("all", "mapped", "version", "none")
            or not isinstance(data["reason"], str)
            or not isinstance(data["selected"], list)
            or not all(isinstance(item, str) for item in data["selected"])
            or type(data["total"]) is not int
        ):
            raise ValueError("invalid tier selection")
        if data["mode"] == "all" and data["selected"]:
            raise ValueError("mode 'all' must carry an empty selection")
        return cls(
            mode=data["mode"],
            reason=data["reason"],
            selected=list(data["selected"]),
            total=data["total"],
        )


@dataclass(frozen=True)
class ShadowReport:
    schema_version: int
    event: str
    pr: int
    run_id: int
    base: str
    head: str
    changed: list[str]
    python: TierSelection
    frontend_unit: TierSelection
    journeys: TierSelection
    visual: TierSelection
    python_time_share: float | None

    def to_json(self) -> str:
        return json.dumps(
            {
                "schema_version": self.schema_version,
                "event": self.event,
                "pr": self.pr,
                "run_id": self.run_id,
                "base": self.base,
                "head": self.head,
                "changed": list(self.changed),
                "python": self.python.to_json_dict(),
                "frontend_unit": self.frontend_unit.to_json_dict(),
                "journeys": self.journeys.to_json_dict(),
                "visual": self.visual.to_json_dict(),
                "python_time_share": self.python_time_share,
            },
            separators=(",", ":"),
        )

    @classmethod
    def parse(cls, source: str) -> ShadowReport:
        data = json.loads(source)
        if (
            not isinstance(data, dict)
            or set(data)
            != {
                "schema_version",
                "event",
                "pr",
                "run_id",
                "base",
                "head",
                "changed",
                "python",
                "frontend_unit",
                "journeys",
                "visual",
                "python_time_share",
            }
            or type(data["schema_version"]) is not int
            or not isinstance(data["event"], str)
            or type(data["pr"]) is not int
            or type(data["run_id"]) is not int
            or not isinstance(data["base"], str)
            or not isinstance(data["head"], str)
            or not isinstance(data["changed"], list)
            or not all(isinstance(item, str) for item in data["changed"])
            or (
                data["python_time_share"] is not None
                and type(data["python_time_share"]) not in (int, float)
            )
        ):
            raise ValueError("invalid shadow report fields")
        return cls(
            schema_version=data["schema_version"],
            event=data["event"],
            pr=data["pr"],
            run_id=data["run_id"],
            base=data["base"],
            head=data["head"],
            changed=list(data["changed"]),
            python=TierSelection.parse(data["python"]),
            frontend_unit=TierSelection.parse(data["frontend_unit"]),
            journeys=TierSelection.parse(data["journeys"]),
            visual=TierSelection.parse(data["visual"]),
            python_time_share=data["python_time_share"],
        )


SCHEMA_VERSION = 2
DURATIONS_PATH = "tests/fixtures/pytest_durations.json"


def _version_only(
    repo: Path, classify: ModuleType, base: str, head: str, changed: list[str]
) -> bool:
    """Only the version lines of pyproject.toml/uv.lock changed."""
    core = [p for p in changed if classify.is_core(p)]
    if not core or set(core) - {"pyproject.toml", "uv.lock"}:
        return False
    diff = subprocess.check_output(
        ["git", "diff", "-U0", base, head, "--", *core], cwd=repo
    ).decode("utf-8", "replace")
    lines = [
        line[1:]
        for line in diff.splitlines()
        if line[:1] in ("+", "-") and line[:3] not in ("+++", "---")
    ]
    return bool(lines) and all(
        re.fullmatch(r'\s*version = "[^"]+"\s*', line) for line in lines
    )


def _mention_needles(
    pre_push_scope: ModuleType, classify: ModuleType, changed: list[str]
) -> set[str]:
    live = [p for p in changed if not classify.is_documentation(p)]
    needles = {n for p in live for n in pre_push_scope._needles(p)}
    needles |= {
        posixpath.basename(posixpath.dirname(p))
        for p in live
        if p.startswith("tests/fixtures/") and p.count("/") > 2
    }
    return needles


def _python_time_share(
    tree: GitTree, selected: set[str], tests: list[str]
) -> float | None:
    try:
        durations = json.loads(tree.text(DURATIONS_PATH))
    except (KeyError, ValueError):
        return None
    if not isinstance(durations, dict):
        return None
    per_file: dict[str, float] = {}
    for node, seconds in durations.items():
        if not isinstance(node, str) or type(seconds) not in (int, float):
            continue
        per_file[node.split("::")[0]] = per_file.get(node.split("::")[0], 0.0) + seconds
    total = sum(per_file.get(test, 0.0) for test in tests)
    if total <= 0:
        return None
    return sum(per_file.get(test, 0.0) for test in selected) / total


def _mentioned_by_tests(
    tree: GitTree, graph: PyGraph, pre_push_scope: ModuleType, path: str
) -> bool:
    """Whether any test mentions one non-Python core file.

    Only this file's own needles count (its path, basename and, for
    src/ modules, dotted path): one mentioned file must not hide another
    that no test mentions. A file under tests/fixtures/<dir>/ is also
    mentioned when a test mentions <dir>.
    """
    needles = set(pre_push_scope._needles(path))
    if path.startswith("tests/fixtures/") and path.count("/") > 2:
        needles.add(posixpath.basename(posixpath.dirname(path)))
    return any(needle in tree.text(test) for test in graph.tests for needle in needles)


def select_python(
    tree: GitTree,
    graph: PyGraph,
    classify: ModuleType,
    pre_push_scope: ModuleType,
    repo: Path,
    base: str,
    head: str,
    changed: list[str],
) -> TierSelection:
    core = [p for p in changed if classify.is_core(p)]
    total = len(graph.tests)
    if not any(classify.is_core(p) for p in changed):
        return TierSelection("none", "no core paths", [], total)
    if _version_only(repo, classify, base, head, changed):
        needles = {n for p in changed for n in pre_push_scope._needles(p)} | {
            "pyproject"
        }
        mentioned = {t for t in graph.tests if any(n in tree.text(t) for n in needles)}
        return TierSelection("version", "version lines only", sorted(mentioned), total)
    non_doc = [p for p in changed if not classify.is_documentation(p)]
    full = [p for p in non_doc if FULL_PY_RE.search(p)]
    if not full:
        full = [
            p
            for p in core
            if not p.endswith(".py")
            and not _mentioned_by_tests(tree, graph, pre_push_scope, p)
        ]
    if full:
        return TierSelection("all", ",".join(sorted(full)), [], total)

    test_set = set(graph.tests)
    needles = _mention_needles(pre_push_scope, classify, changed)
    mentioned = (
        {t for t in graph.tests if any(n in tree.text(t) for n in needles)}
        if needles
        else set()
    )
    selected = set(mentioned)
    selected.update(p for p in core if p in test_set)
    changed_src = [p for p in core if p.endswith(".py") and p not in test_set]
    for path in changed_src:
        # A changed helper under tests/ reaches its importers at any depth;
        # anywhere else the rule looks two import steps out.
        depth = 99 if path.startswith("tests/") else 2
        if path in graph.edges:
            selected.update(graph.reach(path, depth) & test_set)
    if changed_src:
        for test in graph.tests:
            info = graph.info(test)
            if info is not None and info.scans:
                selected.add(test)
    return TierSelection("mapped", "import graph", sorted(selected), total)


def select_frontend_unit(
    tree: GitTree,
    fegraph: FeGraph,
    classify: ModuleType,
    changed: list[str],
) -> TierSelection:
    total = len(fegraph.tests)
    if not any(classify.is_frontend(p) for p in changed):
        return TierSelection("none", "no frontend paths", [], total)
    changed_fe = [p for p in changed if p.startswith("frontend/")]
    full = [p for p in changed_fe if FE_FULL_RE.search(p)]
    if full:
        return TierSelection("all", ",".join(sorted(full)), [], total)
    selected: set[str] = set()
    for path in changed_fe:
        if path in fegraph.reverse:
            selected.update(fegraph.reach(path) & set(fegraph.tests))
        if path in fegraph.tests:
            selected.add(path)
    basenames = {
        posixpath.basename(p)
        for p in changed
        if not classify.is_documentation(p)
        and posixpath.basename(p) not in ("index.ts", "__init__.py")
    }
    if basenames:
        selected.update(
            t for t in fegraph.tests if any(name in tree.text(t) for name in basenames)
        )
    shipped_change = any(not p.endswith(".test.ts") for p in changed_fe) or any(
        classify.is_frontend(p) and not p.startswith("frontend/") for p in changed
    )
    if shipped_change:
        selected.update(fegraph.disk_tests)
    return TierSelection("mapped", "import graph", sorted(selected), total)


def select_journeys(
    tree: GitTree,
    fegraph: FeGraph,
    classify: ModuleType,
    changed: list[str],
) -> tuple[TierSelection, TierSelection]:
    specs = sorted(
        p for p in fegraph.files if p.startswith(JOURNEY_DIR) and p.endswith(".spec.ts")
    )
    # The harness row comes first: the journey config, the journey web
    # server and quick.yml itself are always journey-relevant, even when
    # classify counts none of them as a frontend path.
    if any(JOURNEY_CONFIG_RE.search(p) for p in changed):
        return (
            TierSelection("all", "journey harness changed", [], len(specs)),
            TierSelection("all", "journey harness changed", [], 1),
        )
    if not any(classify.is_frontend(p) for p in changed):
        none = TierSelection("none", "no frontend paths", [], len(specs))
        return none, TierSelection("none", "no frontend paths", [], 1)
    shipped = [
        p
        for p in changed
        if (
            p.startswith("frontend/src")
            and ".test." not in p
            and "__tests__" not in p
            or re.match(
                r"frontend/(index\.html|package|vite\.config|public/|svelte)", p
            )
        )
        or (p.startswith(("src/", "rigs/", "contracts/")) and classify.is_frontend(p))
    ]
    if shipped and any(JOURNEY_WIDE_AREA.search(p) for p in shipped):
        reason = "wide-area shipped file"
        return (
            TierSelection("all", reason, [], len(specs)),
            TierSelection("all", reason, [], 1),
        )
    selected: set[str] = set()
    for path in changed:
        if path in specs:
            selected.add(path)
        if path.startswith(JOURNEY_HELPERS) or path.startswith("frontend/playwright"):
            if path in fegraph.reverse:
                selected.update(fegraph.reach(path) & set(specs))
    if shipped:
        selected.update(
            s
            for s in specs
            if not posixpath.basename(s).startswith(JOURNEY_NARROW_SKIP)
        )
        return (
            TierSelection(
                "mapped",
                "shipped file outside the wide area",
                sorted(selected),
                len(specs),
            ),
            TierSelection("all", "shipped file changed", [], 1),
        )
    visual_reason = "no shipped files"
    visual = TierSelection("none", visual_reason, [], 1)
    if any(p.startswith("frontend/fixtures/") for p in changed) or any(
        p.startswith("frontend/tests/e2e") and JOURNEY_DIR not in p for p in changed
    ):
        visual = TierSelection("all", "e2e support changed", [], 1)
    return (
        TierSelection("mapped", "specs and helpers only", sorted(selected), len(specs)),
        visual,
    )


def make_report(
    repo: Path,
    base: str,
    head: str,
    *,
    event: str,
    pr: int = 0,
    run_id: int = 0,
) -> ShadowReport:
    classify = _classify()
    pre_push_scope = _pre_push_scope()
    changed = sorted(set(classify.changed_paths(repo, base=base, head=head)))
    tree = GitTree(repo, head)
    try:
        graph = PyGraph(tree)
        graph.finish()
        fegraph = FeGraph(tree)
        python = select_python(
            tree, graph, classify, pre_push_scope, repo, base, head, changed
        )
        frontend_unit = select_frontend_unit(tree, fegraph, classify, changed)
        journeys, visual = select_journeys(tree, fegraph, classify, changed)
        python_tests = set(graph.tests)
        share = _python_time_share(
            tree,
            (set(python.selected) if python.mode != "all" else set(python_tests)),
            graph.tests,
        )
        if python.mode == "none":
            share = 0.0 if graph.tests else None
        return ShadowReport(
            schema_version=SCHEMA_VERSION,
            event=event,
            pr=pr,
            run_id=run_id,
            base=base,
            head=head,
            changed=changed,
            python=python,
            frontend_unit=frontend_unit,
            journeys=journeys,
            visual=visual,
            python_time_share=share,
        )
    finally:
        tree.close()


# ---------------------------------------------------------------------------
# Post-run verdict
# ---------------------------------------------------------------------------

ANSI_RE = re.compile(r"\x1b\[[0-9;:?]*[A-Za-z]|\x1b[()][AB0]")
TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z\s+")
PYTEST_FAIL_RE = re.compile(r"^(?:FAILED|ERROR)\s+(\S+)")
VITEST_FAIL_RE = re.compile(r"\bFAIL\b.*?(\bsrc/\S+?\.test\.ts)")
PLAYWRIGHT_FAIL_RE = re.compile(
    r"\u2718\s+\d+\s+\[journey\]\s+\u203a\s+(\S+?):\d+:\d+\s+\u203a\s+(.*?)\s*$"
)


def clean_log_line(line: str) -> str:
    return TIMESTAMP_RE.sub("", ANSI_RE.sub("", line)).strip()


def pytest_failures(text: str) -> set[str]:
    """Full node IDs of failed pytest tests (compare by the file part)."""
    found: set[str] = set()
    for raw in text.splitlines():
        match = PYTEST_FAIL_RE.match(clean_log_line(raw))
        if match is None:
            continue
        node = match.group(1).split()[0]
        if node.split("::")[0].startswith("tests/") and node.split("::")[0].endswith(
            ".py"
        ):
            found.add(node)
    return found


def vitest_failures(text: str) -> set[str]:
    """Repo-relative paths of failed Vitest files."""
    found: set[str] = set()
    for raw in text.splitlines():
        line = clean_log_line(raw)
        if "FAIL" not in line:
            continue
        match = VITEST_FAIL_RE.search(line)
        if match is not None:
            found.add("frontend/" + match.group(1))
    return found


def playwright_failures(text: str) -> set[str]:
    """Failed journey specs with their titles (compare by the spec file)."""
    found: set[str] = set()
    for raw in text.splitlines():
        match = PLAYWRIGHT_FAIL_RE.search(clean_log_line(raw))
        if match is None:
            continue
        spec = match.group(1)
        if spec.startswith("tests/"):
            spec = "frontend/" + spec
        if spec.endswith(".spec.ts"):
            found.add(spec + "::" + match.group(2).strip())
    return found


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N803
        return None


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoRedirectHandler())


def authorized_get(
    url: str, token: str, timeout: int = 30
) -> tuple[int, object, bytes]:
    """GET with the token; redirect responses come back un-followed."""
    request = urllib.request.Request(url)
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("Authorization", f"Bearer {token}")
    try:
        with _build_opener().open(request, timeout=timeout) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308):
            return exc.code, exc.headers, b""
        raise


def anonymous_get(url: str, timeout: int = 60) -> bytes:
    """GET with no Authorization header (for the log storage redirect)."""
    request = urllib.request.Request(url)
    with urllib.request.build_opener().open(request, timeout=timeout) as response:
        return response.read()


def api_get_json(api: str, path: str, token: str) -> object:
    url = api + path
    while True:
        status, headers, body = authorized_get(url, token)
        if status in (301, 302, 303, 307, 308):
            # Job-log downloads answer with a redirect to object storage:
            # follow it WITHOUT the Authorization header, which must never
            # leave api.github.com.
            location = headers.get("Location", "")
            if not location:
                raise ValueError("redirect without a Location header")
            if path.endswith("/logs"):
                return anonymous_get(location)
            url = urllib.parse.urljoin(url, location)
            continue
        if status != 200:
            raise ValueError(f"GET {path} answered {status}")
        return json.loads(body.decode("utf-8"))


def list_run_jobs(
    api: str, repo: str, run_id: int, attempt: int, token: str
) -> list[dict]:
    jobs: list[dict] = []
    page = 1
    while True:
        data = api_get_json(
            api,
            f"/repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs"
            f"?per_page=100&page={page}",
            token,
        )
        assert isinstance(data, dict)
        batch = data.get("jobs", [])
        assert isinstance(batch, list)
        jobs.extend(batch)
        if len(batch) < 100:
            return jobs
        page += 1


def download_job_log(api: str, repo: str, job_id: int, token: str) -> str:
    body = api_get_json(api, f"/repos/{repo}/actions/jobs/{job_id}/logs", token)
    assert isinstance(body, bytes)
    return body.decode("utf-8", "replace")


def _failed_step_name(job: dict) -> str:
    steps = job.get("steps") or []
    for step in steps:
        if isinstance(step, dict) and step.get("conclusion") == "failure":
            name = step.get("name")
            if isinstance(name, str):
                return name
    return "unknown step"


def _tier_of(job_name: str) -> str | None:
    if job_name == "quick-python" or job_name.startswith("quick-python "):
        return "static"
    if job_name.startswith("quick-python-tests"):
        return "python"
    if job_name == "quick-frontend" or job_name.startswith("quick-frontend "):
        return "frontend"
    if job_name.startswith("quick-frontend-e2e"):
        return "e2e"
    return None


@dataclass(frozen=True)
class FailureRecord:
    job: str
    tier: str
    kind: str  # inside | outside | unparsed
    tests: tuple[str, ...]
    detail: str = ""

    def to_json_dict(self) -> dict:
        return {
            "job": self.job,
            "tier": self.tier,
            "kind": self.kind,
            "tests": list(self.tests),
            "step": self.detail,
        }

    @classmethod
    def parse(cls, data: object) -> FailureRecord:
        if (
            not isinstance(data, dict)
            or set(data) != {"job", "tier", "kind", "tests", "step"}
            or not isinstance(data["job"], str)
            or not isinstance(data["tier"], str)
            or data["kind"] not in ("inside", "outside", "unparsed")
            or not isinstance(data["tests"], list)
            or not all(isinstance(item, str) for item in data["tests"])
            or not isinstance(data["step"], str)
        ):
            raise ValueError("invalid failure record")
        return cls(
            job=data["job"],
            tier=data["tier"],
            kind=data["kind"],
            tests=tuple(data["tests"]),
            detail=data["step"],
        )


def _append_split(
    records: list[FailureRecord],
    job: str,
    tier: str,
    failed: list[str],
    selected: set[str],
    step: str,
    key: Callable[[str], str],
) -> None:
    """One record per kind: the failing tests split by selection match."""
    inside = sorted(test for test in failed if key(test) in selected)
    outside = sorted(test for test in failed if key(test) not in selected)
    if inside:
        records.append(FailureRecord(job, tier, "inside", tuple(inside), step))
    if outside:
        records.append(FailureRecord(job, tier, "outside", tuple(outside), step))


def judge(
    report: ShadowReport,
    jobs: list[dict],
    fetch_log: Callable[[int], str],
) -> tuple[list[FailureRecord], str]:
    """Match each failed tier job's failing tests against the selection."""
    records: list[FailureRecord] = []
    for job in jobs:
        name = job.get("name", "")
        if not isinstance(name, str) or job.get("conclusion") != "failure":
            continue
        tier = _tier_of(name)
        if tier is None:
            continue
        step = _failed_step_name(job)
        if tier == "static":
            # quick-python failures are lint/type/i18n/golden checks: always
            # covered, since static checks are never selected away. No log
            # download: the job name and the failed step are enough.
            records.append(FailureRecord(name, "python", "inside", (), step))
            continue
        try:
            log = fetch_log(int(job["id"]))
        except (ValueError, KeyError, TypeError, OSError) as exc:
            return records, f"could not download the log of {name}: {exc}"
        if tier == "frontend":
            failed = sorted(vitest_failures(log))
            if not failed:
                # No FAIL line: the failure is in a static step of this
                # job (lint, type-check, build), which is always covered.
                records.append(FailureRecord(name, "frontend_unit", "inside", (), step))
                continue
            selected = set(report.frontend_unit.selected)
            if report.frontend_unit.mode == "all":
                selected = set(failed)
            _append_split(
                records, name, "frontend_unit", failed, selected, step, lambda t: t
            )
            continue
        if tier == "python":
            failed = sorted(pytest_failures(log))
            if not failed:
                records.append(FailureRecord(name, "python", "unparsed", (), step))
                continue
            selected = set(report.python.selected)
            if report.python.mode == "all":
                selected = {node.split("::")[0] for node in failed}
            _append_split(
                records,
                name,
                "python",
                failed,
                selected,
                step,
                lambda node: node.split("::")[0],
            )
            continue
        # e2e tier: the visual leg is covered iff the visual leg was
        # selected; journey legs match failing specs against the selection.
        group = name.split("(", 1)[1].rstrip(")") if "(" in name else ""
        if group == "visual":
            kind = "inside" if report.visual.mode == "all" else "outside"
            records.append(FailureRecord(name, "visual", kind, (), step))
            continue
        failed = sorted(playwright_failures(log))
        if not failed:
            records.append(FailureRecord(name, "journeys", "unparsed", (), step))
            continue
        selected = set(report.journeys.selected)
        if report.journeys.mode == "all":
            selected = {entry.split("::")[0] for entry in failed}
        _append_split(
            records,
            name,
            "journeys",
            failed,
            selected,
            step,
            lambda entry: entry.split("::")[0],
        )
    return records, ""


def verdict_status(records: list[FailureRecord], error: str) -> str:
    # "outside" wins: a run with both an outside failure and an unparsed
    # job (or a log-download error) still reports outside.
    if any(r.kind == "outside" for r in records):
        return "outside"
    if error or any(r.kind == "unparsed" for r in records):
        return "unknown"
    if records:
        return "inside"
    return "clean"


@dataclass(frozen=True)
class ShadowVerdict:
    report: ShadowReport
    attempt: int
    status: str  # clean | inside | outside | unknown
    reason: str
    failures: tuple[FailureRecord, ...] = ()

    def to_json(self) -> str:
        return json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "event": self.report.event,
                "pr": self.report.pr,
                "run_id": self.report.run_id,
                "attempt": self.attempt,
                "base": self.report.base,
                "head": self.report.head,
                "changed": list(self.report.changed),
                "python": self.report.python.to_json_dict(),
                "frontend_unit": self.report.frontend_unit.to_json_dict(),
                "journeys": self.report.journeys.to_json_dict(),
                "visual": self.report.visual.to_json_dict(),
                "python_time_share": self.report.python_time_share,
                "verdict": {
                    "status": self.status,
                    "reason": self.reason,
                    "failures": [f.to_json_dict() for f in self.failures],
                },
            },
            separators=(",", ":"),
        )

    @classmethod
    def parse(cls, source: str) -> ShadowVerdict:
        data = json.loads(source)
        if (
            not isinstance(data, dict)
            or set(data)
            != {
                "schema_version",
                "event",
                "pr",
                "run_id",
                "attempt",
                "base",
                "head",
                "changed",
                "python",
                "frontend_unit",
                "journeys",
                "visual",
                "python_time_share",
                "verdict",
            }
            or type(data["schema_version"]) is not int
            or not isinstance(data["event"], str)
            or type(data["pr"]) is not int
            or type(data["run_id"]) is not int
            or type(data["attempt"]) is not int
            or not isinstance(data["base"], str)
            or not isinstance(data["head"], str)
            or not isinstance(data["changed"], list)
            or not all(isinstance(item, str) for item in data["changed"])
            or (
                data["python_time_share"] is not None
                and type(data["python_time_share"]) not in (int, float)
            )
            or not isinstance(data["verdict"], dict)
            or set(data["verdict"]) != {"status", "reason", "failures"}
            or data["verdict"]["status"]
            not in ("clean", "inside", "outside", "unknown")
            or not isinstance(data["verdict"]["reason"], str)
            or not isinstance(data["verdict"]["failures"], list)
        ):
            raise ValueError("invalid shadow verdict")
        try:
            failures = tuple(
                FailureRecord.parse(item) for item in data["verdict"]["failures"]
            )
            report = ShadowReport.parse(
                json.dumps(
                    {k: v for k, v in data.items() if k not in ("verdict", "attempt")}
                )
            )
        except ValueError:
            raise ValueError("invalid shadow verdict") from None
        return cls(
            report=report,
            attempt=data["attempt"],
            status=data["verdict"]["status"],
            reason=data["verdict"]["reason"],
            failures=failures,
        )


def verdict_document(
    report: ShadowReport, attempt: int, records: list[FailureRecord], error: str
) -> ShadowVerdict:
    return ShadowVerdict(
        report=report,
        attempt=attempt,
        status=verdict_status(records, error),
        reason=error,
        failures=tuple(records),
    )


def selection_summary(report: ShadowReport) -> str:
    lines = ["### Shadow selection (MOR-5324)"]
    for name, tier in (
        ("Python", report.python),
        ("Frontend unit", report.frontend_unit),
        ("Journeys", report.journeys),
        ("Visual", report.visual),
    ):
        if tier.mode == "all":
            lines.append(f"- {name}: `{tier.mode}` ({tier.total} total)")
        elif tier.mode == "none":
            lines.append(f"- {name}: `{tier.mode}` ({tier.reason})")
        else:
            lines.append(
                f"- {name}: `{tier.mode}` ({len(tier.selected)} of {tier.total})"
            )
    return "\n".join(lines) + "\n"


def verdict_summary(document: ShadowVerdict) -> str:
    lines = [
        "### Shadow selection verdict (MOR-5324)",
        f"- Status: `{document.status}`",
    ]
    for name, tier in (
        ("Python", document.report.python),
        ("Frontend unit", document.report.frontend_unit),
        ("Journeys", document.report.journeys),
        ("Visual", document.report.visual),
    ):
        if tier.mode == "all":
            lines.append(f"- {name}: `{tier.mode}` ({tier.total} total)")
        elif tier.mode == "none":
            lines.append(f"- {name}: `{tier.mode}`")
        else:
            lines.append(
                f"- {name}: `{tier.mode}` ({len(tier.selected)} of {tier.total})"
            )
    if document.reason:
        lines.append(f"- Error: {document.reason}")
    failures = document.failures
    outside = sorted(
        {t for f in failures if f.kind == "outside" for t in f.tests}
        or {f.job for f in failures if f.kind == "outside" and not f.tests}
    )
    if outside:
        lines.append(f"- Outside the selection: {', '.join(outside)}")
    else:
        lines.append("- Outside the selection: none")
    for record in failures:
        tests = ", ".join(record.tests) if record.tests else record.detail
        lines.append(f"- {record.kind}: {record.job}: {tests}")
    return "\n".join(lines) + "\n"


def run_verdict(args: argparse.Namespace) -> int:
    repo = args.repo
    classify = _classify()
    try:
        if args.base is not None or args.head is not None:
            if args.base is None or args.head is None:
                raise classify.ClassificationError("--base and --head go together")
            base, head = args.base, args.head
        else:
            if not args.expect_head:
                raise classify.ClassificationError(
                    "verdict needs --base/--head or --expect-head"
                )
            base, head = classify.merge_checkout_endpoints(
                repo, expect_head=args.expect_head
            )
    except classify.ClassificationError as exc:
        print(f"shadow verdict: {exc}", file=sys.stderr)
        return 2
    token = os.environ.get("GITHUB_TOKEN", "")
    repo_name = os.environ.get("GITHUB_REPOSITORY", "")
    run_id = int(os.environ.get("GITHUB_RUN_ID", "0") or 0)
    attempt = int(os.environ.get("GITHUB_RUN_ATTEMPT", "1") or 0)
    pr = int(os.environ.get("GITHUB_PR_NUMBER", "0") or 0)
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    report = make_report(repo, base, head, event="pull_request", pr=pr, run_id=run_id)
    error = ""
    records: list[FailureRecord] = []
    if not token or not repo_name or not run_id:
        error = "missing GITHUB_TOKEN, GITHUB_REPOSITORY or GITHUB_RUN_ID"
    else:
        try:
            jobs = list_run_jobs(api, repo_name, run_id, attempt, token)

            def fetch_log(job_id: int) -> str:
                return download_job_log(api, repo_name, job_id, token)

            records, error = judge(report, jobs, fetch_log)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            error = str(exc)
    document = verdict_document(report, attempt, records, error)
    output = args.output or (repo / "shadow-verdict.json")
    output.write_text(document.to_json() + "\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(verdict_summary(document))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", default="select")
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--base", default=None)
    parser.add_argument("--head", default=None)
    parser.add_argument("--expect-head", default=None)
    parser.add_argument("--event", default="pull_request")
    parser.add_argument("--pr", type=int, default=0)
    parser.add_argument("--run-id", type=int, default=0)
    parser.add_argument("--summary-file", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.command == "verdict":
        return run_verdict(args)

    if args.command != "select":
        parser.error(f"unknown command: {args.command}")
    for name in ("base", "head"):
        value = getattr(args, name)
        if value is None or not SHA_RE.fullmatch(value):
            parser.error(f"--{name} must be an exact lowercase commit SHA")
    report = make_report(
        args.repo,
        args.base,
        args.head,
        event=args.event,
        pr=args.pr,
        run_id=args.run_id,
    )
    print(report.to_json())
    if args.summary_file:
        with args.summary_file.open("a", encoding="utf-8") as summary:
            summary.write(selection_summary(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
