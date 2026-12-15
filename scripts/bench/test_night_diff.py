"""Unit tests for scripts/bench/night_diff.py (inline artifact fixtures)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest
from rigplane.validation.audio_checks import (
    PROBE_FRAME_BYTES,
    run_rx_rms_check_on_frames,
    run_scope_presence_check_on_frames,
)
from rigplane.validation.schema import (
    CapabilityDeclaration,
    CheckResult,
    CheckStatus,
    FailureDomain,
    LevelResult,
    OperatorSafetyBlock,
    RadioTarget,
    TransportInfo,
    ValidationArtifact,
    ValidationLevel,
)

_SCRIPT = Path(__file__).with_name("night_diff.py")


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("bench_night_diff", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


night_diff = _load()


def _raw(
    checks: dict[str, str],
    *,
    generated_at: str,
    host: str,
    fields: dict[str, dict[str, object]] | None = None,
) -> dict[str, object]:
    """A raw ``validate --json`` artifact: levels -> checks plus volatile fields.

    ``checks`` maps a check id to its status; ``fields`` adds or overrides
    other per-check fields (``failure_domain``, ``declaration``).
    """
    return {
        "schema_version": 1,
        "generated_at": generated_at,
        "radio": {"model": "IC-7610", "profile_id": "icom_ic7610"},
        "transport": {"backend": "lan", "host": host, "port": 50001},
        "mode": "hardware",
        "levels": [
            {
                "level": "L1",
                "checks": [
                    {
                        "check_id": check_id,
                        "status": status,
                        "declaration": "supported",
                        "evidence": {"readback": generated_at},
                        **(fields or {}).get(check_id, {}),
                    }
                    for check_id, status in checks.items()
                ],
            }
        ],
    }


def test_identical_checks_with_different_volatile_fields_report_no_change() -> None:
    previous = _raw({"freq.read": "pass"}, generated_at="night-1", host="a")
    current = _raw({"freq.read": "pass"}, generated_at="night-2", host="b")

    diff = night_diff.diff_artifacts(previous, current)

    assert diff == {"added": [], "removed": [], "changed": []}


def test_added_removed_and_changed_checks_are_reported_by_id() -> None:
    previous = _raw(
        {"freq.read": "pass", "mode.read": "pass", "agc.set": "skip"},
        generated_at="n1",
        host="h",
    )
    current = _raw(
        {"freq.read": "fail", "agc.set": "skip", "nb.read": "pass"},
        generated_at="n2",
        host="h",
    )

    diff = night_diff.diff_artifacts(previous, current)

    assert diff["added"] == ["nb.read"]
    assert diff["removed"] == ["mode.read"]
    assert diff["changed"] == [
        {"check_id": "freq.read", "fields": {"status": ["pass", "fail"]}}
    ]


def test_normalized_previous_compares_equal_to_raw_current() -> None:
    raw = _raw({"freq.read": "pass"}, generated_at="n", host="h")
    normalized = {
        "schema_version": 1,
        "radio": {"model": "IC-7610", "profile_id": "icom_ic7610"},
        "mode": "hardware",
        "checks": [
            {"check_id": "freq.read", "status": "pass", "declaration": "supported"}
        ],
    }

    assert night_diff.diff_artifacts(normalized, raw) == {
        "added": [],
        "removed": [],
        "changed": [],
    }


def _write(path: Path, payload: dict[str, object]) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_main_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    same = _write(
        tmp_path / "a.json", _raw({"x.read": "pass"}, generated_at="1", host="h")
    )
    same2 = _write(
        tmp_path / "b.json", _raw({"x.read": "pass"}, generated_at="2", host="h")
    )
    other = _write(
        tmp_path / "c.json", _raw({"x.read": "fail"}, generated_at="3", host="h")
    )

    assert night_diff.main([str(same), str(same2), "--label", "IC-7610"]) == 0
    assert night_diff.main([str(same), str(other), "--label", "IC-7610"]) == 1
    out = capsys.readouterr().out
    assert "`x.read`: status pass -> fail" in out
    assert night_diff.main([str(tmp_path / "missing.json"), str(other)]) == 0
    assert "no previous night" in capsys.readouterr().out


def _pair(
    tmp_path: Path,
    name: str,
    previous: dict[str, str],
    current: dict[str, str],
    *,
    previous_fields: dict[str, dict[str, object]] | None = None,
    current_fields: dict[str, dict[str, object]] | None = None,
) -> list[str]:
    prev = _write(
        tmp_path / f"{name}-prev.json",
        _raw(previous, generated_at="1", host="h", fields=previous_fields),
    )
    cur = _write(
        tmp_path / f"{name}-cur.json",
        _raw(current, generated_at="2", host="h", fields=current_fields),
    )
    return [str(prev), str(cur)]


def test_main_new_passing_check_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = _pair(
        tmp_path,
        "newpass",
        {"x.read": "pass"},
        {"x.read": "pass", "nb.read": "pass"},
    )

    assert night_diff.main([*args, "--label", "IC-7610"]) == 0
    out = capsys.readouterr().out
    assert "- added `nb.read`" in out
    assert "Regressions:" not in out


def test_main_new_failing_check_exits_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = _pair(
        tmp_path,
        "newfail",
        {"x.read": "pass"},
        {"x.read": "pass", "nb.read": "fail"},
    )

    assert night_diff.main([*args, "--label", "IC-7610"]) == 1
    out = capsys.readouterr().out
    assert "- added `nb.read`" in out
    assert out.split("Regressions:\n")[1] == "- `nb.read`: new (fail)\n"


def test_main_removed_check_exits_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = _pair(
        tmp_path,
        "removed",
        {"x.read": "pass", "mode.read": "pass"},
        {"x.read": "pass"},
    )

    assert night_diff.main([*args, "--label", "IC-7610"]) == 1
    out = capsys.readouterr().out
    assert "- removed `mode.read`" in out
    assert out.split("Regressions:\n")[1] == "- `mode.read`: removed (was pass)\n"


def test_main_pass_to_fail_exits_one(tmp_path: Path) -> None:
    args = _pair(tmp_path, "passfail", {"x.read": "pass"}, {"x.read": "fail"})

    assert night_diff.main([*args, "--label", "IC-7610"]) == 1


def test_main_fail_to_pass_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = _pair(tmp_path, "failpass", {"x.read": "fail"}, {"x.read": "pass"})

    assert night_diff.main([*args, "--label", "IC-7610"]) == 0
    out = capsys.readouterr().out
    assert "`x.read`: status fail -> pass" in out
    assert "Regressions:" not in out


# ---------------------------------------------------------------------------
# MOR-5508 — red only for a removed check or a check that newly fails
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param("fail", "skip", id="fail-to-skip"),
        pytest.param("pass", "skip", id="pass-to-skip"),
        pytest.param("fail", "blocked", id="fail-to-blocked"),
        pytest.param("blocked", "fail", id="blocked-to-fail"),
        pytest.param("pass", "unsupported", id="pass-to-other-status"),
    ],
)
def test_main_leaving_a_status_is_not_red_by_itself(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    before: str,
    after: str,
) -> None:
    args = _pair(tmp_path, "notred", {"x.read": before}, {"x.read": after})

    assert night_diff.main([*args, "--label", "IC-7610"]) == 0
    captured = capsys.readouterr()
    # Not red, but still listed in the diff.
    assert f"`x.read`: status {before} -> {after}" in captured.out
    assert "Regressions:" not in captured.out


@pytest.mark.parametrize("before", ["skip", "unsupported", "manual_required"])
def test_main_any_status_that_newly_fails_is_red(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    before: str,
) -> None:
    args = _pair(tmp_path, "newlyred", {"x.read": before}, {"x.read": "fail"})

    assert night_diff.main([*args, "--label", "IC-7610"]) == 1
    out = capsys.readouterr().out
    assert out.split("Regressions:\n")[1] == f"- `x.read`: {before} -> fail\n"


def test_main_declaration_and_failure_domain_drift_are_listed_not_red(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = _pair(
        tmp_path,
        "drift",
        {"a.read": "fail", "b.set": "skip", "c.read": "pass"},
        {"a.read": "fail", "b.set": "skip", "c.read": "pass"},
        previous_fields={"a.read": {"failure_domain": "transport"}},
        current_fields={
            "a.read": {"failure_domain": "readback"},
            "b.set": {"declaration": "manual_required"},
            "c.read": {"declaration": "unsupported_pending_evidence"},
        },
    )

    assert night_diff.main([*args, "--label", "IC-7610"]) == 0
    out = capsys.readouterr().out
    assert "`a.read`: failure_domain transport -> readback" in out
    assert "`b.set`: declaration supported -> manual_required" in out
    assert "`c.read`: declaration supported -> unsupported_pending_evidence" in out
    assert "Regressions:" not in out


def test_main_pass_to_skip_is_amber_and_names_the_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A passing check that starts skipping can hide a regression: warn, stay green."""
    args = _pair(
        tmp_path,
        "p2s",
        {"x.read": "pass", "nb.read": "fail"},
        {"x.read": "skip", "nb.read": "skip", "y.read": "skip"},
    )

    assert night_diff.main([*args, "--label", "IC-7610"]) == 0
    captured = capsys.readouterr()
    # Only x.read passed last night: nb.read went fail -> skip, y.read is new.
    assert captured.err.splitlines() == ["::warning::IC-7610: pass -> skip: x.read"]


