"""THROWAWAY realtime-guard check with the branch's own base. Delete before commit."""

from pathlib import Path

from rigplane_testkit.realtime_guard import analyze_source, check_baseline_does_not_grow

ROOT = Path(__file__).resolve().parents[1]


def test_baseline_does_not_grow_vs_branch_base() -> None:
    chk = check_baseline_does_not_grow(
        ROOT / "tests/realtime_baseline.txt", "ca8ace3270", ROOT
    )
    assert chk.grown == [], chk.grown


def test_changed_audio_files_have_no_new_realtime_effects() -> None:
    baseline = (ROOT / "tests/realtime_baseline.txt").read_text()
    for name in (
        "tests/test_audio_rebuild_demand.py",
        "tests/test_audio_only_death_repair.py",
        "tests/_audio_rx_heartbeat.py",
    ):
        facts = analyze_source((ROOT / name).read_text())
        for test_name, fact in facts.items():
            if fact.effects:
                assert f"{name}::{test_name}" in baseline, (name, test_name, fact.effects)
