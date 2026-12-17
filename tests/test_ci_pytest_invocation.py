"""Pins that no workflow's pytest invocation excludes `tests/integration`.

Nine tests under `tests/integration/` were red for nine days after commit
`6bdb5846` and nobody was told, because `--ignore=tests/integration` on the
pytest invocation in all three workflows (`quick.yml`, `full.yml`,
`publish.yml`) meant nothing in CI ever collected that directory. #2808
fixed the tests; #2810 removed the flag from all three workflows. That fixes
the immediate incident but leaves nothing that turns red if the flag is ever
reintroduced — this test is that guard.

Same regex-extraction approach as `test_ci_path_filters.py`: this repo has
no YAML-parsing dependency declared for tests to use (PyYAML is present only
transitively, via a docs tool), and the `run:` step bodies here are shell
script block scalars, not structure a workflow schema exposes as data. A
regex anchored on the known `uv run pytest tests/` invocation is simpler and
does not risk that dependency disappearing.

`quick.yml` and `full.yml` write this invocation as a shell line
continuation (`... \\` then `| tee pytest-output.txt` on the next physical
line) — exactly where a flag would naturally land if someone wrapped the
command further. Backslash-newline continuations are folded to a single
space before matching so a flag placed on a continuation line is not
invisible to the pin.

Honest limit: this proves the flag string is absent from the pytest
invocation text in the three tracked workflow files, continuation lines
included. It says nothing about a future workflow file this repo might add,
a different invocation shape (e.g. `python -m pytest`, a different working
directory, or an invocation built from a shell variable), or a flag with
equivalent effect expressed a different way (e.g. `-k 'not integration'`, a
marker deselect, or a `pyproject.toml` `addopts` change) — those would need
a matching assertion added here, or they would drift the same way this one
did.

Also pins that the `Run tests` job in each of those three workflows checks
out with `fetch-depth` of at least 2 (`0`, a full-history checkout, counts:
publish.yml needs it for the rc receipt gate).

Also pins the `-m` marker selection. `pyproject.toml` `addopts` deselects the
`slow` and `benchmark` tests, and a `-m` on the command line replaces that
expression. `publish.yml`, which runs when a release is published, passes
`-m 'not benchmark'`; `quick.yml` passes no `-m`; `full.yml` passes one only
when `inputs.rc` is true or the run is a release-candidate tag. `full.yml` writes that choice as one
`${{ (inputs.rc || github.ref_type == 'tag') && '...' || '' }}` expression,
which `_marker_selection` evaluates for `rc` true, false and unset on a branch
and on a tag instead of matching its text. These
pins read the `uv run pytest tests/` line, so a `-m` on a later physical line
of a `run: >` block, such as `quick.yml`'s web-subset step, is not seen.

Also pins `full.yml`'s triggers (schedule, dispatch, release-candidate tags,
and no push to `main`: the merge queue already tested that tree, MOR-3878)
and its two jobs so that an accidental guard regression — a dropped trigger,
or a `jobs.test`/`jobs.capture-harness` `if:` other than the freshness guard
that silently disables the matrix — turns red.

Also pins that `full.yml`'s `test` job `timeout-minutes` uses the same
`(inputs.rc || github.ref_type == 'tag')` gate as its `Run tests` marker
expression, evaluated to 60 minutes when that gate is true and 25 otherwise.
"""

from __future__ import annotations

import json
import re
import shlex
import tomllib
from pathlib import Path

import pytest

WORKFLOWS_DIR = Path(__file__).resolve().parent.parent / ".github" / "workflows"

WORKFLOW_FILES = ("quick.yml", "full.yml", "publish.yml")

_PYTEST_INVOCATION_RE = re.compile(r"uv run pytest tests/[^\n]*")

# All three workflows name the pytest step "Run tests" at the same 6-space
# step indent. Captures everything from that step's `name:` line up to (not
# including) the next step at the same indent, or end of file.
_RUN_TESTS_STEP_RE = re.compile(
    r"^      - name: Run tests\n(.*?)(?=^      - name:|\Z)",
    re.DOTALL | re.MULTILINE,
)

# Job entries are `  name:` keys whose bodies run to the next sibling key.
# Top-level `on:` keys share that shape but never contain `Run tests`.
_JOB_RE = re.compile(
    r"^  ([A-Za-z_][\w-]*):\n(.*?)(?=^  [A-Za-z_][\w-]*:|\Z)",
    re.DOTALL | re.MULTILINE,
)

