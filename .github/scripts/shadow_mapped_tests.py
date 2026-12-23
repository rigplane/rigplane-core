#!/usr/bin/env python3
"""Report the Python test files a mapped quick run would select (MOR-5324)."""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from dataclasses import asdict, dataclass, fields
import importlib.util
import json
from pathlib import Path, PurePosixPath
import re
import sys
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import pre_push_scope

EXCLUDED_MODULES = {"__init__.py", "__main__.py", "conftest.py", "_optional_deps.py"}
CONSUMER_DIRS = ("src", "tests", "rigplane_testkit", "scripts", ".github")


def _classifier():
    """CI's own path classifier (hyphenated file name, so it is loaded by path)."""
    path = Path(__file__).with_name("classify-quick-paths.py")
    spec = importlib.util.spec_from_file_location("_shadow_quick_classify", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@dataclass(frozen=True)
class ShadowReport:
    event: str
    changed: list[str]
    mode: Literal["all", "mapped"]
    reason: str
    tests: list[str]
    total_test_files: int

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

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


def mappable(path: PurePosixPath, test_files: set[str]) -> bool:
    if {"fixtures", "test_fixtures", "test-fixtures"}.intersection(path.parts[:-1]):
        return False
    return path.as_posix() in test_files or (
        path.parts[:2] == ("src", "rigplane")
        and len(path.parts) > 3
        and path.suffix == ".py"
        and path.name not in EXCLUDED_MODULES
    )


def consumers(path: str, sources: dict[str, str]) -> set[str]:
    module = PurePosixPath(path)
    name = re.escape(module.stem)
    patterns = [re.escape(needle) for needle in pre_push_scope._needles(path)]
    if path.startswith("tests/"):
        patterns.append(rf"\b{name}\b")
    else:
        package = re.escape(".".join(module.parts[1:-1]))
        relative = r"\.+(?:\w+\.)*"
        patterns += [
            rf"\bfrom\s+(?:{package}|{relative}\w*)\s+import\s*\(?\s*"
            rf"(?:\w+(?:\s+as\s+\w+)?\s*,\s*)*{name}\b",
            rf"\bfrom\s+{relative}{name}\s+import\b",
        ]
    reference = re.compile("|".join(patterns))
    return {
        file
        for file, source in sources.items()
        if file != path and reference.search(source)
    }


def make_report(repo: Path, paths: Iterable[str], *, event: str) -> ShadowReport:
    changed = sorted(set(paths))
    tests = sorted(
        file.relative_to(repo).as_posix()
        for file in (repo / "tests").rglob("test_*.py")
        if file.is_file() and not file.is_symlink()
    )
    test_files = set(tests)
    sources: dict[str, str] = {}
    fallback = set(changed)
    selected: set[str] = set()
    for path in changed:
        if not mappable(PurePosixPath(path), test_files) or (repo / path).is_symlink():
            continue
        status = "M" if (repo / path).is_file() else "D"
        change = pre_push_scope.Change(status, path)
        direct = set(pre_push_scope.related_tests(repo, [change]))
        if not direct:
            continue
        if not sources:
            sources = {
                file.relative_to(repo).as_posix(): file.read_text(
                    errors="replace", encoding="utf-8"
                )
                for directory in CONSUMER_DIRS
                for file in (repo / directory).rglob("*.py")
                if file.is_file() and not file.is_symlink()
            }
        matches = direct | consumers(path, sources)
        allowed = {path} if path in test_files else test_files
        if matches <= allowed and not any(
            consumers(test, sources) - matches for test in matches - {path}
        ):
            fallback.remove(path)
            selected.update(matches)
    if fallback:
        return ShadowReport(
            event, changed, "all", ", ".join(sorted(fallback)), tests, len(tests)
        )
    return ShadowReport(
        event, changed, "mapped", "path-mapping", sorted(selected), len(tests)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--base", default=None)
    parser.add_argument("--head", default=None)
    parser.add_argument("--merge-checkout", action="store_true")
    parser.add_argument("--expect-head", default=None)
    parser.add_argument("--event", default="pull_request")
    parser.add_argument("--summary-file", type=Path)
    args = parser.parse_args(argv)
    if args.merge_checkout:
        if args.base is not None or args.head is not None:
            parser.error("--merge-checkout cannot be used with --base/--head")
        if args.expect_head is None:
            parser.error("--merge-checkout requires --expect-head")
    else:
        if args.base is None or args.head is None:
            parser.error("--base and --head are required without --merge-checkout")
        if args.expect_head is not None:
            parser.error("--expect-head requires --merge-checkout")

    classifier = _classifier()
    try:
        if args.merge_checkout:
            base, head = classifier.merge_checkout_endpoints(
                args.repo, expect_head=args.expect_head
            )
        else:
            base, head = args.base, args.head
        paths = classifier.changed_paths(args.repo, base=base, head=head)
    except classifier.ClassificationError as exc:
        print(f"mapped-test shadow failed: {exc}", file=sys.stderr)
        return 2
    report = make_report(args.repo, paths, event=args.event)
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
