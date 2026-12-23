#!/usr/bin/env python3
"""Validate the RX/TX radio-smoke receipts attached to a GitHub Release.

MOR-3839: live radio smoke is a mechanical condition of a PyPI publish.
``publish.yml``'s ``validate`` job downloads ``radio-smoke-rx.json`` and
``radio-smoke-tx.json`` from the release being published and runs::

    check_radio_smoke.py check --tag vX --git-sha SHA --rx rx.json --tx tx.json

before any build or PyPI upload starts. Exit 0 only when both fragments
validate: schema 1, matching ``kind``, ``core_version`` equal to the tag
version, ``git_sha`` equal to the tagged commit, ``verdict == "PASS"``, a
parseable non-future ``generated_at`` — plus, for the TX fragment, all five
sequences PASS with no stuck TX, no release debt and the radio back in RX,
and for the RX fragment a non-empty all-PASS ``radios`` map plus a
delivered-frame count on every listed ``audio_rows`` entry (MOR-5313).
Every violation prints one line to stderr; the exit status is non-zero
if any exist.

Stdlib only; needs Python >= 3.11 (tomllib). In CI it runs through
``uv run --no-project python`` on the matrix interpreter because the
runners' system python3 is 3.10. Fragment format contract:
``docs/development/release-gates.md``, section "Radio-smoke receipts".

MOR-3998: receipts naming a candidate also validate for the final when checks 0-4
all hold — one ``rc:`` line each, any git/parse error fails closed: (0) same candidate;
(1) tag resolves via ``refs/tags/`` and is an ancestor; (2) only identical-mode edits
of the three version files; (3) TOML revisions parse and match past the claimed version;
(4) changelog edits are limited to the release heading and compare links.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_REQUIREMENT_MESSAGE = (
    "check_radio_smoke.py needs Python 3.11+ (tomllib); "
    "run it with `uv run --no-project python`"
)


def _check_python_version(version: tuple[int, ...] = sys.version_info) -> int | None:
    """Return exit code 2 when ``version`` is too old, else None.

    Factored out so the guard is unit-testable without a subprocess.
    """
    if version < (3, 11):
        print(_REQUIREMENT_MESSAGE, file=sys.stderr)
        return 2
    return None


if _check_python_version() is not None:
    sys.exit(2)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import promotion_proof  # noqa: E402

SCHEMA = 1

TX_SEQUENCE_KEYS = (
    "single",
    "rekey_150ms",
    "rekey_immediate",
    "double_cycle",
    "force_off_inflight",
)


def _parse_generated_at(value: Any) -> tuple[datetime | None, str | None]:
    if not isinstance(value, str):
        return None, f"generated_at must be an ISO 8601 string, got {value!r}"
    # fromisoformat accepts a trailing "Z" only from Python 3.11 on.
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None, f"generated_at is not a parseable ISO 8601 timestamp: {value!r}"
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed, None


def _validate_tx(payload: dict[str, Any]) -> list[str]:
    violations: list[str] = []
    sequences = payload.get("sequences")
    if not isinstance(sequences, dict):
        violations.append(f"sequences must be an object, got {sequences!r}")
    else:
        if missing := [key for key in TX_SEQUENCE_KEYS if key not in sequences]:
            violations.append(f"sequences missing required keys: {', '.join(missing)}")
        if extra := sorted(key for key in sequences if key not in TX_SEQUENCE_KEYS):
            violations.append(f"sequences has unexpected keys: {', '.join(extra)}")
        for key in TX_SEQUENCE_KEYS:
            if key in sequences and sequences[key] != "PASS":
                violations.append(
                    f'sequences["{key}"] must be "PASS", got {sequences[key]!r}'
                )
    for key, expected in (
        ("stuck_tx", False),
        ("release_debt", False),
        ("ended_rx", True),
    ):
        value = payload.get(key)
        if not isinstance(value, bool) or value is not expected:
            violations.append(f"{key} must be {json.dumps(expected)}, got {value!r}")
    return violations


def _validate_rx_audio(payload: dict[str, Any]) -> list[str]:
    """MOR-5313: every claimed RX audio row carries a delivered-frame count."""
    if "audio_rows" not in payload:
        return []
    audio = payload["audio_rows"]
    if not isinstance(audio, dict):
        return [f"audio_rows must be an object, got {audio!r}"]
    violations = []
    for name in sorted(audio):
        entry = audio[name]
        if not isinstance(entry, dict):
            violations.append(f'audio_rows["{name}"] must be an object, got {entry!r}')
            continue
        verdict = entry.get("verdict")
        if verdict not in ("PASS", "FAIL", "NA"):
            violations.append(
                f'audio_rows["{name}"].verdict must be "PASS", "FAIL" or "NA", got {verdict!r}'
            )
        frames = entry.get("frames_received")
        if isinstance(frames, bool) or not isinstance(frames, int) or frames < 0:
            violations.append(
                f'audio_rows["{name}"].frames_received must be an integer >= 0, got {frames!r}'
            )
        elif verdict == "PASS" and frames < 1:
            violations.append(
                f'audio_rows["{name}"] claims "PASS" with {frames} delivered frames'
            )
    return violations


def _validate_rx(payload: dict[str, Any]) -> list[str]:
    radios = payload.get("radios")
    if not isinstance(radios, dict):
        return [f"radios must be an object, got {radios!r}"]
    if not radios:
        return ["radios must list at least one radio, got an empty map"]
    violations = [
        f'radios["{name}"] must be "PASS", got {verdict!r}'
        for name, verdict in sorted(radios.items())
        if verdict != "PASS"
    ]
    return violations + _validate_rx_audio(payload)


def _validate(
    payload: Any, kind: str, expected_version: str, expected_sha: str, now: datetime
) -> list[str]:
    if not isinstance(payload, dict):
        return ["top level is not a JSON object"]
    violations: list[str] = []
    schema = payload.get("schema")
    if isinstance(schema, bool) or schema != SCHEMA:
        violations.append(f"schema must be {SCHEMA}, got {schema!r}")
    if payload.get("kind") != kind:
        violations.append(f"kind must be {kind!r}, got {payload.get('kind')!r}")
    if payload.get("core_version") != expected_version:
        violations.append(
            f"core_version must be {expected_version!r} (the tag version), got {payload.get('core_version')!r}"
        )
    if payload.get("git_sha") != expected_sha:
        violations.append(
            f"git_sha must be {expected_sha!r}, got {payload.get('git_sha')!r}"
        )
    if payload.get("verdict") != "PASS":
        violations.append(f'verdict must be "PASS", got {payload.get("verdict")!r}')
    parsed, error = _parse_generated_at(payload.get("generated_at"))
    if error is not None:
        violations.append(error)
    elif parsed is not None and parsed > now:
        violations.append(
            f"generated_at {parsed.isoformat()} is in the future (now {now.isoformat()})"
        )
    violations.extend(_validate_tx(payload) if kind == "tx" else _validate_rx(payload))
    return violations


def _read_fragment(path: Path) -> tuple[Any, str | None]:
    """Read and JSON-parse one receipt file; the caller adds the kind prefix."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, f"file not found: {path}"
    except UnicodeDecodeError as exc:
        # A ValueError, not an OSError: crashing here hides the real violation.
        return None, f"invalid UTF-8 in {path}: {exc}"
    except OSError as exc:
        return None, f"cannot read {path}: {exc}"
    try:
        return json.loads(text), None
    except json.JSONDecodeError as exc:
        return None, f"malformed JSON in {path}: {exc}"