# The checkout step inside a job, from its `uses:` line to the next step.
_CHECKOUT_STEP_RE = re.compile(
    r"^      - uses: actions/checkout@.*?(?=^      - |\Z)",
    re.DOTALL | re.MULTILINE,
)

_FETCH_DEPTH_RE = re.compile(r"fetch-depth:\s*(\d+)")

PYPROJECT = WORKFLOWS_DIR.parent.parent / "pyproject.toml"

# The one expression shape `full.yml` uses to choose the marker flags:
# `${{ (inputs.rc || github.ref_type == 'tag') && '<flags when true>' || '<flags otherwise>' }}`.
_RC_GATE_RE = re.compile(
    r"\$\{\{\s*\(inputs\.rc\s*\|\|\s*github\.ref_type\s*==\s*'tag'\)"
    r"\s*&&\s*'(?P<on>(?:[^']|'')*)'"
    r"\s*\|\|\s*'(?P<off>(?:[^']|'')*)'\s*\}\}"
)

# Same gate shape as _RC_GATE_RE, but the branches are numeric job timeouts.
_RC_TIMEOUT_GATE_RE = re.compile(
    r"\$\{\{\s*\(inputs\.rc\s*\|\|\s*github\.ref_type\s*==\s*'tag'\)"
    r"\s*&&\s*(?P<on>\d+)"
    r"\s*\|\|\s*(?P<off>\d+)\s*\}\}"
)

# The shared condition prefix in both gate expressions above.
_RC_GATE_CONDITION_RE = re.compile(
    r"\(inputs\.rc\s*\|\|\s*github\.ref_type\s*==\s*'tag'\)"
)

_TEST_JOB_TIMEOUT_RE = re.compile(
    r"^    timeout-minutes:\s*(?P<expr>.+)$",
    re.MULTILINE,
)

# The body of the `rc` input under `workflow_dispatch:` in full.yml.
_RC_INPUT_RE = re.compile(
    r"^  workflow_dispatch:\n    inputs:\n      rc:\n((?:        .*\n)+)",
    re.MULTILINE,
)


# Text from `jobs:` to end-of-file, so trigger keys like `push:` under `on:`
# are not mistaken for job names by _JOB_RE.
def _jobs_text(workflow_name: str) -> str:
    text = (WORKFLOWS_DIR / workflow_name).read_text()
    idx = text.find("\njobs:\n")
    assert idx != -1, f"{workflow_name} has no `jobs:` section"
    return text[idx:]


# A job body extracted by _JOB_RE from _jobs_text. The body starts at the
# first content line after the job name line; job-level `if:` is at that
# indent (4 spaces under `jobs:`). Step-level `if:` in `full.yml` is at
# 8-space or 10-space indent, so `^    if:` does not match those.
_JOB_IF_KEY_RE = re.compile(r"^    if:", re.MULTILINE)

# The `push:` trigger inside the `on:` section: its body from `push:` to the
# next sibling key at 2-space indent or end of section.
_PUSH_TRIGGER_RE = re.compile(
    r"^  push:\n(.*?)(?=^  \w|\Z)",
    re.DOTALL | re.MULTILINE,
)

# Isolates the `on:` section: from `\non:\n` to the next zero-indent
# top-level key or end-of-file.
_ON_SECTION_RE = re.compile(r"^on:\n(.*?)(?=^\w|\Z)", re.DOTALL | re.MULTILINE)


# Normalized non-comment, non-empty lines for comparing trigger bodies.
def _non_comment_lines(text: str) -> list[str]:
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() != "" and not line.strip().startswith("#")
    ]


def _on_section(workflow_name: str) -> str:
    text = (WORKFLOWS_DIR / workflow_name).read_text()
    match = _ON_SECTION_RE.search(text)
    assert match, f"{workflow_name} has no `on:` section"
    return match.group(1)


def _push_trigger_body(workflow_name: str) -> str:
    on_sec = _on_section(workflow_name)
    match = _PUSH_TRIGGER_RE.search(on_sec)
    assert match, f"{workflow_name} has no `push:` trigger under `on:`"
    return match.group(1)


