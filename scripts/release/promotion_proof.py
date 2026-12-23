#!/usr/bin/env python3
"""Prove that a release final changes only explicitly permitted version lines."""

from __future__ import annotations

import argparse
import difflib
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping


@dataclass(frozen=True)
class ProofResult:
    ok: bool
    violations: list[str]
    candidate_sha: str | None = None
    final_sha: str | None = None


# A rule receives both complete blobs and versions; it returns file-specific violations.
FileRule = Callable[[str, str, str, str], list[str]]


def _git(repo: str, *args: str) -> tuple[int, bytes, str]:
    try:
        result = subprocess.run(
            ["git", "-C", repo, *args], capture_output=True, check=False
        )
    except OSError as exc:
        return 127, b"", str(exc)
    return (
        result.returncode,
        result.stdout,
        result.stderr.decode("utf-8", errors="replace"),
    )


def _resolve_commit(repo: str, rev: str, side: str) -> tuple[str | None, str | None]:
    # ``^0`` is the brace-free synonym of ``^{commit}`` (same tag peeling): MSYS git on
    # Windows expands braces in an argv built by a non-MSYS parent (MOR-6142).
    code, out, _ = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{rev}^0")
    sha = out.decode("ascii", errors="replace").strip()
    if code or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        return None, f"rc: cannot resolve {side} revision in {repo}"
    return sha, None


def _toml_at(
    repo: str, rev: str, path: str, side: str
) -> tuple[dict[str, Any] | None, str | None]:
    """Return ``(parsed TOML document, None)`` or ``(None, one rc: line)``."""
    code, out, err = _git(repo, "show", f"{rev}:{path}")
    if code != 0:
        return None, f"rc: cannot read {path} ({side}) in {repo}"
    try:
        return tomllib.loads(out.decode("utf-8")), None
    except ValueError:
        return None, f"rc: cannot parse {path} ({side}) in {repo}"


def _lock_entry(document: dict[str, Any], project: str) -> dict[str, Any] | None:
    """The single ``[[package]]`` entry named ``project``, else None."""
    packages = document.get("package")
    if not isinstance(packages, list):
        return None
    hits = [e for e in packages if isinstance(e, dict) and e.get("name") == project]
    return hits[0] if len(hits) == 1 else None


def _prove_tree(
    repo: str, candidate_sha: str, final_sha: str, allowed_paths: set[bytes]
) -> list[str]:
    """Allow only identical-mode modifications of configured files."""
    code, out, err = _git(
        repo,
        "diff-tree",
        "-r",
        "--raw",
        "--no-renames",
        "--no-abbrev",
        "-z",
        candidate_sha,
        final_sha,
        "--",
    )
    if code != 0:
        return [f"rc: cannot diff candidate..final in {repo}"]
    entries = out.split(b"\x00")
    if entries[-1:] != [b""] or len(entries) % 2 != 1:
        return [f"rc: cannot parse diff-tree output in {repo}"]
    lines: list[str] = []
    for index in range(0, len(entries) - 1, 2):
        info, path = entries[index], entries[index + 1]
        fields = info.split(b" ")
        good = (
            len(fields) == 5
            and fields[4] == b"M"
            and fields[0:2] == [b":100644", b"100644"]
            and path in allowed_paths
        )
        if not good:
            status = (
                fields[4].decode("ascii", errors="replace") if len(fields) == 5 else "?"
            )
            name = path.decode("utf-8", errors="replace")
            lines.append(f"rc: {name} ({status}) is not a version-only change")
    return lines


