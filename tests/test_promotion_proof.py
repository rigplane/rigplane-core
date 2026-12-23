"""Promotion proof exercises committed trees using real temporary repositories."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/release/promotion_proof.py"
spec = importlib.util.spec_from_file_location("promotion_proof", SCRIPT)
assert spec is not None and spec.loader is not None
proof = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = proof
spec.loader.exec_module(proof)


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def make_repo(tmp_path: Path, heading: str = "3.6.5") -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "docs").mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "rigplane"\nversion = "3.6.5rc3"\n'
    )
    (repo / "uv.lock").write_text(
        'version = 1\n[[package]]\nname = "rigplane"\nversion = "3.6.5rc3"\n'
    )
    (repo / "docs/CHANGELOG.md").write_text(f"# Changes\n## [{heading}]\n- Original\n")
    (repo / "code.py").write_text("VALUE = 1\n")
    (repo / "remove.txt").write_text("original\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "candidate")
    return repo, git(repo, "rev-parse", "HEAD")


def final_commit(repo: Path, heading: bool = False) -> str:
    for name in ("pyproject.toml", "uv.lock"):
        path = repo / name
        path.write_text(path.read_text().replace("3.6.5rc3", "3.6.5"))
    if heading:
        path = repo / "docs/CHANGELOG.md"
        path.write_text(path.read_text().replace("## [3.6.5rc3]", "## [3.6.5]"))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "final")
    return git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("heading", ["3.6.5", "3.6.5rc3"])
def test_candidate_and_final_proof(tmp_path: Path, heading: str) -> None:
    repo, candidate = make_repo(tmp_path, heading)
    assert proof.check_candidate(repo, candidate).ok
    final = final_commit(repo, heading == "3.6.5rc3")
    result = proof.prove_promotion(repo, candidate, final)
    assert result.ok, result.violations


@pytest.mark.parametrize(
    "change,filename",
    [
        ("code", "code.py"),
        ("add", "added.txt"),
        ("remove", "remove.txt"),
        ("body", "docs/CHANGELOG.md"),
    ],
)
def test_rejects_other_changes(tmp_path: Path, change: str, filename: str) -> None:
    repo, candidate = make_repo(tmp_path)
    if change == "code":
        (repo / filename).write_text("VALUE = 2\n")
    elif change == "add":
        (repo / filename).write_text("added\n")
    elif change == "remove":
        (repo / filename).unlink()
    else:
        (repo / filename).write_text("# Changes\n## [3.6.5]\n- Changed\n")
    result = proof.prove_promotion(repo, candidate, final_commit(repo))
    assert not result.ok
    assert any(filename in item for item in result.violations)
    if change == "body":
        assert any("line " in item and "Changed" in item for item in result.violations)


def test_custom_rules_restrict_tree(tmp_path: Path) -> None:
    repo, candidate = make_repo(tmp_path)
    (repo / "code.py").write_text("VALUE = 2\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "custom final")
    final = git(repo, "rev-parse", "HEAD")

    def rule(old: str, new: str, candidate: str, final: str) -> list[str]:
        if (old, new) == ("VALUE = 1\n", "VALUE = 2\n"):
            return []
        return ["invalid value"]

    result = proof.prove_promotion(
        repo,
        candidate,
        final,
        rules={"code.py": rule},
        candidate_version="1rc1",
        final_version="1",
    )
    assert result.ok, result.violations


def test_candidate_rejects_mismatched_lock(tmp_path: Path) -> None:
    repo, _ = make_repo(tmp_path)
    (repo / "uv.lock").write_text('[[package]]\nname = "rigplane"\nversion = "1"\n')
    git(repo, "add", "uv.lock")
    git(repo, "commit", "-qm", "bad candidate")
    result = proof.check_candidate(repo, git(repo, "rev-parse", "HEAD"))
    assert not result.ok and any("uv.lock" in item for item in result.violations)


def test_promotion_pins_moving_final_ref(tmp_path: Path, monkeypatch, capsys) -> None:
    repo, candidate = make_repo(tmp_path)
    final = final_commit(repo)
    (repo / "code.py").write_text("VALUE = 2\n")
    git(repo, "add", "code.py")
    git(repo, "commit", "-qm", "later code change")
    later = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/heads/proof-final", final)
    original_git = proof._git
    calls = []

    def move_after_tree(repo_arg: str, *args: str):
        calls.append(args)
        result = original_git(repo_arg, *args)
        if args[0] == "diff-tree":
            git(repo, "update-ref", "refs/heads/proof-final", later)
        return result

    monkeypatch.setattr(proof, "_git", move_after_tree)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "promotion_proof.py",
            "check",
            "--repo",
            str(repo),
            "--candidate",
            candidate,
            "--final",
            "proof-final",
        ],
    )
    assert proof.main() == 0
    assert git(repo, "rev-parse", "proof-final") == later
    assert all(
        call[1].split(":", 1)[0] in (candidate, final)
        for call in calls
        if call[0] == "show"
    )
    assert capsys.readouterr().out.strip() == (
        f"promotion proof: OK candidate={candidate} final={final}"
    )


def test_candidate_pins_moving_ref(tmp_path: Path, monkeypatch, capsys) -> None:
    repo, candidate = make_repo(tmp_path)
    (repo / "uv.lock").write_text('[[package]]\nname = "rigplane"\nversion = "1"\n')
    git(repo, "add", "uv.lock")
    git(repo, "commit", "-qm", "later bad candidate")
    later = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/heads/proof-candidate", candidate)
    original_git = proof._git
    moved = False
    calls = []

    def move_after_first_read(repo_arg: str, *args: str):
        nonlocal moved
        calls.append(args)
        result = original_git(repo_arg, *args)
        if args[0] == "show" and not moved:
            git(repo, "update-ref", "refs/heads/proof-candidate", later)
            moved = True
        return result

    monkeypatch.setattr(proof, "_git", move_after_first_read)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "promotion_proof.py",
            "check",
            "--repo",
            str(repo),
            "--candidate",
            "proof-candidate",
            "--candidate-only",
        ],
    )
    assert proof.main() == 0
    assert moved and git(repo, "rev-parse", "proof-candidate") == later
    assert all(
        call[1].startswith(f"{candidate}:") for call in calls if call[0] == "show"
    )
    assert (
        capsys.readouterr().out.strip() == f"promotion proof: OK candidate={candidate}"
    )


def test_git_arguments_have_no_braces(tmp_path: Path, monkeypatch) -> None:
    """MSYS git on Windows expands braces in an argv built by a non-MSYS parent."""
    repo, candidate = make_repo(tmp_path)
    git(repo, "tag", "-a", "v3.6.5rc3", "-m", "candidate tag")
    final = final_commit(repo)
    git(repo, "tag", "-a", "v3.6.5", "-m", "final tag")
    run = subprocess.run
    argvs: list[list[str]] = []

    def recording_run(argv, *args, **kwargs):
        argvs.append([str(arg) for arg in argv])
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", recording_run)
    checked = proof.check_candidate(repo, "v3.6.5rc3")
    proven = proof.prove_promotion(repo, "v3.6.5rc3", "v3.6.5")
    assert checked.ok, checked.violations
    assert proven.ok, proven.violations
    assert (checked.candidate_sha, proven.candidate_sha, proven.final_sha) == (
        candidate,
        candidate,
        final,
    )
    assert any("rev-parse" in argv for argv in argvs), argvs
    braces = [arg for argv in argvs for arg in argv if "{" in arg or "}" in arg]
    assert not braces, argvs