def _pytest_invocations(workflow_name: str) -> list[str]:
    text = (WORKFLOWS_DIR / workflow_name).read_text()
    # Fold shell line continuations first: `... \` + newline is one physical
    # command, and a flag added on the continuation line would otherwise be
    # past the `[^\n]*` boundary and invisible to this pin.
    folded_text = text.replace("\\\n", " ")
    invocations = _PYTEST_INVOCATION_RE.findall(folded_text)
    assert invocations, (
        f"no `uv run pytest tests/` invocation found in {workflow_name} — "
        "update this pin if the workflow's test step was restructured"
    )
    return invocations


def _run_tests_step_body(workflow_name: str) -> str:
    text = (WORKFLOWS_DIR / workflow_name).read_text()
    match = _RUN_TESTS_STEP_RE.search(text)
    assert match, (
        f"no `Run tests` step found in {workflow_name} — update this pin if "
        "the step was renamed or restructured"
    )
    return match.group(1)


def _rc_gate_condition(expr: str) -> str:
    match = _RC_GATE_CONDITION_RE.search(expr)
    assert match, (
        f"no `(inputs.rc || github.ref_type == 'tag')` gate in {expr!r} — "
        "extend the pin if full.yml gates RC another way"
    )
    return match.group(0)


def _rc_gated_timeout(expr: str, *, rc: bool | None = None, tag: bool = False) -> int:
    """The minutes `expr` gives when `inputs.rc` is `rc` (or the run is on a tag)."""
    rendered = _RC_TIMEOUT_GATE_RE.sub(
        lambda m: str(int(m["on"]) if rc or tag else int(m["off"])), expr
    )
    assert "${{" not in rendered, (
        f"an expression this pin does not evaluate is in {expr!r} — "
        "extend `_RC_TIMEOUT_GATE_RE` if the workflow gates timeout another way"
    )
    return int(rendered.strip())


def _marker_selection(
    command: str, *, rc: bool | None = None, tag: bool = False
) -> list[str]:
    """The `-m` expressions `command` passes when `inputs.rc` is `rc` (or the
    run is on a tag)."""
    rendered = _RC_GATE_RE.sub(
        lambda m: (m["on"] if rc or tag else m["off"]).replace("''", "'"), command
    )
    assert "${{" not in rendered, (
        f"an expression this pin does not evaluate is in {command!r} — "
        "extend `_RC_GATE_RE` if the workflow gates the selection another way"
    )
    tokens = shlex.split(rendered)
    selected = []
    for index, token in enumerate(tokens):
        if token == "-m":
            selected.append(tokens[index + 1])
        elif token.startswith("-m") and not token.startswith("--"):
            selected.append(token[2:])
    return selected


def test_no_workflow_excludes_integration_tests() -> None:
    for workflow_name in WORKFLOW_FILES:
        for invocation in _pytest_invocations(workflow_name):
            assert "--ignore=tests/integration" not in invocation, (
                f"{workflow_name} excludes tests/integration from its pytest "
                "invocation again — this is the same shape of incident that "
                "left tests/integration/ uncollected and red for nine days "
                "(commit 6bdb5846, fixed by #2808/#2810)"
            )
        # Checked separately, over the whole `Run tests` step body rather
        # than only the matched invocation line: a YAML folded block scalar
        # (`run: >`) puts the flag on its own physical line and folds it
        # into the shell command only at YAML-parse time, so it would never
        # appear inside `[^\n]*` above yet would still reach the shell.
        step_body = _run_tests_step_body(workflow_name)
        assert "--ignore=tests/integration" not in step_body, (
            f"{workflow_name}'s `Run tests` step body contains "
            "--ignore=tests/integration outside the matched invocation "
            "line — likely a folded (`run: >`) or otherwise reshaped "
            "block scalar smuggling the flag back in"
        )


def _run_tests_job_body(workflow_name: str) -> str:
    text = (WORKFLOWS_DIR / workflow_name).read_text()
    bodies = [body for _, body in _JOB_RE.findall(text) if "name: Run tests" in body]
    assert bodies, (
        f"no job with a `Run tests` step found in {workflow_name} — update "
        "this pin if the workflow was restructured"
    )
    return bodies[0]


