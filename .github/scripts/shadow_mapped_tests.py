#!/usr/bin/env python3
"""Report the Python test files a mapped quick run would select (MOR-5324)."""

from __future__ import annotations

import argparse
from collections.abc import Iterable
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess

_SPEC = importlib.util.spec_from_file_location(
    "classify_quick_paths", Path(__file__).with_name("classify-quick-paths.py")
)
assert _SPEC and _SPEC.loader
PATHS = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(PATHS)


def changed_paths(repo: Path, base: str, head: str) -> list[str]:
    if not all(PATHS.SHA_RE.fullmatch(sha) for sha in (base, head)):
        raise ValueError("base and head must be exact lowercase commit SHAs")
    # The classify step already made both commits available. Use the same
    # NUL-delimited diff so both sides of a rename are considered.
    diff = subprocess.check_output(
        ["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--"], cwd=repo
    )
    return [os.fsdecode(path) for path in diff.split(b"\0") if path]


def module_reference(parts: tuple[str, ...]) -> re.Pattern[str]:
    package = parts[:-1]
    module = parts[-1].removesuffix(".py")
    if module == "__init__":
        package, module = package[:-1], package[-1]
    dotted_package = re.escape(".".join(package))
    module = re.escape(module)
    return re.compile(
        rf"\b{dotted_package}\.{module}\b"
        rf"|\bfrom\s+{dotted_package}\s+import\s*\(?\s*"
        rf"(?:\w+(?:\s+as\s+\w+)?\s*,\s*)*{module}\b"
    )


def data_reference(path: PurePosixPath) -> re.Pattern[str]:
    names = [path.name]
    if path.parent.name:
        names.append(path.parent.name)
    literals = "|".join(re.escape(name) for name in names)
    return re.compile(rf"(?<![\w-])(?:{literals})(?![\w-])")


def select_tests(
    repo: Path, changed: list[str], tests: list[str]
) -> tuple[str, str, list[str]]:
    selected: set[str] = set()
    references: list[re.Pattern[str]] = []
    for name in changed:
        path = PurePosixPath(name)
        parts = path.parts
        if (
            name in {"pyproject.toml", "uv.lock"}
            or parts[0] == ".github"
            or path.name == "conftest.py"
        ):
            return "all", name, tests
        if parts[0] == "tests":
            if not (path.name.startswith("test_") and path.suffix == ".py"):
                return "all", name, tests
            selected.add(name)
        elif PATHS.is_documentation(name) or parts[0] == "frontend":
            continue
        elif (
            len(parts) >= 4
            and parts[:2] == ("src", "rigplane")
            and path.suffix == ".py"
        ):
            references.append(module_reference(parts[1:]))
        elif (
            parts[0] in {"rigs", "contracts", "profiles", "data", "band-plans"}
            or path.suffix.lower() in PATHS.DOCS_DATA_SUFFIXES
            or name in PATHS.CORE_DOCS_TEST_INPUT_EXACT
        ):
            references.append(data_reference(path))
        else:
            return "all", name, tests

    if not selected and not references:
        return "mapped", "no-python-shards", []

    mapped = []
    for name in tests:
        if name in selected:
            mapped.append(name)
        elif references:
            source = (repo / name).read_text(encoding="utf-8", errors="replace")
            if any(pattern.search(source) for pattern in references):
                mapped.append(name)
    return "mapped", "path-mapping", mapped


def make_report(
    repo: Path, paths: Iterable[str], *, event: str, pr: int, base: str, head: str
) -> dict:
    changed = sorted(set(paths))
    tests = sorted(
        path.relative_to(repo).as_posix()
        for path in (repo / "tests").rglob("test_*.py")
        if path.is_file() and not path.is_symlink()
    )
    mode, reason, selected = select_tests(repo, changed, tests)
    return {
        "event": event,
        "pr": pr,
        "base": base,
        "head": head,
        "changed": changed,
        "mode": mode,
        "reason": reason,
        "tests": selected,
        "total_test_files": len(tests),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--event", default="pull_request")
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--summary-file", type=Path)
    args = parser.parse_args(argv)

    report = make_report(
        args.repo,
        changed_paths(args.repo, args.base, args.head),
        event=args.event,
        pr=args.pr,
        base=args.base,
        head=args.head,
    )
    print(json.dumps(report, indent=2))
    if args.summary_file:
        with args.summary_file.open("a", encoding="utf-8") as summary:
            summary.write(
                "### Mapped-test shadow (MOR-5324)\n"
                f"- Mode: `{report['mode']}`\n"
                f"- Test files selected: {len(report['tests'])} of {report['total_test_files']}\n"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
