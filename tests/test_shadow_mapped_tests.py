"""Contract tests for the temporary quick mapped-test observation."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MAPPER = load_script("shadow_mapped_tests")
COMPARE = load_script("shadow_mapped_compare")


def write(root: Path, path: str, content: str = "") -> None:
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content, encoding="utf-8")


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    write(tmp_path, "tests/test_z.py", 'TARGET = "rigplane.core.civ"')
    write(
        tmp_path,
        "tests/sub/test_a.py",
        "from rigplane.core import (\n    types, civ as cat,\n)",
    )
    write(tmp_path, "tests/test_b.py", "from rigplane.core import civ_extra")
    write(tmp_path, "tests/test_c.py", 'ROOT = Path("rigs")')
    write(tmp_path, "tests/support.py", "from rigplane.core import civ")
    return tmp_path


def shadow(repo: Path, *changed: str) -> dict:
    return MAPPER.make_report(
        repo, changed, event="pull_request", pr=17, base="a" * 40, head="b" * 40
    )


def test_module_matches_imports_and_dotted_references_in_sorted_order(
    checkout: Path,
) -> None:
    report = shadow(checkout, "src/rigplane/core/civ.py")
    assert report["mode"] == "mapped"
    assert report["tests"] == ["tests/sub/test_a.py", "tests/test_z.py"]
    assert report["total_test_files"] == 4


def test_package_init_and_data_references(checkout: Path) -> None:
    assert shadow(checkout, "src/rigplane/core/__init__.py")["tests"] == [
        "tests/sub/test_a.py",
        "tests/test_b.py",
        "tests/test_z.py",
    ]
    assert shadow(checkout, "rigs/ic705.toml")["tests"] == ["tests/test_c.py"]


def test_changed_test_maps_to_itself(checkout: Path) -> None:
    assert shadow(checkout, "tests/test_z.py")["tests"] == ["tests/test_z.py"]
    assert shadow(checkout, "tests/test_deleted.py")["tests"] == []


@pytest.mark.parametrize(
    "path",
    [
        "pyproject.toml",
        "uv.lock",
        ".github/workflows/quick.yml",
        "other/script.py",
        "tests/support.py",
        "tests/fixtures/example.json",
        "frontend/conftest.py",
    ],
)
def test_global_or_unplaced_change_falls_back_to_all(checkout: Path, path: str) -> None:
    report = shadow(checkout, path)
    assert report["mode"] == "all"
    assert report["reason"] == path
    assert len(report["tests"]) == report["total_test_files"] == 4


@pytest.mark.parametrize(
    "paths", [("docs/guide/new.md",), ("frontend/src/new.ts", "README.md")]
)
def test_no_python_shards_maps_to_empty(checkout: Path, paths: tuple[str, ...]) -> None:
    report = shadow(checkout, *paths)
    assert report["mode"] == "mapped"
    assert report["tests"] == []


def test_report_is_deterministic(checkout: Path) -> None:
    paths = ["tests/test_c.py", "src/rigplane/core/civ.py", "tests/test_c.py"]
    report = shadow(checkout, *paths)
    assert report == shadow(checkout, *reversed(paths))
    assert report["changed"] == ["src/rigplane/core/civ.py", "tests/test_c.py"]
    assert report["tests"] == [
        "tests/sub/test_a.py",
        "tests/test_c.py",
        "tests/test_z.py",
    ]


def test_compare_joins_run_artifacts_and_reports_misses(checkout: Path, capsys) -> None:
    mapped = shadow(checkout, "src/rigplane/core/civ.py")
    all_tests = shadow(checkout, "pyproject.toml")
    for run, report in [
        ("100", mapped),
        ("101", all_tests),
        ("102", mapped),
        ("103", mapped),
    ]:
        write(
            checkout,
            f"runs/{run}/shadow-mapped-tests/shadow-mapped-tests.json",
            json.dumps(report),
        )
    write(
        checkout,
        "runs/100/shard-pytest-output-1/pytest-failures-1.txt",
        "call tests/test_z.py::test_x\n",
    )
    write(
        checkout,
        "runs/100/shard-pytest-output-2/pytest-junit-2.xml",
        '<testsuites><testsuite><testcase classname="tests.test_b.TestGroup" name="test_y">'
        '<failure /></testcase><testcase classname="tests.test_c" name="test_pass" />'
        "</testsuite></testsuites>",
    )
    write(checkout, "runs/101/failures.txt", "tests/test_c.py::test_x[param]\n")
    write(checkout, "runs/102/failures.txt")

    assert COMPARE.main([str(checkout / "runs")]) == 0
    output = capsys.readouterr().out
    assert (
        "100 mapped | failing files: tests/test_b.py, tests/test_z.py | covered: no"
        in output
    )
    assert "101 all | failing files: tests/test_c.py | covered: yes" in output
    assert "102 mapped | failing files: none | covered: yes" in output
    assert "103 mapped | failing files: unknown | covered: unknown" in output
    assert "Would have missed: 1 test file(s) across 1 run(s)" in output
    assert "Mapped mode: 3/4 runs (75.0%)" in output
    assert "Selected test-file share: 8/12 (66.7%)" in output


def test_compare_reads_collection_errors_and_partial_shard_records(
    checkout: Path,
) -> None:
    write(
        checkout,
        "pytest-junit-1.xml",
        "<testsuite><!--partial: runner killed-->"
        '<testcase classname="tests/test_b.py" name="test_x"><failure /></testcase>'
        '<testcase classname="" name="tests.sub.test_a"><error /></testcase>'
        "</testsuite>",
    )
    write(
        checkout,
        "pytest-failures-1.txt",
        "# TRUNCATED: 1 oldest failure\nsetup tests/test_b.py::test_x\n",
    )

    assert COMPARE.junit_failures(checkout / "pytest-junit-1.xml") == (
        {"tests/sub/test_a.py", "tests/test_b.py"},
        False,
    )
    assert COMPARE.text_failures(checkout / "pytest-failures-1.txt") == (
        {"tests/test_b.py"},
        False,
    )