def test_run_tests_job_checks_out_at_least_two_commits() -> None:
    for workflow_name in WORKFLOW_FILES:
        job_body = _run_tests_job_body(workflow_name)
        checkouts = _CHECKOUT_STEP_RE.findall(job_body)
        assert checkouts, (
            f"no actions/checkout step in {workflow_name}'s `Run tests` job"
        )
        for checkout in checkouts:
            depth_match = _FETCH_DEPTH_RE.search(checkout)
            depth = int(depth_match.group(1)) if depth_match else None
            # fetch-depth 0 is a full-history checkout (actions/checkout),
            # a superset of the depth >= 2 the monotonic comparison needs;
            # publish.yml needs it for the rc receipt gate (MOR-3998).
            assert depth is not None and (depth == 0 or depth >= 2), (
                f"{workflow_name}'s `Run tests` job checkout has fetch-depth "
                f"{depth!r} (None is the checkout default of 1) — the suite "
                "includes a monotonic comparison against the parent commit, "
                "which needs the parent in the checkout"
            )


def test_pyproject_deselects_slow_tests_by_default() -> None:
    options = tomllib.loads(PYPROJECT.read_text())["tool"]["pytest"]["ini_options"]
    assert any("not slow" in m for m in _marker_selection(options["addopts"])), (
        "pyproject.toml addopts no longer deselects `slow` tests, so every "
        "build that passes no `-m` would run them"
    )


def test_quick_passes_no_marker_selection() -> None:
    for invocation in _pytest_invocations("quick.yml"):
        assert _marker_selection(invocation) == [], (
            "quick.yml passes its own `-m`, replacing the `addopts` default "
            f"that deselects `slow` tests: {invocation!r}"
        )


def test_publish_validate_runs_the_slow_tests() -> None:
    for invocation in _pytest_invocations("publish.yml"):
        assert _marker_selection(invocation) == ["not benchmark"], (
            "publish.yml must pass `-m 'not benchmark'`, which replaces the "
            f"`addopts` default that deselects `slow` tests: {invocation!r}"
        )


def test_full_runs_the_slow_tests_only_for_an_rc_dispatch_or_rc_tag() -> None:
    for invocation in _pytest_invocations("full.yml"):
        assert _marker_selection(invocation, rc=True) == ["not benchmark"], (
            f"an RC dispatch of full.yml does not select `-m 'not benchmark'`: {invocation!r}"
        )
        assert _marker_selection(invocation, tag=True) == ["not benchmark"], (
            f"an RC tag run of full.yml does not select `-m 'not benchmark'`: {invocation!r}"
        )
        for rc in (False, None):
            assert _marker_selection(invocation, rc=rc) == [], (
                f"full.yml selects markers when `rc` is {rc!r}: {invocation!r}"
            )


def test_full_test_job_timeout_matches_rc_gate_used_for_marker_selection() -> None:
    test_job = _job_body("full.yml", "test")
    timeout_match = _TEST_JOB_TIMEOUT_RE.search(test_job)
    assert timeout_match, "full.yml `test` job has no `timeout-minutes`"
    timeout_expr = timeout_match.group("expr")

    for invocation in _pytest_invocations("full.yml"):
        assert _rc_gate_condition(timeout_expr) == _rc_gate_condition(invocation), (
            "full.yml `test` job timeout and `Run tests` marker use different "
            "RC gates — keep `(inputs.rc || github.ref_type == 'tag')` identical"
        )

    assert _rc_gated_timeout(timeout_expr, rc=True) == 60
    assert _rc_gated_timeout(timeout_expr, rc=False) == 40
    assert _rc_gated_timeout(timeout_expr, rc=None) == 40
    assert _rc_gated_timeout(timeout_expr, tag=True) == 60

    with pytest.raises(AssertionError, match="does not evaluate"):
        _rc_gated_timeout(
            "${{ (inputs.rc || github.ref_type == 'tag') && 60 || }}",
            rc=True,
        )


def test_full_declares_a_boolean_rc_input_defaulting_to_false() -> None:
    match = _RC_INPUT_RE.search((WORKFLOWS_DIR / "full.yml").read_text())
    assert match, "no `rc` input under `workflow_dispatch` in full.yml"
    body = match.group(1)
    assert re.search(r"^\s+type:\s*boolean\s*$", body, re.MULTILINE), body
    assert re.search(r"^\s+default:\s*false\s*$", body, re.MULTILINE), body


