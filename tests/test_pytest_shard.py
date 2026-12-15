"""The quick-CI shard plugin partitions pytest deterministically (MOR-4373).

``.github/scripts/pytest_shard.py`` is loaded by the ``quick-python-tests``
matrix legs with ``-p pytest_shard`` (PYTHONPATH already carries
``.github/scripts`` for ``pytest_worker_diagnostics``). These tests load it
the same way a leg does — from its file under ``.github/scripts/`` — and run
child pytest processes against generated suites, because the property that
matters is cross-process determinism: every shard leg (and every xdist worker
inside a leg, which is just another pytest process collecting the same
nodeids) must compute the identical partition from the same collection.
"""

from __future__ import annotations

import importlib.util
import json
import random
import re
import subprocess
import sys
import zlib
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from _pytest.pytester import RunResult

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / ".github" / "scripts" / "pytest_shard.py"

_SPEC = importlib.util.spec_from_file_location("pytest_shard_ci", PLUGIN)
assert _SPEC is not None and _SPEC.loader is not None
_pytest_shard = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_pytest_shard)

_SHARDS = 4
_UPDATER = PLUGIN.with_name("update_pytest_durations.py")


def _run_pytest(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    *args: str,
    scripts: Path = PLUGIN.parent,
) -> RunResult:
    with monkeypatch.context() as child:
        child.setenv("PYTHONPATH", str(scripts))
        child.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
        child.delenv("PYTEST_PLUGINS", raising=False)
        return pytester.runpytest_subprocess("--collect-only", "-q", *args)


def _make_suite(pytester: pytest.Pytester) -> None:
    """20 tests in 4 files: enough for a non-degenerate 4-way split."""
    pytester.makeini("[pytest]\n")
    for file_index in range(4):
        pytester.makepyfile(
            **{
                f"test_mod_{file_index}": "\n".join(
                    f"def test_case_{case}(): pass" for case in range(5)
                )
            }
        )


def _collected_lines(result: RunResult) -> list[str]:
    return [line for line in result.outlines if "::" in line]


def _summary_counts(result: RunResult) -> tuple[int, int]:
    """(kept, deselected) from the -q collect-only summary line.

    pytest 8 prints "20 tests collected" without deselection and
    "4/20 tests collected (16 deselected)" with it.
    """
    text = "\n".join(result.outlines)
    match = re.search(
        r"(?:(\d+)/)?(\d+) tests? collected(?: \((\d+) deselected\))?", text
    )
    assert match, text
    kept = int(match.group(1)) if match.group(1) is not None else int(match.group(2))
    return kept, int(match.group(3) or 0)


def _collect_shard(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, *args: str
) -> tuple[list[str], int, int]:
    result = _run_pytest(pytester, monkeypatch, "-p", "pytest_shard", *args)
    assert result.ret == 0, result.stdout
    return _collected_lines(result), *_summary_counts(result)


def test_spec_parse_accepts_one_based_indices() -> None:
    for spec, expected in (
        ("1/1", (1, 1)),
        ("1/4", (1, 4)),
        ("2/3", (2, 3)),
        ("4/4", (4, 4)),
    ):
        assert _pytest_shard.parse_shard_spec(spec) == expected


def test_spec_parse_rejects_bad_specs() -> None:
    for spec in ("0/4", "5/4", "2/0", "2", "a/b", "1/", "/4", "2/3/4"):
        with pytest.raises(pytest.UsageError, match="--shard"):
            _pytest_shard.parse_shard_spec(spec)


def _sample_nodeids() -> list[str]:
    return [
        f"tests/test_mod_{file_index}.py::test_case_{case}"
        for file_index in range(6)
        for case in range(5)
    ]


@pytest.mark.parametrize("total", range(1, 9))
def test_assignment_partitions_every_nodeid_once(total: int) -> None:
    nodeids = _sample_nodeids()
    durations = {nodeids[0]: Decimal("10.0")}
    assignment = _pytest_shard.assign_shards(nodeids, total, durations)
    assert sorted(assignment) == sorted(nodeids)
    assert set(assignment.values()) == set(range(1, total + 1))


