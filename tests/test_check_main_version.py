"""Tests for ``scripts/release/check_main_version.py`` (MOR-4714).

After a release the merge-back must move main's version to the next
development version (``X.Y.(Z+1).dev0`` after ``vX.Y.Z``): a Core server
built from main reports its version in ``/api/v1/info``, support reports and
Sentry release names, and main kept saying ``3.2.0rc11`` after ``v3.3.0``
shipped. The checker exits 0 only when the checked-out tree's
``pyproject.toml`` version is strictly newer than the newest ``v*`` tag in
version order (rc/b/dev suffixes included, numeric — not lexicographic), and
the project's own ``uv.lock`` entry agrees with ``pyproject.toml``. Equal or
older is exit 1; a check that cannot run (no tags, git error, missing or
unparseable version) is exit 2 — never a silent pass.

Two rules added by MOR-5813, when the checker started to run in CI on every
push to ``main`` and in the release pre-flight: a release-candidate tag
(``rc`` only) of the checked version's own ``X.Y.Z`` (``v3.3.1rc1`` while main
says ``3.3.1.dev0``) is the candidate cut from main's work and does not count —
the final does, and so does any alpha, beta or dev tag of that version; and
``--ref origin/main`` checks that ref's version files instead of the working
tree, because a release branch carries the version being released.

The script is loaded by path (same shape as ``tests/test_check_radio_smoke.py``)
because ``scripts/`` is not a package. End-to-end cases run on real temporary
git repos (``git init``, commits, annotated tags) — git is never mocked.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "scripts"
    / "release"
    / "check_main_version.py"
)
_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_main_version", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _load()


# --- version ordering (the repo's PEP 440 scheme) ---


@pytest.mark.parametrize(
    ("older", "newer"),
    [
        ("3.3.0.dev0", "3.3.0b1"),
        ("3.3.0b1", "3.3.0rc1"),
        ("3.3.0rc1", "3.3.0"),
        ("3.3.0rc2", "3.3.0rc10"),
        ("3.3.0rc6", "3.3.0"),
        ("3.3.0", "3.3.1.dev0"),
        ("3.3.0", "3.4.0.dev0"),
        ("3.9.0", "3.10.0"),
        ("2.9.0a0", "2.9.0"),
        ("3.3.1.dev0", "3.3.1"),
    ],
)
def test_version_order(older: str, newer: str) -> None:
    assert checker.version_key(older) < checker.version_key(newer)


def test_version_suffix_spellings_normalize() -> None:
    assert checker.version_key("3.3.0rc1") == checker.version_key("3.3.0.rc1")
    assert checker.version_key("2.9.0-alpha") == checker.version_key("2.9.0a0")


@pytest.mark.parametrize("bad", ["3.3", "3.3.0.1", "garbage", "", "3.3.0post1"])
def test_unparseable_version_raises(bad: str) -> None:
    with pytest.raises(ValueError):
        checker.version_key(bad)


def test_latest_tag_is_numeric_not_lexicographic() -> None:
    tags = ["v3.9.0", "v3.10.0rc1", "v3.3.0"]
    assert checker.latest_release_tag(tags) == "v3.10.0rc1"


def test_own_release_candidate_is_narrow() -> None:
    own = checker.version_key("3.3.1.dev0")
    assert checker._is_own_rc("v3.3.1rc1", own)
    assert checker._is_own_rc("v3.3.1.rc9", own)
    assert not checker._is_own_rc("v3.3.1", own)
    # Not release candidates: the release flow tags v*rc* and nothing else.
    assert not checker._is_own_rc("v3.3.1a1", own)
    assert not checker._is_own_rc("v3.3.1alpha2", own)
    assert not checker._is_own_rc("v3.3.1b1", own)
    assert not checker._is_own_rc("v3.3.1beta2", own)
    assert not checker._is_own_rc("v3.3.1.dev2", own)
    assert not checker._is_own_rc("v3.3.1.dev0", own)
    # Another version's candidate is a release main may be behind.
    assert not checker._is_own_rc("v3.3.0rc1", own)
    assert not checker._is_own_rc("v3.3.2rc1", own)
    assert not checker._is_own_rc("v3.4.0rc1", own)


def test_latest_tag_prefers_final_over_its_rc() -> None:
    assert checker.latest_release_tag(["v3.3.0rc6", "v3.3.0"]) == "v3.3.0"


def test_no_tags_raises() -> None:
    with pytest.raises(ValueError):
        checker.latest_release_tag([])


def test_unparseable_tag_raises() -> None:
    with pytest.raises(ValueError):
        checker.latest_release_tag(["v3.3.0", "vbanana"])


# --- end-to-end on real temporary git repos ---


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, (
        f"git {' '.join(args)} failed:\n{completed.stderr}"
    )
    return completed.stdout.strip()


def _pyproject(version: str) -> str:
    return (
        "[build-system]\n"
        'requires = ["hatchling"]\n'
        'build-backend = "hatchling.build"\n'
        "\n"
        "[project]\n"
        'name = "rigplane"\n'
        f'version = "{version}"\n'
        'requires-python = ">=3.11"\n'
    )


def _uv_lock(version: str) -> str:
    return (
        "version = 1\n"
        'requires-python = ">=3.11"\n'
        "\n"
        "[[package]]\n"
        'name = "rigplane"\n'
        f'version = "{version}"\n'
        'source = { editable = "." }\n'
    )


def _build_repo(
    tmp_path: Path,
    *,
    version: str,
    lock_version: str | None = None,
    tags: tuple[str, ...] = ("v3.3.0rc6", "v3.3.0"),
) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "version-test")
    _git(repo, "config", "user.email", "version-test@example.com")
    (repo / "pyproject.toml").write_text(_pyproject(version), encoding="utf-8")
    (repo / "uv.lock").write_text(
        _uv_lock(lock_version if lock_version is not None else version),
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "fixture")
    for tag in tags:
        _git(repo, "tag", "-a", tag, "-m", tag)
    return repo


def _run(
    repo: Path, capsys: pytest.CaptureFixture[str], *, ref: str | None = None
) -> tuple[int, str, str]:
    argv = ["--repo", str(repo)] + (["--ref", ref] if ref else [])
    code = checker.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _run_ref(repo: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    """Run the way a release pre-flight does: against ``origin/main``."""
    return _run(repo, capsys, ref="origin/main")


def test_dev_version_after_release_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build_repo(tmp_path, version="3.3.1.dev0")
    code, out, err = _run(repo, capsys)
    assert code == 0, err
    assert "3.3.1.dev0" in out and "v3.3.0" in out


def test_version_equal_to_latest_tag_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build_repo(tmp_path, version="3.3.0")
    code, _, err = _run(repo, capsys)
    assert code == 1
    assert "3.3.0" in err and "v3.3.0" in err


def test_version_older_than_latest_tag_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The reported MOR-4714 defect: main says 3.2.0rc11 after v3.3.0 shipped.
    repo = _build_repo(tmp_path, version="3.2.0rc11")
    code, _, err = _run(repo, capsys)
    assert code == 1
    assert "3.2.0rc11" in err and "v3.3.0" in err


def test_newer_rc_tag_also_blocks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build_repo(tmp_path, version="3.3.1.dev0", tags=("v3.3.0", "v3.4.0rc1"))
    code, _, err = _run(repo, capsys)
    assert code == 1
    assert "v3.4.0rc1" in err


def test_own_rc_tag_does_not_block(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # MOR-5813: v3.3.1rc1 is the candidate cut from main's 3.3.1.dev0 work,
    # not a release main is behind. The bump follows the final.
    repo = _build_repo(tmp_path, version="3.3.1.dev0", tags=("v3.3.0", "v3.3.1rc1"))
    code, out, err = _run(repo, capsys)
    assert code == 0, err
    assert "v3.3.0" in out


@pytest.mark.parametrize("tag", ["v3.3.1b1", "v3.3.1beta2", "v3.3.1a1", "v3.3.1.dev1"])
def test_own_non_rc_prerelease_tag_blocks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], tag: str
) -> None:
    # Only a release candidate (vX.Y.ZrcN) of the checked version is excused.
    # An alpha, beta or dev tag of the same X.Y.Z is newer than the tree's
    # .dev0 and is not something the release flow cuts: it blocks. (The first
    # version of the exemption let v3.6.7b1 past a main on 3.6.7.dev0.)
    repo = _build_repo(tmp_path, version="3.3.1.dev0", tags=("v3.3.0", tag))
    code, _, err = _run(repo, capsys)
    assert code == 1
    assert f"is not newer than latest release tag {tag}" in err


def test_other_patch_rc_tag_blocks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The release line moved on without main (3.6.4-3.6.6 shipped while main
    # stayed on 3.6.4.dev0): another version's candidate is a release.
    repo = _build_repo(tmp_path, version="3.3.1.dev0", tags=("v3.3.0", "v3.3.2rc1"))
    code, _, err = _run(repo, capsys)
    assert code == 1
    assert "v3.3.2rc1" in err


def test_own_final_tag_blocks_its_dev_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build_repo(
        tmp_path, version="3.3.1.dev0", tags=("v3.3.0", "v3.3.1rc1", "v3.3.1")
    )
    code, _, err = _run(repo, capsys)
    assert code == 1
    assert "3.3.1.dev0" in err and "v3.3.1" in err


def test_only_own_rc_tags_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build_repo(tmp_path, version="3.3.1.dev0", tags=("v3.3.1rc1", "v3.3.1rc2"))
    code, out, err = _run(repo, capsys)
    assert code == 0, err
    assert "v3.3.1rc2" in out and "release candidate of its own version" in out


# --- --ref: another ref's version files (the release pre-flight reads main) ---


def test_ref_reads_that_ref_not_the_working_tree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # origin/main carries the bump; the working tree (a release branch) is
    # still behind it, and must not be what the pre-flight judges.
    repo = _build_repo(tmp_path, version="3.3.1.dev0")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (repo / "pyproject.toml").write_text(_pyproject("3.3.0"), encoding="utf-8")
    (repo / "uv.lock").write_text(_uv_lock("3.3.0"), encoding="utf-8")
    code, _, err = _run(repo, capsys)
    assert code == 1, err
    code, out, err = _run_ref(repo, capsys)
    assert code == 0, err
    assert "at origin/main" in out and "3.3.1.dev0" in out


def test_ref_reports_the_ref_in_a_finding(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build_repo(tmp_path, version="3.3.0")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    code, _, err = _run_ref(repo, capsys)
    assert code == 1
    assert "at origin/main" in err and "v3.3.0" in err


def test_ref_lock_disagreement_names_the_ref(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build_repo(tmp_path, version="3.3.1.dev0", lock_version="3.3.0")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    code, _, err = _run_ref(repo, capsys)
    assert code == 1
    assert "uv.lock" in err and "at origin/main" in err


def test_unknown_ref_cannot_decide(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build_repo(tmp_path, version="3.3.1.dev0")
    code, _, err = _run(repo, capsys, ref="origin/no-such-ref")
    assert code == 2
    assert "origin/no-such-ref" in err


def test_uv_lock_disagreement_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build_repo(tmp_path, version="3.3.1.dev0", lock_version="3.2.0rc11")
    code, _, err = _run(repo, capsys)
    assert code == 1
    assert "uv.lock" in err


def test_missing_uv_lock_cannot_decide(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build_repo(tmp_path, version="3.3.1.dev0")
    (repo / "uv.lock").unlink()
    code, _, err = _run(repo, capsys)
    assert code == 2
    assert "uv.lock" in err


@pytest.mark.parametrize("version_line", ["", "version = 42\n"])
def test_lock_project_version_missing_or_not_string_cannot_decide(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], version_line: str
) -> None:
    repo = _build_repo(tmp_path, version="3.3.1.dev0")
    (repo / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "rigplane"\n' + version_line,
        encoding="utf-8",
    )
    code, _, err = _run(repo, capsys)
    assert code == 2
    assert "uv.lock" in err and "version" in err


def test_no_tags_cannot_decide(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build_repo(tmp_path, version="3.3.1.dev0", tags=())
    code, _, err = _run(repo, capsys)
    assert code == 2
    assert err.strip()


def test_unparseable_tree_version_cannot_decide(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build_repo(tmp_path, version="3.3")
    code, _, err = _run(repo, capsys)
    assert code == 2
    assert err.strip()


def test_missing_pyproject_cannot_decide(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build_repo(tmp_path, version="3.3.1.dev0")
    (repo / "pyproject.toml").unlink()
    code, _, err = _run(repo, capsys)
    assert code == 2
    assert err.strip()


def test_lock_without_project_entry_cannot_decide(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build_repo(tmp_path, version="3.3.1.dev0")
    (repo / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "other"\nversion = "1.0"\n',
        encoding="utf-8",
    )
    code, _, err = _run(repo, capsys)
    assert code == 2
    assert "uv.lock" in err


def test_cli_entry_point(tmp_path: Path) -> None:
    repo = _build_repo(tmp_path, version="3.3.1.dev0")
    completed = subprocess.run(
        [sys.executable, str(_SCRIPT), "--repo", str(repo)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert "OK" in completed.stdout


# --- the checked-out repo itself ---


def test_repo_version_files_agree() -> None:
    pyproject = tomllib.loads(
        (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    lock = tomllib.loads((_REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    name = pyproject["project"]["name"]
    entry = next(p for p in lock["package"] if p.get("name") == name)
    assert entry["version"] == pyproject["project"]["version"]


def test_all_repo_tags_parse() -> None:
    tags = subprocess.run(
        ["git", "tag", "--list", "v*"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.split()
    if not tags:
        pytest.skip("checkout has no tags (shallow clone or file mirror)")
    keys = [checker.version_key(t.removeprefix("v")) for t in tags]
    assert len(keys) == len(tags)


# --- the pre-flight script ---


def _validate_release_phase0_condition() -> str:
    """The ``if`` condition of phase 0 in ``scripts/validate-release.sh``."""
    script = (_REPO_ROOT / "scripts" / "validate-release.sh").read_text(
        encoding="utf-8"
    )
    phase0 = script.split('note "Phase 0', 1)[1]
    return phase0.split("if ", 1)[1].split("; then", 1)[0]


def test_validate_release_script_gates_on_mains_version() -> None:
    """MOR-5813: the pre-flight refuses to cut a candidate while main is behind."""
    script = (_REPO_ROOT / "scripts" / "validate-release.sh").read_text(
        encoding="utf-8"
    )
    phase0 = script.split("# Phase 0", 1)[1].split("# Phase 1", 1)[0]
    condition = _validate_release_phase0_condition()
    assert "&& " in condition, "fetches and checker must be one chain"
    assert "uv run --no-project --python '>=3.11'" in condition
    assert "+refs/heads/main:refs/remotes/origin/main" in condition
    assert "git fetch --quiet origin --tags --no-prune-tags" in condition
    # origin/main's version files, never the release branch's own.
    assert condition.rstrip().endswith(
        "python scripts/release/check_main_version.py --ref origin/main"
    )
    # A gate that cannot run (no network, old Python) is a failure, not a pass.
    assert "FAILURES=$((FAILURES + 1))" in phase0


# --- the documented commands, run as written ---


# Test double for uv. A project run (no --no-project) re-locks first, as uv
# does when pyproject.toml changed: uv.lock is rewritten to pyproject's
# version. Then the checker runs with the test interpreter, the role CI's
# matrix interpreter has.
_UV_SHIM = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$UV_SHIM_LOG"
project=1
for arg in "$@"; do
    [ "$arg" = --no-project ] && project=0
done
if [ "$project" = 1 ]; then
    "$UV_SHIM_PYTHON" - "$PWD" <<'RELOCK'
import pathlib, re, sys
root = pathlib.Path(sys.argv[1])
version = re.search(r'^version = "([^"]+)"', (root / "pyproject.toml").read_text(), re.M).group(1)
lock = root / "uv.lock"
lock.write_text(re.sub(r'(name = "rigplane"\\nversion = ")[^"]+(")', lambda m: m.group(1) + version + m.group(2), lock.read_text()))
RELOCK
fi
while [ "$#" -gt 0 ] && [ "$1" != python ]; do shift; done
shift
exec "$UV_SHIM_PYTHON" "$@"
"""