def _prove_toml_versions(
    repo: str, cand: tuple[str, str], final: tuple[str, str]
) -> list[str]:
    """Check 3: the TOML documents match past the one version each side claims."""
    candidate_version, candidate_sha = cand
    final_version, final_sha = final
    lines: list[str] = []
    cand_py, error = _toml_at(repo, candidate_sha, "pyproject.toml", "candidate")
    final_py, error2 = _toml_at(repo, final_sha, "pyproject.toml", "final")
    if error is not None or error2 is not None:
        return [error or error2]
    cand_p, final_p = cand_py.get("project"), final_py.get("project")
    if not isinstance(cand_p, dict) or not isinstance(final_p, dict):
        return ["rc: pyproject.toml has no [project] table at one of the commits"]
    project = final_p.get("name")
    if not isinstance(project, str) or cand_p.get("name") != project:
        return ["rc: pyproject.toml [project] name is missing or differs"]
    cand_v, final_v = cand_p.get("version"), final_p.get("version")
    if cand_v != candidate_version:
        lines.append(f"rc: pyproject.toml rc {cand_v!r} != {candidate_version!r}")
    if final_v != final_version:
        lines.append(f"rc: pyproject.toml final {final_v!r} != {final_version!r}")
    if (cand_v, final_v) == (candidate_version, final_version):
        del cand_p["version"], final_p["version"]
        if cand_py != final_py:
            lines.append("rc: pyproject.toml differs past the version")
    cand_lock, error = _toml_at(repo, candidate_sha, "uv.lock", "candidate")
    final_lock, error2 = _toml_at(repo, final_sha, "uv.lock", "final")
    if error is not None or error2 is not None:
        return [*lines, error or error2]
    cand_e, final_e = _lock_entry(cand_lock, project), _lock_entry(final_lock, project)
    if cand_e is None or final_e is None:
        return [*lines, f"rc: uv.lock has no single {project!r} package entry"]
    cand_lv, final_lv = cand_e.get("version"), final_e.get("version")
    if cand_lv != candidate_version:
        lines.append(f"rc: uv.lock rc {cand_lv!r} != {candidate_version!r}")
    if final_lv != final_version:
        lines.append(f"rc: uv.lock final {final_lv!r} != {final_version!r}")
    if (cand_lv, final_lv) == (candidate_version, final_version):
        del cand_e["version"], final_e["version"]
        if cand_lock != final_lock:
            lines.append(f"rc: uv.lock differs past the {project} version")
    return lines


def _version_lines(old: str, new: str, candidate: str, final: str) -> list[str]:
    """Permit only substitution of the claimed version on a version assignment line."""
    pattern = re.compile(r"^\s*version\s*=\s*[\"']" + re.escape(candidate) + r"[\"']")
    return _compare_lines(
        old, new, lambda line: bool(pattern.match(line)), candidate, final
    )


def _changelog_lines(old: str, new: str, candidate: str, final: str) -> list[str]:
    def permitted(line: str) -> bool:
        heading = line.startswith(f"## [{candidate}]")
        link = bool(re.match(r"^\[[^]]+\]:\s*\S*/compare/\S+", line))
        return heading or link

    return _compare_lines(old, new, permitted, candidate, final)


def _compare_lines(
    old: str, new: str, permitted: Callable[[str], bool], candidate: str, final: str
) -> list[str]:
    before, after = old.splitlines(keepends=True), new.splitlines(keepends=True)
    changes: list[str] = []
    for op, i, j, k, end in difflib.SequenceMatcher(
        None, before, after, autojunk=False
    ).get_opcodes():
        if op == "equal":
            continue
        left, right = before[i:j], after[k:end]
        valid = len(left) == len(right) and all(
            permitted(a) and candidate in a and a.replace(candidate, final) == b
            for a, b in zip(left, right)
        )
        if not valid:
            detail = (right or left or [""])[0].rstrip("\r\n")
            changes.append(f"line {k + 1 if right else i + 1}: {detail}")
    return changes


CORE_RULES: Mapping[str, FileRule] = {
    "pyproject.toml": _version_lines,
    "uv.lock": _version_lines,
    "docs/CHANGELOG.md": _changelog_lines,
}