# ---------------------------------------------------------------------------
# MOR-5508 — checks that still fail stay visible
# ---------------------------------------------------------------------------


def test_summary_always_says_how_many_checks_still_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = _pair(tmp_path, "clean", {"x.read": "pass"}, {"x.read": "pass"})

    assert night_diff.main([*args, "--label", "IC-7610"]) == 0
    captured = capsys.readouterr()
    assert "still failing: 0" in captured.out
    assert "::warning::" not in captured.err


def test_still_failing_lists_tonights_failing_checks_and_annotates_amber(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """N > 0 is amber and never red: both checks already failed last night."""
    args = _pair(
        tmp_path,
        "still",
        {"x.read": "pass", "y.read": "fail", "z.set": "fail"},
        {"x.read": "pass", "y.read": "fail", "z.set": "blocked"},
    )

    assert night_diff.main([*args, "--label", "IC-7610"]) == 0
    captured = capsys.readouterr()
    assert "still failing: 2\n- `y.read` (fail)\n- `z.set` (blocked)" in captured.out
    # The annotation must not land in the summary (the step redirects stdout
    # into diff.md): the runner only reads what the script prints on stderr.
    assert "::warning::" not in captured.out
    assert captured.err.splitlines() == [
        "::warning::IC-7610: still failing: 2 (y.read, z.set)"
    ]


def test_first_night_lists_failing_checks_and_stays_green(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    current = _write(
        tmp_path / "first-cur.json",
        _raw({"x.read": "pass", "y.read": "fail"}, generated_at="2", host="h"),
    )

    assert (
        night_diff.main(
            [str(tmp_path / "missing.json"), str(current), "--label", "IC-7610"]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "no previous night" in captured.out
    assert "still failing: 1\n- `y.read` (fail)" in captured.out
    assert captured.err.splitlines() == [
        "::warning::IC-7610: still failing: 1 (y.read)"
    ]


def test_red_run_names_only_what_made_it_red(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """y.read failed last night too: listed as still failing, not as the cause."""
    args = _pair(
        tmp_path,
        "redstill",
        {"x.read": "pass", "y.read": "fail"},
        {"x.read": "fail", "y.read": "fail"},
    )

    assert night_diff.main([*args, "--label", "IC-7610"]) == 1
    out = capsys.readouterr().out
    assert out.split("Regressions:\n")[1] == "- `x.read`: pass -> fail\n"
    assert "still failing: 2\n- `x.read` (fail)\n- `y.read` (fail)" in out


# ---------------------------------------------------------------------------
# MOR-5508 — skip reasons, read from the raw artifact the producer wrote
# ---------------------------------------------------------------------------


def _check(check_id: str, status: CheckStatus, **evidence: object) -> CheckResult:
    """A ``CheckResult`` as the producer builds it, serialized by ``to_dict()``."""
    return CheckResult(
        check_id=check_id,
        capability="",
        level=ValidationLevel.BASIC_CONTROL,
        status=status,
        declaration=CapabilityDeclaration.SUPPORTED,
        summary=f"{check_id} summary",
        failure_domain=(
            FailureDomain.COMMAND_EXECUTION
            if status in {CheckStatus.FAIL, CheckStatus.BLOCKED}
            else None
        ),
        evidence=dict(evidence),
    )


def _artifact(checks: list[CheckResult], *, host: str) -> dict[str, object]:
    """A raw ``validate --json`` artifact, assembled from the producer's types."""
    return ValidationArtifact(
        radio=RadioTarget(model="IC-7610", profile_id="icom_ic7610"),
        transport=TransportInfo(backend="lan", host=host, port=50001),
        safety=OperatorSafetyBlock(),
        levels=[LevelResult(level=ValidationLevel.BASIC_CONTROL, checks=checks)],
        core_version="0.0.0",
        mode="hardware",
    ).to_dict()


def _normalized(raw: dict[str, object]) -> dict[str, object]:
    """The artifact the workflow compares and uploads (``--regen-golden``)."""
    return night_diff.normalize_artifact(raw)


async def test_skip_reasons_are_grouped_by_reason_and_nothing_else_is_printed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reason is read from the field the producer writes, for real skips."""
    zeros = [b"\x00" * PROBE_FRAME_BYTES] * 8
    rms = await run_rx_rms_check_on_frames(zeros, unpermitted_local_capture=True)
    scope = await run_scope_presence_check_on_frames(
        zeros, unpermitted_local_capture=True
    )
    assert rms.status is CheckStatus.SKIP and scope.status is CheckStatus.SKIP
    reason = rms.evidence["reason"]
    assert reason == scope.evidence["reason"]

    endpoint = "endpoint-of-the-radio.invalid"
    checks = [
        rms,
        scope,
        _check("freq.write", CheckStatus.SKIP, reason="writes disabled (--read-only)"),
        _check("mode.set", CheckStatus.SKIP),
        _check("freq.read", CheckStatus.PASS, reason="a passing check's reason"),
        _check("meter.read", CheckStatus.FAIL, reason="a failing check's reason"),
    ]
    raw = _artifact(checks, host=endpoint)
    raw_file = _write(tmp_path / "current.raw.json", raw)
    current = _write(tmp_path / "current.json", _normalized(raw))

    assert (
        night_diff.main(
            [str(current), str(current), "--raw", str(raw_file), "--label", "IC-7610"]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "skip reasons:\n" in captured.out
    # The section ends at the blank line before the next one.
    section = captured.out.split("skip reasons:\n")[1].split("\n\n")[0]
    assert section == (
        f"- {reason}: `audio.rx.rms`, `scope.fft.presence`\n"
        "- writes disabled (--read-only): `freq.write`\n"
        "- (no reason): `mode.set`"
    )
    # The raw artifact records the transport endpoint, other evidence and
    # each check's summary: none of them reaches the summary or the log.
    for printed in (captured.out, captured.err):
        assert endpoint not in printed
        assert "50001" not in printed
        assert "bytes_delivered" not in printed
        assert rms.summary not in printed
        assert "mode.set summary" not in printed


def test_skip_reasons_need_the_raw_artifact(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without --raw, or with a raw file that is missing: no reasons, no error."""
    raw = _artifact(
        [_check("mode.set", CheckStatus.SKIP, reason="fixed value")], host="h"
    )
    current = _write(tmp_path / "current.json", _normalized(raw))

    assert night_diff.main([str(current), str(current)]) == 0
    assert "skip reasons:" not in capsys.readouterr().out

    missing = str(tmp_path / "no-such-raw.json")
    assert night_diff.main([str(current), str(current), "--raw", missing]) == 0
    captured = capsys.readouterr()
    assert "skip reasons:" not in captured.out
    assert "still failing: 0" in captured.out
    assert captured.err == ""