def _run_documented(
    tmp_path: Path, repo: Path, command: str
) -> tuple[subprocess.CompletedProcess[str], str | None]:
    """Run a documented ``uv run ... check_main_version.py`` line in ``repo``.

    Returns the run and what the uv double was asked (None: never reached).
    """
    scripts = repo / "scripts" / "release"
    scripts.mkdir(parents=True)
    shutil.copyfile(_SCRIPT, scripts / "check_main_version.py")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "uv.log"
    uv = bin_dir / "uv"
    uv.write_text(_UV_SHIM, encoding="utf-8")
    uv.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "UV_SHIM_LOG": str(log),
        "UV_SHIM_PYTHON": sys.executable,
    }
    completed = subprocess.run(
        ["bash", "-c", command],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    return completed, log.read_text(encoding="utf-8") if log.exists() else None


def _clone_of_local_origin(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A bare ``origin`` holding ``v3.3.0``, its pusher and a clone at 3.3.1.dev0."""
    seed = _build_repo_at(tmp_path / "seed")
    _git(seed, "tag", "-a", "v3.3.0", "-m", "v3.3.0")
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "-q", "--bare")
    _git(origin, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(seed, "push", "-q", str(origin), "HEAD:refs/heads/main", "refs/tags/v3.3.0")
    repo = tmp_path / "repo"
    _git(tmp_path, "clone", "-q", str(origin), str(repo))
    return repo, origin, seed


def _build_repo_at(
    repo: Path, *, version: str = "3.3.1.dev0", lock_version: str | None = None
) -> Path:
    """``_build_repo``'s fixture at an explicit path, with no tags."""
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "version-test")
    _git(repo, "config", "user.email", "version-test@example.com")
    (repo / "pyproject.toml").write_text(_pyproject(version), encoding="utf-8")
    (repo / "uv.lock").write_text(
        _uv_lock(lock_version if lock_version is not None else version),
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "fixture")
    return repo


def _skill_text() -> str:
    return (_REPO_ROOT / ".claude" / "skills" / "release" / "SKILL.md").read_text(
        encoding="utf-8"
    )


def _skill_preflight_command(step: str) -> str:
    """The commands of one numbered pre-flight code block of the release skill."""
    # A block opens with its fence and reads ```bash / # <step>. ... / commands / ```.
    match = re.search(
        rf"```bash\n# {re.escape(step)}\. [^\n]*\n(.*?)\n```", _skill_text(), re.S
    )
    assert match, f"the release skill has no `{step}.` code block"
    return "\n".join(
        line
        for line in match.group(1).splitlines()
        if not line.lstrip().startswith("#")
    )


def _preflight_commands() -> list[pytest.ParameterSet]:
    return [
        pytest.param(_skill_preflight_command("2c"), id="skill-2c"),
        pytest.param(
            _validate_release_phase0_condition(), id="validate-release-phase-0"
        ),
    ]


def test_skill_preflight_command_is_the_version_gate() -> None:
    """The block the tests run is step 2c itself, not a neighbouring one."""
    command = _skill_preflight_command("2c")
    assert command.startswith("git fetch origin --prune --no-prune-tags")
    assert command.count("uv ") == 1 and "check_main_version.py" in command


@pytest.mark.parametrize("command", _preflight_commands())
def test_preflight_never_checks_cached_refs_after_a_failed_fetch(
    tmp_path: Path, command: str
) -> None:
    """A fetch that fails stops the chain before the checker (MOR-5813 review)."""
    repo, _, _ = _clone_of_local_origin(tmp_path)
    _git(repo, "remote", "set-url", "origin", str(tmp_path / "no-such-origin.git"))
    completed, uv_args = _run_documented(tmp_path, repo, command)
    assert completed.returncode != 0, completed.stdout
    assert "no-such-origin.git" in completed.stderr, completed.stderr
    assert uv_args is None, f"the pre-flight ran the checker on cached refs: {uv_args}"


def test_skill_preflight_reads_a_fresh_origin_main(tmp_path: Path) -> None:
    """The chain writes origin/main itself, so a clone whose fetch refspec leaves
    main out cannot hand the checker a cached one."""
    repo, origin, seed = _clone_of_local_origin(tmp_path)
    # Plain fetches of this clone never update origin/main.
    _git(
        repo,
        "config",
        "remote.origin.fetch",
        "+refs/heads/release/*:refs/remotes/origin/release/*",
    )
    # v3.3.0 shipped while main stayed behind: main must be flagged.
    (seed / "pyproject.toml").write_text(_pyproject("3.3.0"), encoding="utf-8")
    (seed / "uv.lock").write_text(_uv_lock("3.3.0"), encoding="utf-8")
    _git(seed, "commit", "-qam", "release branch merged back")
    _git(seed, "push", "-q", str(origin), "HEAD:refs/heads/main")
    assert _git(repo, "rev-parse", "refs/remotes/origin/main") != _git(
        seed, "rev-parse", "HEAD"
    )
    completed, uv_args = _run_documented(
        tmp_path, repo, _skill_preflight_command("2c")
    )
    assert uv_args is not None, completed.stderr
    assert uv_args.strip() == (
        "run --no-project --python >=3.11 python "
        "scripts/release/check_main_version.py --ref origin/main"
    )
    assert completed.returncode == 1, completed.stderr
    assert (
        "version 3.3.0 at origin/main is not newer than latest release tag v3.3.0"
        in completed.stderr
    )


def test_bump_check_reads_the_commit_and_leaves_the_files_alone(
    tmp_path: Path,
) -> None:
    """Step 10.1: a committed stale uv.lock is a finding even when the working
    copy is already corrected, and the check rewrites nothing."""
    match = re.search(
        r"`(uv run [^`\n]*check_main_version\.py --ref HEAD)`", _skill_text()
    )
    assert match, "the release skill must verify the bump with --ref HEAD"
    repo = _build_repo_at(tmp_path / "bump", version="3.3.0")
    _git(repo, "tag", "-a", "v3.3.0", "-m", "v3.3.0")
    _build_commit(repo, "3.3.1.dev0", "3.3.0", "bump pyproject, uv.lock left stale")
    # The operator corrects uv.lock afterwards, without committing it.
    (repo / "uv.lock").write_text(_uv_lock("3.3.1.dev0"), encoding="utf-8")
    names = ("pyproject.toml", "uv.lock")
    before = {name: (repo / name).read_bytes() for name in names}
    completed, uv_args = _run_documented(tmp_path, repo, match.group(1))
    assert uv_args is not None, completed.stderr
    assert uv_args.startswith("run --no-project --python >=3.11 python ")
    assert completed.returncode == 1, completed.stdout + completed.stderr
    assert (
        "uv.lock version '3.3.0' != pyproject.toml version '3.3.1.dev0' at HEAD"
        in completed.stderr
    )
    assert {name: (repo / name).read_bytes() for name in names} == before
    # Only the operator's own correction is uncommitted (the checker copy this
    # test plants under scripts/ is untracked and left out here).
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout
    assert status == " M uv.lock\n", status


def _build_commit(repo: Path, version: str, lock_version: str, message: str) -> None:
    (repo / "pyproject.toml").write_text(_pyproject(version), encoding="utf-8")
    (repo / "uv.lock").write_text(_uv_lock(lock_version), encoding="utf-8")
    _git(repo, "commit", "-qam", message)
