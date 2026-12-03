"""Rebuild the pytest duration baseline from one green quick run's JUnit artifacts."""

from __future__ import annotations

import argparse
import json
import math
import xml.etree.ElementTree as ET
from pathlib import Path

_OUTPUT = Path(__file__).resolve().parents[2] / "tests/fixtures/pytest_durations.json"
_MIN_DURATION = 0.05


def read_durations(paths: list[Path]) -> dict[str, float]:
    durations: dict[str, float] = {}
    for path in paths:
        for case in ET.parse(path).iter("testcase"):
            # Collection skips have no test item or node ID to time.
            if case.attrib["classname"] == "" and case.find("skipped") is not None:
                continue
            # Pytest's xunit2 classname joins the path and optional classes
            # with dots. Core uses test_*.py modules and Test* classes.
            parts = case.attrib["classname"].split(".")
            module = next(
                (
                    i
                    for i in reversed(range(len(parts)))
                    if parts[i].startswith("test_")
                ),
                None,
            )
            if module is None:
                raise ValueError(
                    f"{path}: cannot locate test module in {case.attrib['classname']!r}"
                )
            filename = "/".join(parts[: module + 1]) + ".py"
            nodeid = "::".join([filename, *parts[module + 1 :], case.attrib["name"]])
            seconds = float(case.attrib["time"])
            if not math.isfinite(seconds) or seconds < 0:
                raise ValueError(f"{path}: invalid duration for {nodeid}")
            if nodeid in durations:
                raise ValueError(f"{path}: duplicate node ID {nodeid}")
            durations[nodeid] = seconds
    if not durations:
        raise ValueError("no test cases in the supplied JUnit XML files")
    return durations


def write_durations(durations: dict[str, float], output: Path) -> None:
    rounded = {
        nodeid: round(seconds, 1)
        for nodeid, seconds in durations.items()
        if seconds >= _MIN_DURATION
    }
    output.write_text(
        json.dumps(rounded, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("junit", nargs="+", type=Path, help="pytest-junit-*.xml files")
    parser.add_argument(
        "--output", type=Path, default=_OUTPUT, help="destination JSON file"
    )
    args = parser.parse_args()
    try:
        write_durations(read_durations(args.junit), args.output)
    except (OSError, ET.ParseError, KeyError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
