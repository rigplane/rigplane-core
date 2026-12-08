"""Compare two ``rigplane validate --json`` artifacts from consecutive bench nights.

Both inputs are projected through ``rigplane.validation.normalize_artifact``
first, so timestamps, evidence and the transport endpoint never show up as
changes, and a normalized file compares equal to the raw artifact it came from.

Usage: night_diff.py PREVIOUS CURRENT [--label NAME] [--raw RAW]

Prints a Markdown summary to stdout: every added, removed and changed check;
how many checks are ``fail``/``blocked`` tonight; and, with ``--raw``, the
reasons of tonight's skipped checks, grouped by reason with their check ids.
The reasons come from ``evidence["reason"]`` of the raw artifact, the field the
producers of a skip write. Nothing else is read from it: the raw artifact
records the transport endpoint, which must not reach the summary. A missing
raw file or a skip without a reason is not an error.

Exit 1 only when, against the previous night, a check was removed, or a check
is ``fail``/``blocked`` tonight and was not before (it passed, skipped, had any
other status, or is new). A red run names each. Not red, only listed in the
diff: ``fail -> skip``, ``pass -> skip``, ``fail -> blocked`` and declaration /
failure-domain drift. Without a previous night the exit is 0.

GitHub annotations go to stderr, because the workflow redirects stdout into
diff.md and the runner would never see them there: one ``::warning::`` when
checks are ``fail``/``blocked`` tonight, and its own ``::warning::`` naming the
checks that went from ``pass`` to ``skip`` (a passing check that starts
skipping can hide a regression). Neither changes the exit code.

The verdict rule lives here. ``rigplane.validation.gating`` is left alone: it
gates releases through ``rigplane validate --gate``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from rigplane.validation import normalize_artifact
from rigplane.validation.schema import CheckStatus

_FAILING = frozenset({CheckStatus.FAIL.value, CheckStatus.BLOCKED.value})
_PASS = CheckStatus.PASS.value
_SKIP = CheckStatus.SKIP.value
_NO_REASON = "(no reason)"


def _read(path: Path) -> dict[str, Any] | None:
    """Load an optional JSON artifact; ``None`` when the file does not exist."""
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def _rows(artifact: dict[str, Any]) -> dict[str, dict[str, Any]]:
    checks: list[dict[str, Any]] = normalize_artifact(artifact)["checks"]  # type: ignore[assignment]
    return {str(row["check_id"]): row for row in checks}


def diff_artifacts(
    previous: dict[str, Any], current: dict[str, Any]
) -> dict[str, list[Any]]:
    """Return the check ids added and removed, and per-field changes, by id."""
    before = _rows(previous)
    after = _rows(current)
    changed = []
    for check_id in sorted(before.keys() & after.keys()):
        fields = {
            key: [before[check_id].get(key), after[check_id].get(key)]
            for key in sorted(
                (before[check_id].keys() | after[check_id].keys()) - {"check_id"}
            )
            if before[check_id].get(key) != after[check_id].get(key)
        }
        if fields:
            changed.append({"check_id": check_id, "fields": fields})
    return {
        "added": sorted(after.keys() - before.keys()),
        "removed": sorted(before.keys() - after.keys()),
        "changed": changed,
    }


def regressions(
    before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]
) -> list[str]:
    """What makes tonight red, one line each.

    A removed check, or a check that is ``fail``/``blocked`` tonight and was
    not on the previous night. Anything else that changed stays in the diff
    without being red.
    """
    red = [
        f"`{check_id}`: removed (was {before[check_id].get('status')})"
        for check_id in sorted(before.keys() - after.keys())
    ]
    for check_id in sorted(after):
        status = after[check_id].get("status")
        was = before.get(check_id)
        newly_failing = status in _FAILING and (
            was is None or was.get("status") not in _FAILING
        )
        if not newly_failing:
            continue
        red.append(
            f"`{check_id}`: new ({status})"
            if was is None
            else f"`{check_id}`: {was['status']} -> {status}"
        )
    return red


def now_skipping(
    before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]
) -> list[str]:
    """Checks that passed on the previous night and skip tonight."""
    return sorted(
        check_id
        for check_id, row in after.items()
        if row.get("status") == _SKIP
        and before.get(check_id, {}).get("status") == _PASS
    )


def still_failing(rows: dict[str, dict[str, Any]]) -> list[str]:
    """Ids of the checks that are ``fail``/``blocked``."""
    return sorted(
        check_id for check_id, row in rows.items() if row.get("status") in _FAILING
    )


def skip_reasons(raw: dict[str, Any]) -> dict[str, list[str]]:
    """Reasons of a raw artifact's skipped checks, each with its check ids.

    Reads only ``check_id``, ``status`` and ``evidence["reason"]``: the raw
    artifact also records the transport endpoint, which must not be printed.
    A skip without a reason is grouped under ``_NO_REASON``.
    """
    reasons: dict[str, list[str]] = {}
    for level in raw.get("levels", []):
        for check in level.get("checks", []):
            if check.get("status") != _SKIP:
                continue
            reason = check.get("evidence", {}).get("reason")
            reasons.setdefault(reason or _NO_REASON, []).append(str(check["check_id"]))
    return {reason: sorted(ids) for reason, ids in reasons.items()}


def render(diff: dict[str, list[Any]], label: str) -> str:
    lines = [
        f"### {label}: {len(diff['added'])} added, {len(diff['removed'])} removed, "
        f"{len(diff['changed'])} changed"
    ]
    lines += [f"- added `{check_id}`" for check_id in diff["added"]]
    lines += [f"- removed `{check_id}`" for check_id in diff["removed"]]
    for entry in diff["changed"]:
        parts = ", ".join(
            f"{key} {old} -> {new}" for key, (old, new) in entry["fields"].items()
        )
        lines.append(f"- `{entry['check_id']}`: {parts}")
    return "\n".join(lines)


def _render_skip_reasons(reasons: dict[str, list[str]]) -> str:
    """One bullet per reason, naming the checks it skipped."""
    if not reasons:
        return "skip reasons:\n- none"
    return "\n".join(
        ["skip reasons:"]
        + [
            f"- {reason}: " + ", ".join(f"`{check_id}`" for check_id in ids)
            for reason, ids in reasons.items()
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("previous", type=Path)
    parser.add_argument("current", type=Path)
    parser.add_argument(
        "--label", default="validate", help="job label, named in the annotations"
    )
    parser.add_argument(
        "--raw",
        type=Path,
        help="tonight's raw artifact: adds the reasons of the skipped checks",
    )
    args = parser.parse_args(argv)
    previous = _read(args.previous)
    current = json.loads(args.current.read_text(encoding="utf-8"))
    before = _rows(previous or {})
    after = _rows(current)

    sections = [
        render(diff_artifacts(previous, current), args.label)
        if previous is not None
        else f"### {args.label}: no previous night to compare against"
    ]
    raw = _read(args.raw) if args.raw is not None else None
    if raw is not None:
        sections.append(_render_skip_reasons(skip_reasons(raw)))
    failing = still_failing(after)
    sections.append(
        "\n".join(
            [f"still failing: {len(failing)}"]
            + [f"- `{check_id}` ({after[check_id]['status']})" for check_id in failing]
        )
    )
    # A first night has nothing to compare against: nothing is red.
    red = regressions(before, after) if previous is not None else []
    if red:
        sections.append("\n".join(["Regressions:", *(f"- {line}" for line in red)]))
    print("\n\n".join(sections))

    amber = []
    if failing:
        amber.append(
            f"::warning::{args.label}: still failing: {len(failing)} "
            f"({', '.join(failing)})"
        )
    skipping = now_skipping(before, after)
    if skipping:
        amber.append(f"::warning::{args.label}: pass -> skip: {', '.join(skipping)}")
    # The workflow redirects stdout into diff.md; the runner reads stderr.
    for line in amber:
        print(line, file=sys.stderr)
    return 1 if red else 0


if __name__ == "__main__":
    sys.exit(main())