def test_assignment_is_independent_of_input_order() -> None:
    nodeids = _sample_nodeids()
    durations = {nodeid: Decimal("0.5") for nodeid in nodeids[::2]}
    shuffled = nodeids.copy()
    random.Random(5314).shuffle(shuffled)
    assert _pytest_shard.assign_shards(nodeids, 6, durations) == (
        _pytest_shard.assign_shards(shuffled, 6, durations)
    )


def test_heavy_test_runs_alone_when_other_work_fits_on_one_shard() -> None:
    durations = {
        "small_b": Decimal("2.0"),
        "small_a": Decimal("2.0"),
        "heavy": Decimal("8.0"),
        "medium": Decimal("3.0"),
    }
    assert _pytest_shard.assign_shards(durations, 2, durations) == {
        "heavy": 1,
        "medium": 2,
        "small_a": 2,
        "small_b": 2,
    }


def test_unknown_nodeids_use_the_default_weight_and_break_ties_by_nodeid() -> None:
    durations = {"a_known": Decimal("0.02")}
    assert _pytest_shard.assign_shards(
        ["d_unknown", "c_unknown", "b_unknown", "a_known"], 2, durations
    ) == {"a_known": 1, "b_unknown": 2, "c_unknown": 2, "d_unknown": 1}


@pytest.mark.parametrize(
    "contents",
    [None, "{", "[]", '{"test":true}', '{"test":-0.1}', '{"test":NaN}'],
)
def test_missing_or_invalid_durations_warn_and_use_crc32(
    tmp_path: Path, contents: str | None
) -> None:
    path = tmp_path / "pytest_durations.json"
    if contents is not None:
        path.write_text(contents, encoding="utf-8")
    with pytest.warns(pytest.PytestWarning, match="falling back to crc32"):
        durations = _pytest_shard.load_durations(path)
    assert durations is None
    nodeids = _sample_nodeids()
    assert _pytest_shard.assign_shards(nodeids, 6, durations) == {
        nodeid: zlib.crc32(nodeid.encode("utf-8")) % 6 + 1 for nodeid in nodeids
    }


