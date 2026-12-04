#!/usr/bin/env python3
"""Compare the quick mapped-test shadow with actual pytest failures, offline.

Provide expected-runs.json independently of the artifacts. Its keys are
workflow run IDs and its values list every attempt in order, starting at 1.
Each attempt records "conclusion" and "shards" (matrix label to pytest exit
code, or null when unknown). Put the shadow JSON in <run-id>/ or in its
shadow-mapped-tests subdirectory. Extract each shard artifact into
<run-id>/attempt-<number>/shard-pytest-output-<matrix-label>/.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
from typing import NotRequired, TypedDict
import xml.etree.ElementTree as ET

from shadow_mapped_tests import ShadowReport

REPORT = "shadow-mapped-tests.json"
INVENTORY = "expected-runs.json"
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
    cases = list(root.iter("testcase"))
    complete = (
        bool(cases)
        and b"<!--partial:" not in source
        and (
            root.tag == "testsuite"
            or (root.tag == "testsuites" and root.find("testsuite") is not None)
        )
    )
    for case in cases:
        if case.find("failure") is None and case.find("error") is None:
            continue
        file = junit_file(case)
        if file:
            files.add(file)
        else:
            complete = False
    return files, complete


class ShardTiming(TypedDict):
    job_seconds: float
    test_seconds: float


class Attempt(TypedDict):
    conclusion: str
    shards: dict[str, int | None]
    timing: NotRequired[dict[str, ShardTiming | None]]


def parse_shard_timing(value: object) -> ShardTiming | None:
    if not isinstance(value, dict):
        return None
    job = value.get("job_seconds")
    step = value.get("test_seconds")
    if not all(
        type(item) in (int, float) and math.isfinite(item) for item in (job, step)
    ):
        return None
    if not 0 <= step <= job:
        return None
    return {"job_seconds": job, "test_seconds": step}


def read_inventory(directory: Path) -> dict[str, list[Attempt]]:
    runs = json.loads((directory / INVENTORY).read_text(encoding="utf-8"))
    if not isinstance(runs, dict) or not runs:
        raise ValueError(f"{INVENTORY} must be a nonempty object keyed by run ID")
    for run_id, attempts in runs.items():
        if not re.fullmatch(r"[1-9][0-9]*", run_id) or not isinstance(attempts, list):
            raise ValueError(f"invalid run ID or attempts in {INVENTORY}: {run_id!r}")
        for attempt in attempts:
            if (
                not isinstance(attempt, dict)
                or not isinstance(attempt.get("conclusion"), str)
                or not isinstance(attempt.get("shards"), dict)
                or any(
                    shard not in EXPECTED_SHARDS
                    or (code is not None and (type(code) is not int or code < 0))
                    for shard, code in attempt["shards"].items()
                )
            ):
                raise ValueError(f"invalid attempt in {INVENTORY} for run {run_id}")
            timing = attempt.get("timing")
            if isinstance(timing, dict):
                attempt["timing"] = {
                    shard: parse_shard_timing(value) for shard, value in timing.items()
                }
            elif timing is not None:
                attempt["timing"] = {}
    return runs


def read_report(run: Path) -> ShadowReport | None:
    paths = [run / REPORT, run / "shadow-mapped-tests" / REPORT]
    present = [path for path in paths if path.is_file()]
    if len(present) != 1:
        return None
    try:
        report = ShadowReport.parse(present[0].read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return report if report.event == "pull_request" else None


def shard_evidence(directory: Path, exit_code: int | None) -> tuple[set[str], bool]:
    failures: set[str] = set()
    for path in sorted(directory.glob("pytest-failures-*.txt")):
        files, _ = text_failures(path)
        failures.update(files)

    xmls = sorted(directory.glob("pytest-junit-*.xml"))
    for path in xmls:
        files, complete = junit_failures(path)
        failures.update(files)
        if len(xmls) == 1 and complete:
            return failures, (exit_code == 0 and not failures) or (
                exit_code == 1 and bool(files)
            )
    return failures, False


def run_evidence(run: Path, attempts: list[Attempt]) -> tuple[set[str], bool]:
    failures: set[str] = set()
    complete = bool(attempts) and set(attempts[0]["shards"]) == set(EXPECTED_SHARDS)
    for number, attempt in enumerate(attempts, start=1):
        complete &= bool(attempt["shards"]) and attempt["conclusion"] in {
            "success",
            "failure",
        }
        attempt_dir = run / f"attempt-{number}"
        artifacts = {
            path.name.removeprefix("shard-pytest-output-")
            for path in attempt_dir.glob("shard-pytest-output-*")
            if path.is_dir()
        }
        for shard in set(attempt["shards"]) | (artifacts & set(EXPECTED_SHARDS)):
            directory = attempt_dir / f"shard-pytest-output-{shard}"
            files, shard_complete = shard_evidence(
                directory, attempt["shards"].get(shard)
            )
            failures.update(files)
            complete &= shard_complete
    return failures, complete


def estimated_savings(
    run: Path, attempts: list[Attempt], report: ShadowReport
) -> float | None:
    """Estimate seconds saved in shard jobs, keeping their fixed costs intact."""
    total = 0.0
    for number, attempt in enumerate(attempts, start=1):
        timings = attempt.get("timing")
        if not isinstance(timings, dict):
            return None
        for shard in attempt["shards"]:
            timing = timings.get(shard)
            if timing is None:
                return None
            step = timing["test_seconds"]
            directory = run / f"attempt-{number}" / f"shard-pytest-output-{shard}"
            xmls = list(directory.glob("pytest-junit-*.xml"))
            if len(xmls) != 1:
                return None
            try:
                cases = ET.parse(xmls[0]).getroot().iter("testcase")
                selected = all_cases = 0.0
                for case in cases:
                    file = junit_file(case)
                    duration = float(case.get("time", ""))
                    if not file or not math.isfinite(duration) or duration < 0:
                        return None
                    all_cases += duration
                    if file in report.tests:
                        selected += duration
            except (OSError, ET.ParseError, ValueError):
                return None
            if all_cases <= 0:
                return None
            total += step * (1 - selected / all_cases)
    return total


def ratio(part: int, whole: int, unit: str = "") -> str:
    if not whole:
        return f"{part}/{whole}{unit} (n/a)"
    return f"{part}/{whole}{unit} ({part / whole:.1%})"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    try:
        runs = read_inventory(args.directory)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    mapped_runs = missed_runs = missed_files = selected_total = available_total = (
        unknown_runs
    ) = missing_shadow = 0
    savings_seconds = 0.0
    timing_runs = 0
    for run_id, attempts in sorted(runs.items()):
        run = args.directory / run_id
        report = read_report(run)
        failures, complete = run_evidence(run, attempts)

        mode = report.mode if report else "missing shadow"
        mapped_runs += mode == "mapped"
        missing_shadow += report is None
        missed = (
            failures.difference(report.tests) if report and mode == "mapped" else set()
        )
        missed_files += len(missed)
        missed_runs += bool(missed)
        unknown_runs += not complete or report is None
        if complete and report:
            selected_total += len(report.tests)
            available_total += report.total_test_files
            estimate = estimated_savings(run, attempts, report)
            if estimate is not None:
                savings_seconds += estimate
                timing_runs += 1

        failing = ", ".join(sorted(failures)) or ("none" if complete else "unknown")
        covered = "unknown"
        if complete and report:
            covered = "no" if missed else "yes"
        print(f"{run_id} {mode} | failing files: {failing} | covered: {covered}")

    print(
        f"Would have missed: {missed_files} test file(s) across {missed_runs} run(s)"
        " (lower bound)"
    )
    print(f"Runs with unknown coverage: {unknown_runs}/{len(runs)}")
    print(f"Runs with missing or invalid shadow: {missing_shadow}")
    print(f"Mapped mode: {ratio(mapped_runs, len(runs), ' runs')}")
    print(f"Selected test-file share: {ratio(selected_total, available_total)}")
    savings = f"{savings_seconds / 60:.1f}" if timing_runs else "unknown"
    print(
        f"Estimated shard runner-minutes saved: {savings}"
        f" ({timing_runs}/{len(runs)} runs with complete timing; excludes shadow overhead)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
