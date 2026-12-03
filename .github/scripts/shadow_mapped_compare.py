#!/usr/bin/env python3
"""Compare the quick mapped-test shadow with actual pytest failures, offline.

Put each run in its own directory, with the shadow JSON either directly in
that directory or in its shadow-mapped-tests artifact subdirectory. Keep the
pytest-failures-*.txt and pytest-junit-*.xml files under the same run, directly
or in shard-pytest-output-* subdirectories. Alternatively put failures.txt
in the run directory with one failing node ID per line (empty for a pass).
Coverage requires completed XML from each quick Python matrix leg or a
consolidated failures.txt. For flattened artifacts, keep the full matrix
label in each XML filename. The file-share proxy uses runs with failure evidence.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from shadow_mapped_tests import ShadowReport

REPORT = "shadow-mapped-tests.json"
EXPECTED_SHARDS = ("1", "2", "3", "4", "5", "6", "7", "1-py3.12", "1-py3.13")
NODE_FILE = re.compile(r"(?:^|/)(tests/[^\r\n]+?\.py)(?:::|$)")


def node_file(nodeid: str) -> str | None:
    match = NODE_FILE.search(nodeid.strip().replace("\\", "/"))
    return match[1] if match else None


def text_failures(path: Path) -> tuple[set[str], bool]:
    files: set[str] = set()
    complete = True
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            complete &= not line.startswith("# TRUNCATED:")
            continue
        # The durable shard plugin prefixes node IDs with the pytest phase.
        nodeid = re.sub(r"^(?:setup|call|teardown|FAILED|ERROR|\?)\s+", "", line)
        file = node_file(nodeid.partition(" - ")[0])
        if file:
            files.add(file)
        else:
            complete = False
    return files, complete


def junit_file(case: ET.Element) -> str | None:
    # Pytest's legacy format and the durable partial XML can contain a path.
    # xunit2 uses a dotted classname, or a dotted name for collection errors.
    for attribute in ("file", "classname", "name"):
        value = case.get(attribute, "")
        file = node_file(value)
        if file:
            return file
        parts = value.split(".")
        if parts[0] == "tests":
            for index, part in enumerate(parts[1:], start=1):
                if part.startswith("test_"):
                    return "/".join(parts[: index + 1]) + ".py"
    return None


def junit_failures(path: Path) -> tuple[set[str], bool]:
    source = path.read_bytes()
    try:
        root = ET.fromstring(source)
    except ET.ParseError:
        return set(), False
    files: set[str] = set()
    complete = b"<!--partial:" not in source and (
        root.tag == "testsuite"
        or (root.tag == "testsuites" and root.find("testsuite") is not None)
    )
    for case in root.iter("testcase"):
        if case.find("failure") is None and case.find("error") is None:
            continue
        file = junit_file(case)
        if file:
            files.add(file)
        else:
            complete = False
    return files, complete


def failure_sources(run: Path) -> list[Path]:
    paths = [run / "failures.txt"] if (run / "failures.txt").is_file() else []
    for directory in [run, *sorted(run.glob("shard-pytest-output-*"))]:
        paths.extend(sorted(directory.glob("pytest-failures-*.txt")))
        paths.extend(sorted(directory.glob("pytest-junit-*.xml")))
    return paths


def junit_shard(run: Path, source: Path) -> str:
    filename_label = source.stem.removeprefix("pytest-junit-")
    if source.parent == run:
        return filename_label
    matrix_label = source.parent.name.removeprefix("shard-pytest-output-")
    if filename_label in {matrix_label, matrix_label.partition("-")[0]}:
        return matrix_label
    return ""


def ratio(part: int, whole: int, unit: str = "") -> str:
    if not whole:
        return f"{part}/{whole}{unit} (n/a)"
    return f"{part}/{whole}{unit} ({part / whole:.1%})"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    reports = sorted(args.directory.rglob(REPORT))
    if not reports:
        parser.error(f"no {REPORT} files under {args.directory}")

    mapped_runs = missed_runs = missed_files = selected_total = available_total = (
        unknown_runs
    ) = 0
    for path in reports:
        report = ShadowReport.parse(path.read_text(encoding="utf-8"))
        run = path.parent
        if run.name == "shadow-mapped-tests":
            run = run.parent
        mode = report.mode
        mapped_runs += mode == "mapped"

        sources = failure_sources(run)
        consolidated = False
        completed_shards: set[str] = set()
        failures: set[str] = set()
        for source in sources:
            reader = junit_failures if source.suffix == ".xml" else text_failures
            files, source_complete = reader(source)
            failures.update(files)
            if source_complete and source.suffix == ".xml":
                completed_shards.add(junit_shard(run, source))
            elif source == run / "failures.txt":
                consolidated = source_complete
        complete = consolidated or completed_shards.issuperset(EXPECTED_SHARDS)

        missed = failures.difference(report.tests) if mode == "mapped" else set()
        missed_files += len(missed)
        missed_runs += bool(missed)
        unknown_runs += not complete
        if sources:
            selected_total += len(report.tests)
            available_total += report.total_test_files

        failing = ", ".join(sorted(failures)) or ("none" if complete else "unknown")
        covered = ("no" if missed else "yes") if complete else "unknown"
        print(
            f"{run.relative_to(args.directory)} {mode} | failing files: {failing} | covered: {covered}"
        )

    print(f"Would have missed: {missed_files} test file(s) across {missed_runs} run(s)")
    print(f"Runs with missing or incomplete failure evidence: {unknown_runs}")
    print(f"Mapped mode: {ratio(mapped_runs, len(reports), ' runs')}")
    print(f"Selected test-file share: {ratio(selected_total, available_total)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