def test_full_runs_on_schedule_dispatch_and_rc_tags_not_on_a_push_to_main() -> None:
    on_sec = _on_section("full.yml")
    assert re.search(r"^  schedule:\n", on_sec, re.MULTILINE), (
        "full.yml lost its schedule"
    )
    assert re.search(r"^  workflow_dispatch:\n", on_sec, re.MULTILINE)
    # The merge queue already tested the tree that lands on main, so a push to
    # main would test it a second time (MOR-3878): only candidate tags push.
    lines = _non_comment_lines(_push_trigger_body("full.yml"))
    assert lines == ['tags: ["v*rc*"]'], (
        f"full.yml push trigger must be exactly the release-candidate tags; found {lines!r}"
    )


def test_only_the_docs_deploy_and_the_main_version_gate_run_on_a_push_to_main() -> None:
    """Every other workflow gets its main signal from the merge queue, the
    schedule or a tag, never a re-run on the push that follows the queue.

    The main version gate is the one addition: its push-to-main run is not a
    test re-run but the check that main's version is past the latest release
    (MOR-5813).
    """
    pushing_main = []
    for path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        on_match = _ON_SECTION_RE.search(path.read_text())
        push = _PUSH_TRIGGER_RE.search(on_match.group(1)) if on_match else None
        if push and re.search(r"^    branches:", push.group(1), re.MULTILINE):
            pushing_main.append(path.name)
    assert pushing_main == ["docs.yml", "main-version-gate.yml"], pushing_main


def test_main_version_gate_checks_main_on_every_push_and_daily() -> None:
    """MOR-5813 / MOR-4714: main's version must be newer than the latest
    release tag (``X.Y.(Z+1).dev0`` after ``vX.Y.Z``).

    A push to main sees the version at every merge into main; the daily
    schedule sees the other side, a release tag pushed while main stayed
    behind, which moves no branch. The check itself is never skipped: it has
    no ``if:``, so neither trigger can drop it.
    """
    gate = "main-version-gate.yml"
    push = _non_comment_lines(_push_trigger_body(gate))
    assert push == ["branches: [main]"], (
        f"main-version-gate.yml push trigger must be main only; found {push!r}"
    )
    crons = re.findall(r'^\s*-\s*cron:\s*"([^"]+)"', _on_section(gate), re.M)
    assert len(crons) == 1, crons
    assert crons[0].split()[2:] == ["*", "*", "*"], crons
    body = _job_body(gate, "check")
    assert "fetch-depth: 0\n" in body, "the check needs the release tags"
    step = re.search(
        r"^      - name: Main version is newer than the latest release\n(.*?)(?=^      - |\Z)",
        body,
        re.M | re.S,
    )
    assert step, "main-version-gate.yml `check` job lost the main-version step"
    assert (
        'python3 scripts/release/check_main_version.py --repo "$GITHUB_WORKSPACE"'
        in step.group(1)
    )
    assert not re.search(r"^\s+if:", step.group(1), re.M), step.group(1)


def test_main_version_check_stays_out_of_the_full_matrix() -> None:
    """The check lived in ``full.yml``'s ``fresh`` job first, and the push to
    main broke two rules of that workflow: it shared the matrix's concurrency
    group (it could replace a pending matrix run), and its success passed for
    a green matrix (the next scheduled tick then skipped the matrix, and
    main-red-policy could close a matrix incident on it). The matrix keeps
    its own triggers and group; the check runs in ``main-version-gate.yml``.
    """
    full = (WORKFLOWS_DIR / "full.yml").read_text()
    assert "check_main_version.py" not in full, (
        "the main-version check belongs to main-version-gate.yml, not the matrix"
    )
    assert (
        "concurrency:\n"
        "  group: tests-full-${{ github.workflow }}-${{ github.ref }}\n"
        "  cancel-in-progress: ${{ github.ref != 'refs/heads/main' }}\n" in full
    ), "full.yml concurrency group changed"


def test_full_has_required_jobs_in_jobs_section() -> None:
    jobs_text = _jobs_text("full.yml")
    job_names = {name for name, _ in _JOB_RE.findall(jobs_text)}
    assert "test" in job_names, "full.yml must have a `test` job"
    assert "capture-harness" in job_names, "full.yml must have a `capture-harness` job"
    assert "panorama-performance" in job_names, (
        "full.yml must have a `panorama-performance` job"
    )


