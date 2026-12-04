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
    inputs = ["rigs/_ctcss_tables_v1.toml", "scripts/local-ci.sh"]
    write(tmp_path, "tests/test_c.py", repr(inputs))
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


def test_changed_test_maps_to_itself(checkout: Path) -> None:
    report = shadow(checkout, "tests/test_z.py")
    assert (report.mode, report.tests) == ("mapped", ["tests/test_z.py"])
    assert shadow(checkout, "tests/test_deleted.py").mode == "all"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/rigplane/core/civ.py", ["tests/test_z.py"]),
        ("tests/test_z.py", ["tests/test_z.py"]),
        ("rigs/_ctcss_tables_v1.toml", ["tests/test_c.py"]),
        ("scripts/local-ci.sh", ["tests/test_c.py"]),
    ],
)
def test_pre_push_related_tests_keep_original_selection(
    checkout: Path, path: str, expected: list[str]
) -> None:
    scope = MAPPER.pre_push_scope
    assert scope.related_tests(checkout, [scope.Change("M", path)]) == expected


def test_module_requires_a_match_from_pre_push_resolver(checkout: Path) -> None:
    write(checkout, "tests/test_z.py")  # Leave only the from-import match.
    path = "src/rigplane/core/civ.py"
    report = shadow(checkout, "tests/test_c.py", path)
    assert (report.mode, report.reason) == ("all", path)
    assert len(report.tests) == report.total_test_files == 4


@pytest.mark.parametrize(
    "path",
    [
        "pyproject.toml",
        "uv.lock",
        ".github/workflows/quick.yml",
        "rigs/_ctcss_tables_v1.toml",
        "scripts/local-ci.sh",
        "contracts/schema.json",
        "other/script.py",
        "src/rigplane/core/__init__.py",
        "src/rigplane/core/data.json",
        "tests/fixtures/test_input.py",
        "tests/conftest.py",
    ],
)
def test_global_or_unplaced_change_falls_back_to_all(checkout: Path, path: str) -> None:
    write(checkout, path)
    report = shadow(checkout, path)
    assert report.mode == "all"
    assert report.reason == path
    assert len(report.tests) == report.total_test_files


def test_compatibility_and_optional_imports_fall_back(checkout: Path) -> None:
    shim = "src/rigplane/old_civ.py"
    canonical = "src/rigplane/core/civ.py"
    optional = "src/rigplane/core/_optional_deps.py"
    write(checkout, shim, "import rigplane.core.civ as _canonical")
    write(
        checkout,
        "tests/test_b.py",
        "import rigplane.old_civ, rigplane.core._optional_deps",
    )
    for path in (shim, canonical, optional):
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
        ("tests/test_b.py", "from tests.test_z import TARGET"),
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
    assert "\n" not in source  # The workflow writes it as a single job-output value.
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
    record = next(s for s in classify["steps"] if s.get("id") == "shadow-mapped")
    upload_job = jobs["shadow-mapped-upload"]
    write_report, upload = upload_job["steps"]
    pr_only = "github.event_name == 'pull_request'"
    assert record["if"] == upload_job["if"] == pr_only
    assert record["continue-on-error"] is upload_job["continue-on-error"] is True
    assert record["timeout-minutes"] == 1
    assert upload_job["timeout-minutes"] == 3
    assert upload_job["runs-on"] == ["self-hosted", "Linux", "light"]
    assert upload_job["needs"] == "classify"
    script = ".github/scripts/shadow_mapped_tests.py"
    assert f"timeout 20s python3 -B {script}" in record["run"]
    assert '--summary-file "$GITHUB_STEP_SUMMARY"' in record["run"]
    assert 'printf \'report=%s\\n\' "$report" >> "$GITHUB_OUTPUT"' in record["run"]
    assert write_report["env"] == {
        "SHADOW_REPORT": "${{ needs.classify.outputs.shadow_report }}"
    }
    assert (
        '"$SHADOW_REPORT" > "$RUNNER_TEMP/shadow-mapped-tests.json"'
        in write_report["run"]
    )
    assert upload["if"] == "needs.classify.outputs.shadow_report != ''"
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert upload["with"]["name"] == "shadow-mapped-tests"
    assert upload["with"]["path"] == "${{ runner.temp }}/shadow-mapped-tests.json"
    outputs = classify["outputs"]
    assert outputs["shadow_report"] == "${{ steps.shadow-mapped.outputs.report }}"
    other_names = jobs.keys() - {"classify", "shadow-mapped-upload"}
    other_jobs = yaml.safe_dump({name: jobs[name] for name in other_names})
    assert "shadow-mapped" not in other_jobs and "shadow_report" not in other_jobs
    assert "actions/upload-artifact" not in yaml.safe_dump(classify["steps"])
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