def _is_hex_sha(value: Any) -> bool:
    """True for a 40-character hex commit sha."""
    try:
        return isinstance(value, str) and len(value) == 40 and int(value, 16) >= 0
    except ValueError:
        return False


def _is_rc_of(version: Any, final_version: str) -> bool:
    """True when ``version`` is ``X.Y.ZrcN`` with the tag's X.Y.Z, N >= 1."""
    if not isinstance(version, str):
        return False
    head = final_version + "rc"
    tail = version[len(head) :] if version.startswith(head) else ""
    # All-digit with a nonzero digit means N >= 1, with no int() overflow trap.
    return bool(tail.isascii() and tail.isdigit() and tail.strip("0"))


def _git(repo: str, *args: str) -> tuple[int, bytes, str]:
    """Run git in ``repo``; never raise — failures are fail-closed lines."""
    try:
        completed = subprocess.run(
            ["git", "-C", repo, *args], capture_output=True, check=False
        )
    except OSError as exc:
        return 127, b"", f"cannot run git: {exc}"
    stderr = completed.stderr.decode("utf-8", errors="replace").strip()
    return completed.returncode, completed.stdout, stderr


def _resolve_candidate(
    rx_id: tuple[Any, Any], tx_id: tuple[Any, Any], want: tuple[str, str]
) -> tuple[tuple[str, str] | None, list[str]]:
    """Check 0: agree on one candidate from both fragments, or fail."""
    lines: list[str] = []
    for kind, (version, sha) in (("rx", rx_id), ("tx", tx_id)):
        if (version, sha) == want:
            continue
        elif version == want[0]:
            lines.append(f"{kind}: git_sha {sha!r} != final, nor a candidate")
        elif not _is_rc_of(version, want[0]):
            lines.append(f"{kind}: {version!r} is no {want[0]!r}rcN")
        elif not _is_hex_sha(sha):
            lines.append(f"{kind}: git_sha {sha!r} is not a 40-hex commit")
    if lines:
        return None, lines
    if rx_id == tx_id:
        return (rx_id[0], rx_id[1]), []
    if want in (rx_id, tx_id):
        return None, ["rc: rx and tx mix final and candidate receipts"]
    if rx_id[0] != tx_id[0]:
        return None, [f"rc: rx {rx_id[0]} vs tx {tx_id[0]}: different candidates"]
    return None, ["rc: rx and tx name different candidates"]