def test_full_required_jobs_are_gated_only_by_the_freshness_job() -> None:
    jobs_text = _jobs_text("full.yml")
    for name, body in _JOB_RE.findall(jobs_text):
        if name not in ("test", "capture-harness", "panorama-performance"):
            continue
        job_ifs = re.findall(r"^    if: (.*)$", body, re.MULTILINE)
        assert job_ifs == ["needs.fresh.outputs.run == 'true'"], (
            f"full.yml `{name}` job has a job-level `if:` other than the "
            f"freshness guard, which could silently disable the matrix: {job_ifs!r}"
        )
        assert re.search(r"^    needs: fresh$", body, re.MULTILINE), name


def test_full_freshness_job_skips_only_a_scheduled_tick_that_already_passed() -> None:
    body = _job_body("full.yml", "fresh")
    assert 'if [ "$EVENT_NAME" = "schedule" ]; then' in body
    assert "workflows/full.yml/runs?head_sha=${{ github.sha }}&status=success" in body
    assert "run=true\n" in body, "the default answer must be to run the matrix"


def _job_body(workflow_name: str, job_name: str) -> str:
    jobs_text = _jobs_text(workflow_name)
    for name, body in _JOB_RE.findall(jobs_text):
        if name == job_name:
            return body
    raise AssertionError(f"job `{job_name}` not found in {workflow_name}")


def test_full_event_matrix_and_main_badges() -> None:
    fresh = _job_body("full.yml", "fresh")
    body = _job_body("full.yml", "test")
    match = re.search(
        r"^      python-versions: \$\{\{ github\.event_name == 'schedule' && '([^']+)' \|\| '([^']+)' \}\}$",
        fresh,
        re.MULTILINE,
    )
    assert match, "fresh must select the matrix by event name"
    scheduled, other = (json.loads(value) for value in match.groups())
    for event, expected in (
        ("schedule", ["3.12", "3.13"]),
        ("push", ["3.11", "3.12", "3.13"]),
        ("workflow_dispatch", ["3.11", "3.12", "3.13"]),
    ):
        assert (scheduled if event == "schedule" else other) == expected
    assert (
        "python-version: ${{ fromJSON(needs.fresh.outputs.python-versions) }}" in body
    )
    for name in (
        "Extract version",
        "Update tests badge",
        "Update version badge",
        "Update mypy badge",
    ):
        step = re.search(
            rf"^      - name: {re.escape(name)}\n(.*?)(?=^      - |\Z)",
            body,
            re.M | re.S,
        )
        assert step, name
        condition = "matrix.python-version == '3.12' && github.ref == 'refs/heads/main'"
        assert f"        if: {condition}" in step.group(1), name
    assert (
        "matrix.python-version == '3.11' && github.ref == 'refs/heads/main'" not in body
    )


def test_full_test_job_has_run_tests_step_with_pytest() -> None:
    body = _job_body("full.yml", "test")
    match = _RUN_TESTS_STEP_RE.search(body)
    assert match, "full.yml `test` job must have a `Run tests` step"
    folded = match.group(1).replace("\\\n", " ")
    assert "uv run pytest tests/" in folded, (
        "full.yml `test` job `Run tests` step must invoke `uv run pytest tests/`"
    )


def test_full_capture_harness_invokes_capture_script() -> None:
    body = _job_body("full.yml", "capture-harness")
    assert "node frontend/fixtures/capture.mjs" in body, (
        "full.yml `capture-harness` job must invoke `frontend/fixtures/capture.mjs`"
    )


def test_full_schedule_and_workflow_dispatch_preserved() -> None:
    full_text = (WORKFLOWS_DIR / "full.yml").read_text()
    assert "schedule:" in full_text, "full.yml must keep its `schedule:` trigger"
    assert "workflow_dispatch:" in full_text, (
        "full.yml must keep its `workflow_dispatch:` trigger"
    )


def test_full_matrix_runs_once_a_day_every_day() -> None:
    """MOR-5301: run the scheduled matrix daily at 06:00 UTC."""
    crons = re.findall(r'^\s*-\s*cron:\s*"([^"]+)"', _on_section("full.yml"), re.M)
    assert crons == ["0 6 * * *"]
