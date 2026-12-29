"""Tests for `.github/scripts/check-workflow-runs-on.py`."""

from __future__ import annotations

import hashlib
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / ".github/scripts/check-workflow-runs-on.py"


def run_checker(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo)],
        check=False,
        capture_output=True,
        text=True,
    )


def _indent(runs_on: str) -> str:
    """Continuation lines of a multi-line ``runs-on`` sit under the job's keys."""
    return runs_on.replace("\n", "\n            ")


def write_workflow(repo: Path, name: str, body: str) -> None:
    path = repo / ".github/workflows" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")


def test_repo_workflows_pass() -> None:
    result = run_checker(REPO_ROOT)
    assert result.returncode == 0, result.stdout + result.stderr


def test_sensitive_workflow_jobs_use_home_and_limit_permissions() -> None:
    workflows = {}
    for name in ("docs.yml", "dispatch-downstream.yml"):
        path = REPO_ROOT / ".github/workflows" / name
        workflows[name] = yaml.safe_load(path.read_text(encoding="utf-8"))

    def labels(job: dict) -> list:
        runs_on = job["runs-on"]
        if isinstance(runs_on, dict):
            runs_on = runs_on["labels"]
        return runs_on if isinstance(runs_on, list) else [runs_on]

    docs = workflows["docs.yml"]
    assert "home" in labels(docs["jobs"]["deploy"])
    assert "home" in labels(
        workflows["dispatch-downstream.yml"]["jobs"]["bump-downstream"]
    )
    assert docs["jobs"]["deploy"]["permissions"]["pages"] == "write"
    assert docs["jobs"]["deploy"]["permissions"]["id-token"] == "write"

    for job in docs["jobs"].values():
        job_labels = labels(job)
        if "light" in job_labels and "home" not in job_labels:
            permissions = job.get("permissions", docs.get("permissions"))
            assert isinstance(permissions, dict)
            assert all(
                permissions.get(scope) != "write" for scope in ("pages", "id-token")
            )


def test_rejects_ubuntu_latest(tmp_path: Path) -> None:
    write_workflow(
        tmp_path,
        "bad.yml",
        """
        name: bad
        on: push
        jobs:
          oops:
            runs-on: ubuntu-latest
            steps:
              - run: echo no
        """,
    )
    result = run_checker(tmp_path)
    assert result.returncode == 1
    assert "ubuntu-latest" in result.stdout or "GitHub-hosted" in result.stdout


def test_rejects_light_pool_without_linux(tmp_path: Path) -> None:
    write_workflow(
        tmp_path,
        "legacy.yml",
        """
        name: legacy
        on: push
        jobs:
          gate:
            runs-on: [self-hosted, light]
            steps:
              - run: echo no
        """,
    )
    result = run_checker(tmp_path)
    assert result.returncode == 1
    assert "not an approved pool" in result.stdout


@pytest.mark.parametrize(
    "labels",
    ["Linux, light", "Linux, ARM64, light", "linux, light", "Linux, light, home"],
)
def test_accepts_approved_light_pool(tmp_path: Path, labels: str) -> None:
    write_workflow(
        tmp_path,
        "ok.yml",
        f"""
        name: ok
        on: push
        jobs:
          gate:
            runs-on: [self-hosted, {labels}]
            steps:
              - run: echo yes
        """,
    )
    result = run_checker(tmp_path)
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize(
    "runs_on",
    [
        "runs-on: [self-hosted, linux, arm64, light]",
        "runs-on: [SELF-HOSTED, LiNuX, ArM64, light]",
        "runs-on: [SELF-HOSTED, LiNuX, light]",
        "runs-on:\n  group: rigplane-ci\n  labels: [self-hosted, linux, arm64, heavy]",
        "runs-on:\n  group: rigplane-ci\n  labels: [self-hosted, Linux, ARM64, heavy]",
    ],
)
def test_accepts_scheme_pools(tmp_path: Path, runs_on: str) -> None:
    write_workflow(
        tmp_path,
        "scheme.yml",
        f"""
        jobs:
          job:
            {_indent(runs_on)}
            steps:
              - run: echo ok
        """,
    )
    result = run_checker(tmp_path)
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize(
    "runs_on",
    [
        "runs-on: [self-hosted, linux, arm64, heavy]",
        "runs-on:\n  group: private-persistent\n"
        "  labels: [self-hosted, linux, arm64, heavy]",
        "runs-on:\n  group: rigplane-ci\n  labels: [self-hosted, linux, x64, heavy]",
        "runs-on:\n  group: rigplane-ci\n"
        "  labels: [self-hosted, linux, arm64, heavy, docker]",
        "runs-on:\n  group: rigplane-ci\n  labels: [self-hosted, linux, arm64, light]",
        "runs-on:\n  group: rigplane-ci\n  labels: [self-hosted, linux, light]",
    ],
)
def test_rejects_unverified_scheme_destinations(tmp_path: Path, runs_on: str) -> None:
    write_workflow(
        tmp_path,
        "unverified.yml",
        f"""
        jobs:
          job:
            # runs-on-allowlist: a comment cannot waive a static pool mismatch.
            {_indent(runs_on)}
            steps:
              - run: echo no
        """,
    )
    result = run_checker(tmp_path)
    assert result.returncode == 1