def write_junit(root: Path, attempt: str, shard: str, *, failed: bool = False) -> None:
    result = "<failure />" if failed else ""
    write(
        root,
        f"{attempt}/shard-pytest-output-{shard}/pytest-junit-{shard.split('-')[0]}.xml",
        '<testsuites><testsuite><testcase classname="tests.test_b.TestGroup" name="test_y">'
        f"{result}</testcase></testsuite></testsuites>",
    )


@pytest.mark.parametrize("initial_evidence", ["xml", "durable", "missing"])
def test_compare_keeps_initial_failure_after_green_retry(
    checkout: Path, capsys, initial_evidence: str
) -> None:
    root = checkout / "runs"
    initial_shards = dict.fromkeys(COMPARE.EXPECTED_SHARDS, 0)
    initial_shards["5"] = 1
    write(
        root,
        "expected-runs.json",
        json.dumps(
            {
                "100": [
                    {"conclusion": "failure", "shards": initial_shards},
                    {"conclusion": "success", "shards": {"5": 0}},
                ]
            }
        ),
    )
    report = shadow(checkout, "src/rigplane/core/civ.py")
    write(root, "100/shadow-mapped-tests/shadow-mapped-tests.json", report.to_json())
    for shard in COMPARE.EXPECTED_SHARDS:
        if shard != "5" or initial_evidence == "xml":
            write_junit(root, "100/attempt-1", shard, failed=shard == "5")
    if initial_evidence == "durable":
        write(
            root,
            "100/attempt-1/shard-pytest-output-5/pytest-failures-5.txt",
            "call tests/test_b.py::test_y\n",
        )
    write_junit(root, "100/attempt-2", "5")

    assert COMPARE.main([str(root)]) == 0
    output = capsys.readouterr().out
    complete = initial_evidence == "xml"
    coverage = "no" if complete else "unknown"
    failing = "unknown" if initial_evidence == "missing" else "tests/test_b.py"
    misses = int(initial_evidence != "missing")
    assert f"100 mapped | failing files: {failing} | covered: {coverage}" in output
    assert f"Would have missed: {misses} test file(s) across {misses} run(s)" in output
    assert "Mapped mode: 1/1 runs (100.0%)" in output
    assert f"Runs with unknown coverage: {int(not complete)}/1" in output
    share = "2/4 (50.0%)" if complete else "0/0 (n/a)"
    assert f"Selected test-file share: {share}" in output


def test_compare_treats_retry_without_shard_jobs_as_unknown(
    checkout: Path, capsys
) -> None:
    root = checkout / "runs"
    initial_shards = dict.fromkeys(COMPARE.EXPECTED_SHARDS, 0)
    initial_shards["5"] = 1
    write(
        root,
        "expected-runs.json",
        json.dumps(
            {
                "100": [
                    {"conclusion": "failure", "shards": initial_shards},
                    {"conclusion": "success", "shards": {}},
                ]
            }
        ),
    )
    report = shadow(checkout, "src/rigplane/core/civ.py")
    write(root, "100/shadow-mapped-tests.json", report.to_json())
    for shard in COMPARE.EXPECTED_SHARDS:
        write_junit(root, "100/attempt-1", shard, failed=shard == "5")

    assert COMPARE.main([str(root)]) == 0
    output = capsys.readouterr().out
    assert "100 mapped | failing files: tests/test_b.py | covered: unknown" in output
    assert "Would have missed: 1 test file(s) across 1 run(s)" in output
    assert "Runs with unknown coverage: 1/1" in output
    assert "Selected test-file share: 0/0 (n/a)" in output


