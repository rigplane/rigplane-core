#!/usr/bin/env python3
"""Report the Python test files a mapped quick run would select (MOR-5324)."""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from dataclasses import asdict, dataclass, fields
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import pre_push_scope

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


@dataclass(frozen=True)
class ShadowReport:
    event: str
    changed: list[str]
    mode: Literal["all", "mapped"]
    reason: str
    tests: list[str]
    total_test_files: int

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2)

    @classmethod
    def parse(cls, source: str) -> ShadowReport:
        data = json.loads(source)
        if not isinstance(data, dict) or data.keys() != {
            field.name for field in fields(cls)
        }:
            raise ValueError("invalid shadow report fields")
        if (
            data["mode"] not in ("all", "mapped")
            or any(not isinstance(data[name], str) for name in ("event", "reason"))
            or type(data["total_test_files"]) is not int
            or any(
                not isinstance(data[name], list)
                or not all(isinstance(value, str) for value in data[name])
                for name in ("changed", "tests")
            )
        ):
            raise ValueError("invalid shadow report field values")
        return cls(**data)


def needs_all(path: str, matches: set[str], test_files: set[str]) -> bool:
    parts = PurePosixPath(path).parts
    return (
        not matches
        or not matches.issubset(test_files)
        or path in {"pyproject.toml", "uv.lock"}
        or parts[0] == ".github"
        or parts[-1] in {"__init__.py", "conftest.py", "_optional_deps.py"}
        or (parts[0] == "tests" and matches != {path})
        or (parts[:2] == ("src", "rigplane") and len(parts) == 3)
        or parts[:2] == ("src", "icom_lan")
    )


def make_report(repo: Path, paths: Iterable[str], *, event: str) -> ShadowReport:
    changed = sorted(set(paths))
    changes = [
        pre_push_scope.Change("M" if (repo / path).is_file() else "D", path)
        for path in changed
    ]
    matches, tests = pre_push_scope.resolve_related_tests(
        repo, changes, include_indirect=True
    )
    test_files = set(tests)
    fallback = [path for path in changed if needs_all(path, matches[path], test_files)]
    if fallback:
        return ShadowReport(
            event, changed, "all", ", ".join(fallback), tests, len(tests)
        )
    selected = sorted({test for related in matches.values() for test in related})
    return ShadowReport(event, changed, "mapped", "path-mapping", selected, len(tests))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--event", default="pull_request")
    parser.add_argument("--summary-file", type=Path)
    args = parser.parse_args(argv)

    report = make_report(
        args.repo,
        changed_paths(args.repo, args.base, args.head),
        event=args.event,
    )
    print(report.to_json())
    if args.summary_file:
        with args.summary_file.open("a", encoding="utf-8") as summary:
            summary.write(
                "### Mapped-test shadow (MOR-5324)\n"
                f"- Mode: `{report.mode}`\n"
                f"- Test files selected: {len(report.tests)} of {report.total_test_files}\n"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