def _prove_version_only(
    repo: str, candidate: tuple[str, str], final_version: str, final_sha: str
) -> list[str]:
    """Checks 1-4: prove FINAL differs from the candidate only in the version."""
    candidate_version, candidate_sha = candidate
    tag = f"v{candidate_version}"
    # ``^0`` peels the tag like ``^{commit}``; MSYS git on Windows expands braces in an
    # argv built by a non-MSYS parent (MOR-6142).
    code, resolved, err = _git(repo, "rev-parse", "--verify", f"refs/tags/{tag}^0")
    resolved_sha = resolved.decode("ascii", errors="replace").strip()
    if code != 0 or not _is_hex_sha(resolved_sha):
        return [f"rc: tag {tag!r} does not resolve to a commit in {repo}"]
    if resolved_sha != candidate_sha:
        return [f"rc: tag {tag!r} points elsewhere, not {candidate_sha}"]
    code, _, _ = _git(repo, "merge-base", "--is-ancestor", candidate_sha, final_sha)
    if code != 0:
        return [f"rc: {tag} is no ancestor of the final {final_sha}"]
    result = promotion_proof.prove_promotion(
        repo,
        candidate_sha,
        final_sha,
        candidate_version=candidate_version,
        final_version=final_version,
    )
    return result.violations


def _check_pair(
    rx_path: Path, tx_path: Path, tag: str, expected_sha: str, repo: str, now: datetime
) -> tuple[list[str], str | None, str | None]:
    """Validate one RX/TX pair; exact final receipts skip the repo entirely.

    Returns (violations, ok message, tested commit). The tested commit is the one the
    radio smoke ran on and the proof above covers: the final itself, or the candidate.
    """
    expected_version = tag.removeprefix("v")
    rx_payload, rx_error = _read_fragment(rx_path)
    tx_payload, tx_error = _read_fragment(tx_path)
    fragments = (("rx", rx_payload, rx_error), ("tx", tx_payload, tx_error))
    if not all(
        error is None and isinstance(payload, dict) for _, payload, error in fragments
    ):
        # Unreadable or non-object fragments: the legacy per-fragment report.
        violations = []
        context = (expected_version, expected_sha)
        for kind, payload, error in fragments:
            if error is not None:
                violations.append(f"{kind}: {error}")
            else:
                for line in _validate(payload, kind, context[0], context[1], now):
                    violations.append(f"{kind}: {line}")
        return violations, None, None
    rx_id = (rx_payload.get("core_version"), rx_payload.get("git_sha"))
    tx_id = (tx_payload.get("core_version"), tx_payload.get("git_sha"))
    want = (expected_version, expected_sha)
    exact = rx_id == want and tx_id == want
    candidate, extra = (None, []) if exact else _resolve_candidate(rx_id, tx_id, want)
    context = candidate if candidate is not None else want
    violations = [
        f"{kind}: {line}"
        for kind, payload in (("rx", rx_payload), ("tx", tx_payload))
        for line in _validate(payload, kind, context[0], context[1], now)
    ]
    violations.extend(extra)
    if candidate is not None:
        proof = _prove_version_only(repo, candidate, expected_version, expected_sha)
        violations.extend(proof)
    if violations:
        return violations, None, None
    ok = f"radio smoke receipts OK: {rx_path.name} + {tx_path.name} for {tag} @ {expected_sha}"
    if exact:
        return [], ok, expected_sha
    tested = (
        f"(tested candidate v{candidate[0]} @ {candidate[1]}, version-only diff proven)"
    )
    return [], f"{ok} {tested}", candidate[1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="check_radio_smoke.py",
        description="Validate the radio-smoke receipts of a GitHub Release.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    check = subparsers.add_parser("check", help="validate the receipts")
    check.add_argument("--tag", required=True, help="release tag, e.g. v3.1.0")
    check.add_argument("--git-sha", required=True, help="the tagged commit SHA")
    check.add_argument("--rx", required=True, type=Path, help="radio-smoke-rx.json")
    check.add_argument("--tx", required=True, type=Path, help="radio-smoke-tx.json")
    check.add_argument("--repo", default=".", help="repo for the rc-to-final proof")
    check.add_argument(
        "--tested-sha-output",
        type=Path,
        help="append `tested_sha=<sha>` (GITHUB_OUTPUT format) once the receipts are valid",
    )
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    violations, message, tested_sha = _check_pair(
        args.rx, args.tx, args.tag, args.git_sha, args.repo, now
    )
    for line in violations:
        print(line, file=sys.stderr)
    if violations:
        print(
            f"radio smoke check FAILED: {len(violations)} violation(s)", file=sys.stderr
        )
        return 1
    print(message)
    if args.tested_sha_output is not None:
        with args.tested_sha_output.open("a", encoding="utf-8") as out:
            out.write(f"tested_sha={tested_sha}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