def test_compare_keeps_failure_artifact_without_job_metadata(
    checkout: Path, capsys
) -> None:
    root = checkout / "runs"
    write(
        root,
        "expected-runs.json",
        json.dumps(
            {
                "100": [
                    {"conclusion": "failure", "shards": {}},
                    {"conclusion": "success", "shards": {"5": 0}},
                ]
            }
        ),
    )
    write(
        root,
        "100/shadow-mapped-tests.json",
        shadow(checkout, "src/rigplane/core/civ.py").to_json(),
    )
    write(
        root,
        "100/attempt-1/shard-pytest-output-5/pytest-failures-5.txt",
        "call tests/test_b.py::test_y\n",
    )
    write_junit(root, "100/attempt-2", "5")
    assert COMPARE.main([str(root)]) == 0
    output = capsys.readouterr().out
    assert "100 mapped | failing files: tests/test_b.py | covered: unknown" in output
    assert "Would have missed: 1 test file(s) across 1 run(s)" in output
    assert "Runs with unknown coverage: 1/1" in output


@pytest.mark.parametrize("missing_timing", ["no", "missing", "invalid"])
def test_compare_estimates_savings_per_shard_with_fixed_costs(
    checkout: Path, capsys, missing_timing: str
) -> None:
    root = checkout / "runs"
    shards = dict.fromkeys(COMPARE.EXPECTED_SHARDS, 0)
    timing = {shard: {"job_seconds": 40, "test_seconds": 20} for shard in shards}
    if missing_timing == "missing":
        del timing["5"]
    elif missing_timing == "invalid":
        timing["5"] = {"job_duration_seconds": 40, "test_seconds": 20}
    write(
        root,
        "expected-runs.json",
        json.dumps(
            {"100": [{"conclusion": "success", "shards": shards, "timing": timing}]}
        ),
    )
    report = shadow(checkout, "src/rigplane/core/civ.py")
    write(root, "100/shadow-mapped-tests.json", report.to_json())
    for shard in shards:
        write(
            root,
            f"100/attempt-1/shard-pytest-output-{shard}/pytest-junit-1.xml",
            '<testsuite><testcase classname="tests.test_z" name="test_x" time="10"/>'
            '<testcase classname="tests.test_b" name="test_y" time="30"/></testsuite>',
        )
    assert COMPARE.main([str(root)]) == 0
    output = capsys.readouterr().out
    # Each shard keeps its 20s fixed cost and one quarter of its 20s test step.
    expected = "2.0 (1/1" if missing_timing == "no" else "unknown (0/1"
    assert f"Estimated shard runner-minutes saved: {expected}" in output


@pytest.mark.parametrize(
    ("conclusion", "exit_code", "evidence"),
    [
        ("cancelled", 0, "complete"),
        ("failure", 2, "complete"),
        ("success", 0, "partial"),
        ("success", 0, "missing"),
    ],
)
def test_compare_counts_missing_shadow_and_incomplete_runs(
    checkout: Path, capsys, conclusion: str, exit_code: int, evidence: str
) -> None:
    root = checkout / "runs"
    initial_shards = dict.fromkeys(COMPARE.EXPECTED_SHARDS, 0)
    write(
        root,
        "expected-runs.json",
        json.dumps(
            {
                "100": [{"conclusion": "success", "shards": initial_shards}],
                "101": [
                    {
                        "conclusion": conclusion,
                        "shards": initial_shards | {"1-py3.13": exit_code},
                    }
                ],
                "102": [{"conclusion": "success", "shards": initial_shards}],
                "103": [{"conclusion": "cancelled", "shards": {}}],
            }
        ),
    )
    all_tests = shadow(checkout, "pyproject.toml").to_json()
    write(root, "101/shadow-mapped-tests.json", all_tests)
    write(root, "102/shadow-mapped-tests.json", all_tests)
    for shard in COMPARE.EXPECTED_SHARDS:
        write_junit(root, "100/attempt-1", shard)
        write_junit(root, "102/attempt-1", shard)
        if shard != "1-py3.13" or evidence == "complete":
            write_junit(root, "101/attempt-1", shard)
    if evidence == "partial":
        write(
            root,
            "101/attempt-1/shard-pytest-output-1-py3.13/pytest-junit-1.xml",
            "<testsuite><!--partial: runner killed--></testsuite>",
        )
    write(root, "101/failures.txt")

    assert COMPARE.main([str(root)]) == 0
    output = capsys.readouterr().out
    assert "100 missing shadow | failing files: none | covered: unknown" in output
    assert "101 all | failing files: unknown | covered: unknown" in output
    assert "102 all | failing files: none | covered: yes" in output
    assert "103 missing shadow | failing files: unknown | covered: unknown" in output
    assert "Runs with unknown coverage: 3/4" in output
    assert "Runs with missing or invalid shadow: 2" in output
    assert "Selected test-file share: 4/4 (100.0%)" in output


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