def test_dynamic_runs_on_requires_allowlist_comment(tmp_path: Path) -> None:
    write_workflow(
        tmp_path,
        "dyn.yml",
        """
        name: dyn
        on: workflow_call
        jobs:
          native:
            runs-on: ['${{ matrix.selector }}']
            steps:
              - run: echo no
        """,
    )
    result = run_checker(tmp_path)
    assert result.returncode == 1
    assert "runs-on-allowlist" in result.stdout


def test_allowlisted_dynamic_runs_on_passes(tmp_path: Path) -> None:
    write_workflow(
        tmp_path,
        "fleet.yml",
        """
        name: fleet
        on: workflow_call
        jobs:
          native:
            # runs-on-allowlist: matrix.selector resolves to registered fleet self-hosted runners (fleet-*), not GitHub-hosted.
            runs-on: ['${{ matrix.selector }}']
            steps:
              - run: echo yes
        """,
    )
    result = run_checker(tmp_path)
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize(
    "labels",
    [
        "[self-hosted, Linux, ARM64, gate]",
        "[self-hosted, Linux, ARM64, build]",
        "[self-hosted, Linux, X64, build]",
        "[self-hosted, Linux, build]",
        "[self-hosted, Linux, ARM64, queue-arm64]",
        "[self-hosted, Linux, queue]",
        "[self-hosted, macOS, ARM64, bench]",
        "[self-hosted, linux, queue]",
        "[self-hosted, linux, arm64, queue-arm64]",
        "[self-hosted, macos, arm64, platform]",
    ],
)
def test_accepts_each_verified_pool(tmp_path: Path, labels: str) -> None:
    write_workflow(
        tmp_path,
        "pool.yml",
        f"""
        name: pool
        on: push
        jobs:
          job:
            runs-on: {labels}
            steps:
              - run: echo ok
        """,
    )
    assert run_checker(tmp_path).returncode == 0


HOSTED_BLOCK_LIST = """
    name: bad
    on: push
    jobs:
      oops:
        runs-on:
          - ubuntu-latest
        steps:
          - run: echo no
    """


@pytest.mark.parametrize("suffix", [".yml", ".yaml"])
def test_scans_both_workflow_extensions(tmp_path: Path, suffix: str) -> None:
    write_workflow(tmp_path, f"bad{suffix}", HOSTED_BLOCK_LIST)
    result = run_checker(tmp_path)
    assert result.returncode == 1
    assert "bad" + suffix in result.stdout


@pytest.mark.parametrize(
    "runs_on",
    [
        "runs-on:\n  - ubuntu-latest",
        "runs-on: # header comment\n  - self-hosted\n  - linux",
        "runs-on: ubuntu-latest # trailing",
        "runs-on:\n  labels: [ubuntu-latest]",
        "runs-on:\n  group: hosted-pool",
        "runs-on: self-hosted",
        "runs-on: [self-hosted]",
    ],
)
def test_rejects_every_unapproved_runs_on_shape(tmp_path: Path, runs_on: str) -> None:
    write_workflow(
        tmp_path,
        "shape.yml",
        f"""
        name: shape
        on: push
        jobs:
          job:
            {_indent(runs_on)}
            steps:
              - run: echo no
        """,
    )
    assert run_checker(tmp_path).returncode == 1