def check_candidate(repo: str | Path, candidate: str) -> ProofResult:
    """Check Core candidate versions and that its release heading is present."""
    repo = str(repo)
    candidate, error = _resolve_commit(repo, candidate, "candidate")
    if error or candidate is None:
        return ProofResult(False, [error or "rc: cannot resolve candidate revision"])
    py, error = _toml_at(repo, candidate, "pyproject.toml", "candidate")
    if error or py is None:
        return ProofResult(False, [error or "rc: cannot read pyproject.toml"])
    project = py.get("project")
    if not isinstance(project, dict):
        return ProofResult(False, ["rc: pyproject.toml has no [project] table"])
    version, name = project.get("version"), project.get("name")
    rc_pattern = r"[0-9]+\.[0-9]+\.[0-9]+rc[1-9][0-9]*"
    if not isinstance(version, str) or not re.fullmatch(rc_pattern, version):
        return ProofResult(False, ["rc: pyproject.toml version is not X.Y.ZrcN"])
    lock, error = _toml_at(repo, candidate, "uv.lock", "candidate")
    violations: list[str] = []
    if error or lock is None:
        violations.append(error or "rc: cannot read uv.lock")
    else:
        entry = _lock_entry(lock, name) if isinstance(name, str) else None
        if entry is None or entry.get("version") != version:
            violations.append(
                "rc: uv.lock project version does not match pyproject.toml"
            )
    code, blob, _ = _git(repo, "show", f"{candidate}:docs/CHANGELOG.md")
    final = version[: version.rindex("rc")]
    headings = (f"## [{version}]", f"## [{final}]")
    if code or not any(
        line.startswith(headings)
        for line in blob.decode("utf-8", errors="replace").splitlines()
    ):
        violations.append("rc: docs/CHANGELOG.md lacks candidate or final heading")
    return ProofResult(not violations, violations, candidate)


def prove_promotion(
    repo: str | Path,
    candidate: str,
    final: str,
    *,
    rules: Mapping[str, FileRule] | None = None,
    candidate_version: str | None = None,
    final_version: str | None = None,
) -> ProofResult:
    """Compare commit trees; custom rules replace Core rules and own version validation.

    Rules receive old/new text and candidate/final versions and return violations.
    For Core, versions are inferred from pyproject.toml unless explicitly supplied.
    """
    repo = str(repo)
    candidate, candidate_error = _resolve_commit(repo, candidate, "candidate")
    final, final_error = _resolve_commit(repo, final, "final")
    if candidate_error or final_error or candidate is None or final is None:
        return ProofResult(False, [e for e in (candidate_error, final_error) if e])
    core = rules is None
    rules = CORE_RULES if core else rules
    violations = _prove_tree(repo, candidate, final, {p.encode() for p in rules})
    if core:
        for rev, side in ((candidate, "candidate"), (final, "final")):
            doc, error = _toml_at(repo, rev, "pyproject.toml", side)
            if error or doc is None:
                violations.append(error or "rc: cannot read pyproject.toml")
                continue
            project = doc.get("project")
            version = project.get("version") if isinstance(project, dict) else None
            if side == "candidate" and candidate_version is None:
                candidate_version = version if isinstance(version, str) else None
            if side == "final" and final_version is None:
                final_version = version if isinstance(version, str) else None
        if candidate_version is not None and final_version is not None:
            if not re.fullmatch(
                re.escape(final_version) + r"rc[1-9][0-9]*", candidate_version
            ):
                violations.append("rc: pyproject.toml candidate is not an rc of final")
            violations.extend(
                _prove_toml_versions(
                    repo, (candidate_version, candidate), (final_version, final)
                )
            )
    if not isinstance(candidate_version, str) or not isinstance(final_version, str):
        violations.append("rc: candidate and final versions are required")
        return ProofResult(False, violations, candidate, final)
    for path, rule in rules.items():
        blobs: list[str] = []
        for rev, side in ((candidate, "candidate"), (final, "final")):
            code, out, _ = _git(repo, "show", f"{rev}:{path}")
            try:
                if code:
                    raise ValueError("git show failed")
                blobs.append(out.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                violations.append(f"rc: cannot read {path} ({side}) in {repo}")
                break
        if len(blobs) == 2:
            violations.extend(
                f"rc: {path}: {v}"
                for v in rule(blobs[0], blobs[1], candidate_version, final_version)
            )
    return ProofResult(not violations, violations, candidate, final)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check")
    check.add_argument("--candidate", required=True)
    check.add_argument("--final")
    check.add_argument("--candidate-only", action="store_true")
    check.add_argument("--repo", default=".")
    args = parser.parse_args()
    if args.candidate_only == bool(args.final):
        parser.error("provide either --final or --candidate-only")
    if args.candidate_only:
        result = check_candidate(args.repo, args.candidate)
    else:
        result = prove_promotion(args.repo, args.candidate, args.final)
    if result.ok:
        commits = f"candidate={result.candidate_sha}"
        if result.final_sha is not None:
            commits += f" final={result.final_sha}"
        print(f"promotion proof: OK {commits}")
    else:
        for violation in result.violations:
            print(violation, file=sys.stderr)
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