@pytest.mark.filterwarnings("error")
def test_missing_durations_falls_back_under_strict_warnings(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert _pytest_shard.load_durations(tmp_path / "missing.json") is None
    assert "falling back to crc32" in caplog.text


def test_updater_round_trips_junit_shard_artifacts(tmp_path: Path) -> None:
    shard_one = tmp_path / "pytest-junit-1.xml"
    shard_one.write_text(
        "<testsuites><testsuite>"
        '<testcase classname="" name="tests/test_tci_eesdr_conformance.py" '
        'time="0.000">'
        '<skipped type="pytest.skip" message="collection skipped" />'
        "</testcase>"
        '<testcase classname="tests.test_other" name="test_kept" time="0.05" />'
        '<testcase classname="tests.test_other" name="test_fast" time="0.049" />'
        "</testsuite></testsuites>\n",
        encoding="utf-8",
    )
    shard_two = tmp_path / "pytest-junit-2.xml"
    shard_two.write_text(
        "<testsuite>"
        '<testcase classname="tests.web.test_mod.TestClass" '
        'name="test_param[a&amp;b::c.d]" time="1.26" />'
        '<testcase classname="tests.test_alpha" name="test_second" time="0.24" />'
        "</testsuite>\n",
        encoding="utf-8",
    )
    output = tmp_path / "pytest_durations.json"
    subprocess.run(
        [
            sys.executable,
            str(_UPDATER),
            "--output",
            str(output),
            str(shard_one),
            str(shard_two),
        ],
        check=True,
    )
    generated = output.read_text(encoding="utf-8")
    assert list(json.loads(generated)) == [
        "tests/test_alpha.py::test_second",
        "tests/test_other.py::test_kept",
        "tests/web/test_mod.py::TestClass::test_param[a&b::c.d]",
    ]
    assert _pytest_shard.load_durations(output) == {
        "tests/test_alpha.py::test_second": Decimal("0.2"),
        "tests/test_other.py::test_kept": Decimal("0.1"),
        "tests/web/test_mod.py::TestClass::test_param[a&b::c.d]": Decimal("1.3"),
    }


def test_every_item_lands_in_exactly_one_shard(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_suite(pytester)
    unsharded, total, deselected = _collect_shard(pytester, monkeypatch)
    assert total == 20
    assert deselected == 0
    shards: dict[int, list[str]] = {}
    for index in range(1, _SHARDS + 1):
        lines, collected, shard_deselected = _collect_shard(
            pytester, monkeypatch, "--shard", f"{index}/{_SHARDS}"
        )
        assert collected + shard_deselected == total
        assert collected == len(lines)
        shards[index] = lines
    union = sorted(n for lines in shards.values() for n in lines)
    assert union == sorted(unsharded)
    for left in range(1, _SHARDS + 1):
        for right in range(left + 1, _SHARDS + 1):
            assert not set(shards[left]) & set(shards[right])


def test_shard_contents_are_stable_between_runs(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_suite(pytester)
    first, _, _ = _collect_shard(pytester, monkeypatch, "--shard", f"2/{_SHARDS}")
    second, _, _ = _collect_shard(pytester, monkeypatch, "--shard", f"2/{_SHARDS}")
    assert first == second


def test_default_durations_are_relative_to_plugin(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scripts = tmp_path / ".github" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / PLUGIN.name).write_bytes(PLUGIN.read_bytes())
    baseline = tmp_path / "tests" / "fixtures" / "pytest_durations.json"
    baseline.parent.mkdir(parents=True)
    baseline.write_text('{"test_example.py::test_b": 1}', encoding="utf-8")

    pytester.makeini("[pytest]\n")
    pytester.makepyfile(test_example="def test_a(): pass\ndef test_b(): pass")
    result = _run_pytest(
        pytester, monkeypatch, "-p", "pytest_shard", "--shard", "1/2", scripts=scripts
    )
    assert result.ret == 0, result.stdout
    assert _collected_lines(result) == ["test_example.py::test_b"]


def test_bad_spec_fails_the_run_with_a_usage_error(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_suite(pytester)
    for spec in ("0/4", "5/4", "two/4"):
        result = _run_pytest(
            pytester, monkeypatch, "-p", "pytest_shard", "--shard", spec
        )
        assert result.ret == pytest.ExitCode.USAGE_ERROR, spec
        assert "--shard" in "\n".join(result.stderr.lines)


def test_shard_composes_with_marker_deselection(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytester.makepyfile(
        test_mixed=(
            "import pytest\n"
            "\n"
            "@pytest.mark.slow\n"
            "def test_a_slow_one(): pass\n"
            "@pytest.mark.slow\n"
            "def test_slow_two(): pass\n"
            "def test_fast_one(): pass\n"
            "def test_fast_two(): pass\n"
            "def test_fast_three(): pass\n"
            "def test_fast_four(): pass\n"
        )
    )
    pytester.makeini("[pytest]\nmarkers =\n    slow: a slow test\n")
    heavy = "test_mixed.py::test_fast_four"
    durations = pytester.path / "custom-durations.json"
    durations.write_text(
        json.dumps({"test_mixed.py::test_a_slow_one": 30, heavy: 8}), encoding="utf-8"
    )

    fast, collected, deselected = _collect_shard(
        pytester, monkeypatch, "-m", "not slow"
    )
    assert (collected, deselected) == (4, 2)
    # Including the slow test in the partition would put every fast test in shard 2.
    expected_shards = ([heavy], [nodeid for nodeid in fast if nodeid != heavy])
    for index, expected in enumerate(expected_shards, start=1):
        lines, kept, dropped = _collect_shard(
            pytester,
            monkeypatch,
            "-m",
            "not slow",
            "--shard",
            f"{index}/2",
            "--shard-durations",
            str(durations),
        )
        assert lines == expected
        assert kept == len(expected)
        assert kept + dropped == collected + deselected


def test_unsharded_run_is_unchanged_by_the_loaded_plugin(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_suite(pytester)
    without = _run_pytest(pytester, monkeypatch)
    assert without.ret == 0
    with_plugin = _run_pytest(
        pytester,
        monkeypatch,
        "-p",
        "pytest_shard",
        "--shard-durations",
        str(pytester.path / "missing-durations.json"),
    )
    assert with_plugin.ret == 0, with_plugin.stdout
    collected, deselected = _summary_counts(with_plugin)
    assert collected == 20
    assert deselected == 0
    assert _collected_lines(without) == _collected_lines(with_plugin)
    assert "falling back to crc32" not in "\n".join(
        with_plugin.outlines + with_plugin.errlines
    )