@pytest.mark.parametrize(
    "runs_on",
    [
        "runs-on: # header comment\n  - self-hosted\n  - Linux\n  - ARM64\n  - light",
        "runs-on: [self-hosted, Linux, ARM64, light] # trailing comment",
        "runs-on:\n  labels: [self-hosted, Linux, X64, build]",
    ],
)
def test_accepts_approved_pool_in_any_yaml_shape(tmp_path: Path, runs_on: str) -> None:
    write_workflow(
        tmp_path,
        "shape.yml",
        f"""
        name: shape
        on: push
        jobs:
          job:
            {_indent(runs_on)}
            steps:
              - run: echo ok
        """,
    )
    result = run_checker(tmp_path)
    assert result.returncode == 0, result.stdout


def test_job_without_runs_on_fails_but_a_reusable_call_passes(tmp_path: Path) -> None:
    write_workflow(
        tmp_path,
        "reuse.yml",
        """
        name: reuse
        on: push
        jobs:
          call:
            uses: ./.github/workflows/other.yml
        """,
    )
    assert run_checker(tmp_path).returncode == 0
    write_workflow(
        tmp_path,
        "none.yml",
        """
        name: none
        on: push
        jobs:
          job:
            steps:
              - run: echo no
        """,
    )
    result = run_checker(tmp_path)
    assert result.returncode == 1
    assert "no runs-on" in result.stdout


def test_invalid_yaml_fails(tmp_path: Path) -> None:
    write_workflow(tmp_path, "broken.yml", "jobs: [unclosed")
    result = run_checker(tmp_path)
    assert result.returncode == 1
    assert "not valid YAML" in result.stdout


def test_only_explicit_main_refresh_uses_published_docs(tmp_path: Path) -> None:
    """MOR-6923: other dispatches preview their own revision, pushes never publish."""
    docs = yaml.safe_load((REPO_ROOT / ".github/workflows/docs.yml").read_text())
    trigger = docs[True]["workflow_dispatch"]["inputs"]["refresh_35"]
    assert trigger["type"] == "boolean" and trigger["default"] is False
    eligible = "github.ref == 'refs/heads/main' && inputs.refresh_35"
    assert docs["concurrency"]["group"] == (
        "${{ "
        + eligible
        + " && 'pages-mor-6923' || format('docs-preview-{0}-{1}', github.event_name, github.ref) }}"
    )
    build = docs["jobs"]["build"]
    assert build["if"] == "github.event_name == 'workflow_dispatch'"
    checkout, restore = build["steps"][:2]
    assert checkout["with"]["ref"] == (
        "${{ "
        + eligible
        + " && 'c087724d290c2084d59bab32b783f3638485ed4c' || github.sha }}"
    )
    assert restore["if"] == eligible
    assert docs["jobs"]["deploy"]["needs"] == "build"
    assert docs["jobs"]["deploy"]["if"] == eligible
    # Stub the network and checkout. The reviewed builder must match its pinned bytes.
    script = "scripts/build_versioned_docs.py"
    payload = (REPO_ROOT / script).read_bytes()
    sha = "a" * 40
    digest = hashlib.sha256(payload).hexdigest()
    assert (
        restore["run"].splitlines()[-1] == f'echo "{digest}  {script}" | sha256sum -c -'
    )
    # Record the expected git commands without requiring sha256sum on macOS.
    run = subprocess.run(
        [
            "bash",
            "-ec",
            f'GITHUB_SHA={sha}\ngit() {{ echo "$*"; }}\n'
            + restore["run"].rsplit("echo ", 1)[0],
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert run.stdout.splitlines() == [
        f"fetch --no-tags --depth=1 origin {sha}",
        f"restore --source={sha} --worktree -- scripts/build_versioned_docs.py",
    ]
