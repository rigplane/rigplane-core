"""Contract tests for the temporary quick mapped-test observation."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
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
    write(tmp_path, "tests/test_c.py", 'PROFILE = Path("rigs/ic705.toml")')
    return tmp_path


def shadow(repo: Path, *changed: str) -> MAPPER.ShadowReport:
    return MAPPER.make_report(repo, changed, event="pull_request")


def test_module_matches_imports_and_dotted_references_in_sorted_order(
    checkout: Path,
) -> None:
    report = shadow(checkout, "src/rigplane/core/civ.py")
    assert report.mode == "mapped"
    assert report.tests == ["tests/sub/test_a.py", "tests/test_z.py"]
    assert report.total_test_files == 4


def test_package_init_and_data_references(checkout: Path) -> None:
    assert shadow(checkout, "src/rigplane/core/__init__.py").mode == "all"
    assert shadow(checkout, "rigs/ic705.toml").tests == ["tests/test_c.py"]


def test_changed_test_maps_to_itself(checkout: Path) -> None:
    assert shadow(checkout, "tests/test_z.py").tests == ["tests/test_z.py"]
    assert shadow(checkout, "tests/test_deleted.py").mode == "all"


def test_shadow_and_pre_push_use_the_same_resolver(checkout: Path, monkeypatch) -> None:
    scope = MAPPER.pre_push_scope
    path = "src/rigplane/core/civ.py"
    test = "tests/test_b.py"
    calls = []

    def resolve(root, changes, *, include_indirect=False):
        calls.append((root, [change.path for change in changes], include_indirect))
        return {path: {test}}, [test]

    monkeypatch.setattr(scope, "resolve_related_tests", resolve)
    assert scope.related_tests(checkout, [scope.Change("M", path)]) == [test]
    assert shadow(checkout, path).tests == [test]
    assert calls == [(checkout, [path], False), (checkout, [path], True)]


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
    assert report.mode == "all"
    assert report.reason == path
    assert len(report.tests) == report.total_test_files == 4


@pytest.mark.parametrize(
    "path",
    ["src/rigplane/core/unmatched.py", "docs/guide/new.md", "frontend/src/new.ts"],
)
def test_one_unmatched_path_forces_all(checkout: Path, path: str) -> None:
    report = shadow(checkout, "src/rigplane/core/civ.py", path)
    assert (report.mode, report.reason) == ("all", path)
    assert len(report.tests) == report.total_test_files == 4


def test_compatibility_import_falls_back_even_with_a_direct_match(
    checkout: Path,
) -> None:
    shim = "src/rigplane/old_civ.py"
    canonical = "src/rigplane/core/civ.py"
    write(checkout, shim, "import rigplane.core.civ as _canonical")
    write(checkout, "tests/test_b.py", "import rigplane.old_civ")
    for path in (shim, canonical):
        report = shadow(checkout, path)
        assert (report.mode, report.reason) == ("all", path)


def test_shared_optional_dependency_falls_back_with_a_direct_match(
    checkout: Path,
) -> None:
    path = "src/rigplane/core/_optional_deps.py"
    write(checkout, "tests/test_b.py", "import rigplane.core._optional_deps")
    report = shadow(checkout, path)
    assert (report.mode, report.reason) == ("all", path)


@pytest.mark.parametrize("module", ["support", "test_support"])
def test_imported_test_helper_falls_back(checkout: Path, module: str) -> None:
    path = f"tests/{module}.py"
    write(checkout, path, "def helper(): pass")
    write(checkout, "tests/test_b.py", f"from tests.{module} import helper")
    report = shadow(checkout, path)
    assert (report.mode, report.reason) == ("all", path)


@pytest.mark.parametrize(
    ("consumer", "source"),
    [
        ("tests/support.py", "from rigplane.core import civ"),
        ("src/rigplane/core/consumer.py", "from .civ import decode"),
    ],
)
def test_indirect_source_consumer_forces_all(
    checkout: Path, consumer: str, source: str
) -> None:
    path = "src/rigplane/core/civ.py"
    write(checkout, consumer, source)
    report = shadow(checkout, path)
    assert (report.mode, report.reason) == ("all", path)


def test_report_is_deterministic(checkout: Path) -> None:
    paths = ["tests/test_c.py", "src/rigplane/core/civ.py", "tests/test_c.py"]
    report = shadow(checkout, *paths)
    assert report == shadow(checkout, *reversed(paths))
    assert report.changed == ["src/rigplane/core/civ.py", "tests/test_c.py"]
    assert report.tests == [
        "tests/sub/test_a.py",
        "tests/test_c.py",
        "tests/test_z.py",
    ]


def test_report_round_trip_pins_artifact_fields_and_types(checkout: Path) -> None:
    report = shadow(checkout, "src/rigplane/core/civ.py")
    source = report.to_json()
    fields = json.loads(source)
    assert {name: type(value) for name, value in fields.items()} == {
        "event": str,
        "changed": list,
        "mode": str,
        "reason": str,
        "tests": list,
        "total_test_files": int,
    }
    assert COMPARE.ShadowReport is MAPPER.ShadowReport
    assert MAPPER.ShadowReport.parse(source) == report
    for invalid in (
        {"pr": 17},
        {"tests": [1]},
        {"total_test_files": True},
        {"mode": "other"},
    ):
        with pytest.raises(ValueError):
            MAPPER.ShadowReport.parse(json.dumps(fields | invalid))


def test_quick_shadow_is_bounded_and_does_not_gate_other_jobs() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/quick.yml").read_text())["jobs"]
    classify = jobs["classify"]
    record = next(
        step for step in classify["steps"] if step.get("id") == "shadow-mapped"
    )
    upload = next(
        step
        for step in classify["steps"]
        if step.get("with", {}).get("name") == "shadow-mapped-tests"
    )
    pr_only = "github.event_name == 'pull_request'"
    assert record["if"] == pr_only
    assert upload["if"] == f"{pr_only} && steps.shadow-mapped.outcome == 'success'"
    for step in (record, upload):
        assert step["continue-on-error"] is True
        assert step["timeout-minutes"] == 1
    assert (
        "timeout 20s python3 -B .github/scripts/shadow_mapped_tests.py" in record["run"]
    )
    assert '--summary-file "$GITHUB_STEP_SUMMARY"' in record["run"]
    assert '> "$RUNNER_TEMP/shadow-mapped-tests.json"' in record["run"]
    assert "GITHUB_OUTPUT" not in record["run"]
    assert "PR_NUMBER" not in record["env"]
    assert "--pr " not in record["run"]
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert upload["with"]["path"] == "${{ runner.temp }}/shadow-mapped-tests.json"
    assert classify["outputs"] == {
        name: f"${{{{ steps.paths.outputs.{name} }}}}"
        for name in ("core", "frontend", "ci", "docs", "web")
    } | {"reuse": "${{ steps.reuse.outputs.reuse }}"}
    other_jobs = {name: job for name, job in jobs.items() if name != "classify"}
    assert "shadow-mapped" not in yaml.safe_dump(other_jobs)
    other_steps = [step for step in classify["steps"] if step not in (record, upload)]
    assert "shadow-mapped" not in yaml.safe_dump(other_steps)
    assert (
        tuple(map(str, jobs["quick-python-tests"]["strategy"]["matrix"]["shard"]))
        == COMPARE.EXPECTED_SHARDS
    )
    assert any(
        step.get("if") == "needs.classify.outputs.ci == 'true'"
        and "pytest --noconftest" in step.get("run", "")
        and "tests/test_shadow_mapped_tests.py" in step["run"]
        for step in jobs["quick-python"]["steps"]
    )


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
            report.to_json(),
        )
    write(
        checkout,
        "runs/100/shard-pytest-output-1/pytest-failures-1.txt",
        "call tests/test_z.py::test_x\n",
    )
    for shard in COMPARE.EXPECTED_SHARDS:
        write(
            checkout,
            f"runs/100/shard-pytest-output-{shard}/pytest-junit-{shard.split('-')[0]}.xml",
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


@pytest.mark.parametrize("durable_text", [False, True])
def test_compare_reports_unknown_when_a_shard_has_no_completed_xml(
    checkout: Path, capsys, durable_text: bool
) -> None:
    report = shadow(checkout, "src/rigplane/core/civ.py")
    write(checkout, "runs/100/shadow-mapped-tests.json", report.to_json())
    for shard in COMPARE.EXPECTED_SHARDS[:-1]:
        write(
            checkout,
            f"runs/100/shard-pytest-output-{shard}/pytest-junit-{shard.split('-')[0]}.xml",
            '<testsuite><testcase classname="tests.test_b" name="test_x"><failure /></testcase></testsuite>',
        )
    if durable_text:
        shard = COMPARE.EXPECTED_SHARDS[-1]
        write(
            checkout,
            f"runs/100/shard-pytest-output-{shard}/pytest-failures-{shard}.txt",
            "call tests/test_z.py::test_x\n",
        )

    assert COMPARE.main([str(checkout / "runs")]) == 0
    output = capsys.readouterr().out
    files = "tests/test_b.py, tests/test_z.py" if durable_text else "tests/test_b.py"
    assert f"100 mapped | failing files: {files} | covered: unknown" in output
    assert "Would have missed: 1 test file(s) across 1 run(s)" in output
    assert "Runs with missing or incomplete failure evidence: 1" in output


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
