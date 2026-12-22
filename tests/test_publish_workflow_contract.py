"""Pins properties of `publish.yml` that a release depends on.

The first tests are text-level checks, like `test_ci_pytest_invocation.py`:
this repo declares no YAML parser as a direct test dependency. The
MOR-4375 rehearsal pins below parse the workflow instead: reachability
(no step of the file may reach `uv publish` from a non-release event) and
trigger shape are structural facts that substring pins cannot express.
PyYAML is present in every environment that runs these tests (the dev
group pulls it in via the docs tooling; quick-python and validate both
`uv sync --all-extras`), so if it ever disappears these tests fail at
import — visibly, not silently.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

import yaml

PUBLISH = (
    Path(__file__).resolve().parent.parent / ".github" / "workflows" / "publish.yml"
)
QUICK = PUBLISH.with_name("quick.yml")


def _job(name: str) -> str:
    text = PUBLISH.read_text()
    match = re.search(rf"^  {name}:\n(.*?)(?=^  \w[\w-]*:\n|\Z)", text, re.S | re.M)
    assert match, f"publish.yml has no `{name}` job"
    return match.group(1)


def _parsed() -> dict[str, Any]:
    workflow: dict[str, Any] = yaml.safe_load(PUBLISH.read_text())
    assert isinstance(workflow, dict), "publish.yml did not parse to a mapping"
    return workflow


def _triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    # YAML 1.1 parses the bare key `on:` as boolean True; accept the quoted
    # string form too so the pin survives a future `on:` quoting change.
    triggers = workflow.get(True, workflow.get("on"))
    assert isinstance(triggers, dict), "publish.yml has no `on:` trigger map"
    return triggers


def _cron_entries(
    node: Any, path: tuple[str, ...] = ()
) -> list[tuple[tuple[str, ...], Any]]:
    """Every `cron:` key in the parsed workflow, with its key path."""
    entries: list[tuple[tuple[str, ...], Any]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            key_path = (*path, str(key))
            if key == "cron":
                entries.append((key_path, value))
            else:
                entries.extend(_cron_entries(value, key_path))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            entries.extend(_cron_entries(value, (*path, str(index))))
    return entries


def test_validate_pins_uv_to_the_matrix_interpreter() -> None:
    validate = _job("validate")
    assert re.search(
        r"^      UV_PYTHON: \$\{\{ matrix\.python-version \}\}$", validate, re.M
    ), (
        "validate must set UV_PYTHON to the matrix interpreter; unpinned, every leg tests the newest one"
    )


def test_publish_uploads_only_from_a_directory_unique_to_the_run_attempt() -> None:
    publish = _job("publish")
    unique = "${{ runner.temp }}/dist-${{ github.run_id }}-${{ github.run_attempt }}"
    assert publish.count(unique) == 2, (
        "download path and DIST_DIR must both use the per-attempt directory"
    )
    assert re.search(r'run: uv publish .* "\$DIST_DIR"/\*$', publish, re.M)
    assert "dist/*" not in publish.replace('"$DIST_DIR"/*', "")


def test_validate_frontend_step_sets_the_node_heap_svelte_check_needs() -> None:
    # Core 3.2.0rc2 failed to publish: `npm run check` (svelte-check) died with
    # "JavaScript heap out of memory" at ~1 GB in this step (run 42565818574).
    # quick.yml already gives its frontend step this value; publish must match.
    validate = _job("validate")
    step = validate.split(
        "      - name: Frontend install + check + tests + build\n", 1
    )[1]
    step = step.split("\n      - name:", 1)[0]
    assert "npm run check" in step
    assert re.search(
        r"^        env:\n(?:          #.*\n)*          NODE_OPTIONS: --max-old-space-size=3072$",
        step,
        re.M,
    ), "the publish frontend step must set NODE_OPTIONS=--max-old-space-size=3072"


def test_validate_runs_on_the_pool_quick_runs_its_frontend_on() -> None:
    # The 2 GiB gate pool cannot hold svelte-check (~2 GiB of heap plus Node
    # overhead), whatever NODE_OPTIONS says. quick.yml moved its frontend job to
    # the 8 GiB build pool (MOR-4214); validate runs the same `npm run check`.
    quick = QUICK.read_text()
    frontend = re.search(
        r"^  quick-frontend:\n(.*?)(?=^  \w[\w-]*:\n|\Z)", quick, re.S | re.M
    )
    assert frontend, "quick.yml has no `quick-frontend` job"
    # quick-frontend picks the reserved merge-queue lane only for merge groups
    # (MOR-4097); validate matches the pool it uses on every other event, i.e.
    # the fallback list of its runs-on expression.
    runs_on = re.search(r"^    runs-on: (.*)$", frontend.group(1), re.M)
    assert runs_on, "quick-frontend declares no `runs-on`"
    fallback = re.search(r"\|\| fromJSON\('(\[[^']*\])'\)", runs_on.group(1))
    quick_list = json.loads(fallback.group(1)) if fallback else None
    if quick_list is None:
        plain = re.fullmatch(r"\[(.*)\]", runs_on.group(1).strip())
        assert plain, "quick-frontend runs-on is neither a list nor a lane expression"
        quick_list = [x.strip() for x in plain.group(1).split(",")]
    validate_pool = re.search(r"^    runs-on: \[(.*)\]$", _job("validate"), re.M)
    assert validate_pool, "validate declares no list-form `runs-on`"
    assert [x.strip() for x in validate_pool.group(1).split(",")] == quick_list


# --- Nightly untagged rehearsal (MOR-4375): structural pins on the parsed
# workflow. schedule/workflow_dispatch runs exercise the release pipeline
# with no release; the assertions below are what keeps that a rehearsal
# rather than an accidental publish path.


def test_rehearsal_triggers_exist_and_schedule_is_the_only_cron() -> None:
    workflow = _parsed()
    triggers = _triggers(workflow)
    assert triggers.get("release") == {"types": ["published"]}, (
        "the release trigger itself must stay exactly `published`"
    )
    assert "workflow_dispatch" in triggers, (
        "publish.yml needs a `workflow_dispatch` trigger so the active "
        "release branch can be rehearsed on demand (MOR-4375)"
    )
    assert triggers.get("schedule") == [{"cron": "0 6 * * *"}], (
        "the nightly rehearsal must be exactly one schedule entry, daily 06:00 UTC"
    )
    crons = _cron_entries(workflow)
    assert len(crons) == 1, (
        f"the schedule entry must be the only cron in the file; found {crons!r}"
    )
    [(path, value)] = crons
    assert value == "0 6 * * *"
    assert path[-3:] == ("schedule", "0", "cron"), (
        f"the only cron must live under the schedule trigger; path {path!r}"
    )


def test_publish_job_is_release_only_and_keeps_needing_build() -> None:
    publish = _parsed()["jobs"]["publish"]
    assert publish.get("needs") == "build", (
        "the publish job must need build; the textual `needs: build` first "
        "line is pinned by test_publish_radio_smoke_gate"
        ".test_needs_chain_unchanged"
    )
    assert publish.get("if") == "github.event_name == 'release'", (
        "the nightly rehearsal (schedule/workflow_dispatch) must never "
        "reach the PyPI upload: only a published release may. The exact "
        "string also rules out an always()/failure() escape hatch."
    )


def test_the_pypi_upload_step_cannot_be_reached_from_a_non_release_event() -> None:
    workflow = _parsed()
    uploading = {
        name
        for name, job in workflow["jobs"].items()
        for step in job.get("steps") or []
        if "uv publish" in str(step.get("run") or "")
    }
    assert uploading == {"publish"}, (
        f"only the publish job may run `uv publish`; found it in {sorted(uploading)}"
    )
    publish = workflow["jobs"]["publish"]
    assert publish.get("if") == "github.event_name == 'release'", (
        "the job holding the only `uv publish` step must itself be "
        "release-only: a skipped job also skips everything that needs it, "
        "so the `if` is the barrier that keeps schedule/dispatch runs away "
        "from PyPI"
    )
    assert publish.get("needs") == "build", (
        "the upload job must sit behind build, never beside it"
    )


def test_build_job_has_a_timeout() -> None:
    build = _parsed()["jobs"]["build"]
    assert build.get("timeout-minutes") == 15, (
        "the build job needs its own timeout: it measures about a minute, "
        "so 15 minutes covers a cold npm ci + uv build while a hung build "
        "still releases the self-hosted runner (validate has its own, longer budget)"
    )


def test_validate_job_timeout_covers_the_full_suite() -> None:
    validate = _parsed()["jobs"]["validate"]
    timeout = validate.get("timeout-minutes")
    assert isinstance(timeout, int) and timeout >= 60, (
        "validate always runs the full suite (release and rehearsal); on the "
        "ARM64 build runner it outgrew 25 minutes (run 44109071644, v3.2.0rc9), "
        "so it needs the same 60-minute budget full.yml gives tag/rc runs"
    )


def test_validate_reuses_a_passed_full_matrix_only_after_the_receipts_gate() -> None:
    """MOR-4544: the suite is skipped only through the `reuse` step, never the receipts."""
    steps = yaml.safe_load(PUBLISH.read_text())["jobs"]["validate"]["steps"]
    names = [str(step.get("name")) for step in steps]
    receipts = names.index("Verify radio smoke receipts")
    reuse = names.index("Reuse a passed full-matrix run for the tested commit")
    assert receipts < reuse
    # the receipts check itself is never conditional on the reuse decision
    assert "reuse" not in str(steps[receipts].get("if", ""))
    gate = "steps.reuse.outputs.reuse != 'true'"
    gated = {
        str(step["name"]) for step in steps if str(step.get("if", "")).strip() == gate
    }
    assert {
        "Install dependencies",
        "Ruff",
        "Type-check web boundary",
        "Type-check SDR package",
        "Run tests",
    } <= gated
    # A release, and a dispatch on a tag (the same lookup with the tag's own commit), are
    # the only events that may skip the suite; a rehearsal on a branch always runs it.
    # The truth table of the condition is pinned by
    # test_reuse_step_runs_for_a_release_or_a_tag_dispatch_only.
    assert steps[reuse]["if"] == (
        "github.event_name == 'release' || "
        "(github.event_name == 'workflow_dispatch' && github.ref_type == 'tag')"
    )
    build = yaml.safe_load(PUBLISH.read_text())["jobs"]["build"]["steps"]
    assert any(
        step.get("name") == "Wheel version equals the release tag" for step in build
    )


def test_quick_python_tests_matrix_cannot_be_narrowed_or_shadowed() -> None:
    """MOR-5174: the resolver step is the only source of SHARD and UV_PYTHON."""
    workflow = yaml.safe_load(QUICK.read_text())
    job = workflow["jobs"]["quick-python-tests"]
    # `include`/`exclude` would add or drop a leg outside the literal list.
    assert set(job["strategy"]["matrix"]) == {"shard"}
    # A `SHARD` or `UV_PYTHON` declared in a workflow-, job- or step-level
    # `env:` competes with the resolver's GITHUB_ENV write (a step-level
    # `SHARD: "2"` wins over it: every leg would run shard 2).
    envs = [workflow.get("env", {}), job.get("env", {})]
    envs += [step.get("env", {}) for step in job["steps"]]
    assert not [name for env in envs for name in env if name in ("SHARD", "UV_PYTHON")]


def test_quick_python_tests_release_legs_exist_and_resolve(tmp_path: Path) -> None:
    """MOR-5174: one `1-py<V>` leg per validate interpreter, decoded by the resolver."""
    workflow = yaml.safe_load(QUICK.read_text())
    job = workflow["jobs"]["quick-python-tests"]
    shards = list(range(1, int(workflow["env"]["QUICK_PYTHON_SHARDS"]) + 1))
    interpreters = _parsed()["jobs"]["validate"]["strategy"]["matrix"]["python-version"]
    legs = [f"1-py{version}" for version in interpreters]
    assert job["strategy"]["matrix"]["shard"] == [*shards, *legs]
    name = "Resolve the shard and the interpreter"
    resolve = next(step for step in job["steps"] if step.get("name") == name)
    env_file = tmp_path / "env"
    cases = [(str(shard), shard, "3.11") for shard in shards]
    cases.extend((f"1-py{version}", 1, version) for version in interpreters)
    for leg, shard, version in cases:
        env_file.write_text("")
        script = resolve["run"].replace("${{ matrix.shard }}", shlex.quote(leg))
        subprocess.run(
            ["bash", "-e", "-c", script],
            env={**os.environ, "GITHUB_ENV": str(env_file)},
            check=True,
        )
        assert env_file.read_text().splitlines() == [
            f"SHARD={shard}",
            f"UV_PYTHON={version}",
        ]


def _reuse_step() -> dict[str, Any]:
    steps = yaml.safe_load(PUBLISH.read_text())["jobs"]["validate"]["steps"]
    return next(s for s in steps if s.get("id") == "reuse")


def _reuse_script() -> str:
    return str(_reuse_step()["run"])


def _run_reuse(tmp_path: Path, gh_body: str) -> str:
    import os
    import subprocess

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    gh = bin_dir / "gh"
    gh.write_text("#!/bin/sh\n" + gh_body + "\n", encoding="utf-8")
    gh.chmod(0o755)
    out = tmp_path / "out"
    env = dict(os.environ)
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        GITHUB_OUTPUT=str(out),
        GITHUB_REPOSITORY="o/r",
        TESTED_SHA="a" * 40,
        GH_TOKEN="t",
    )
    done = subprocess.run(
        ["bash", "-c", _reuse_script()], env=env, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    return out.read_text().strip()


def test_reuse_decision_follows_the_lookup_and_never_blocks_a_release(
    tmp_path: Path,
) -> None:
    assert _run_reuse(tmp_path / "a", "echo 1") == "reuse=true"
    assert _run_reuse(tmp_path / "b", "echo 0") == "reuse=false"
    # an unavailable Actions API is "no evidence", not a failed release
    assert _run_reuse(tmp_path / "c", "exit 1") == "reuse=false"


def test_reuse_reads_the_commit_the_receipts_checker_validated() -> None:
    steps = yaml.safe_load(PUBLISH.read_text())["jobs"]["validate"]["steps"]
    receipts = next(s for s in steps if s.get("id") == "receipts")
    assert '--tested-sha-output "$GITHUB_OUTPUT"' in receipts["run"]
    reuse = next(s for s in steps if s.get("id") == "reuse")
    # The receipts' output stays the release's commit exactly as before (MOR-4544); the
    # leading `!=` sends every other event to its own commit. Evaluated for each event by
    # test_reuse_step_runs_for_a_release_or_a_tag_dispatch_only.
    assert reuse["env"]["TESTED_SHA"] == (
        "${{ github.event_name != 'release' && github.sha "
        "|| steps.receipts.outputs.tested_sha }}"
    )
    assert "release download" not in reuse["run"]


_EXPRESSION_TOKEN = re.compile(
    r"\s*(?:(?P<name>(?:github|steps)(?:\.\w+)+)|(?P<string>'[^']*')"
    r"|(?P<call>startsWith)|(?P<op>&&|\|\||==|!=)|(?P<paren>[()]))"
)


def _evaluate(expression: str, values: dict[str, str]) -> object:
    """Evaluate a GitHub Actions expression whose dotted names take ``values``.

    Only the forms the reuse step uses, so a new operator fails here instead of
    evaluating to something GitHub would not: string literals, ``==``, ``!=``,
    ``&&``, ``||``, parentheses, ``startsWith(text, prefix)`` and ``github.*`` /
    ``steps.*`` names. ``&&`` and ``||`` return an operand and an empty string is
    falsy, in GitHub as in Python; a name that was never set is ``''``.
    """
    expression = expression.strip()
    parts: list[str] = []
    pos = 0
    while pos < len(expression):
        token = _EXPRESSION_TOKEN.match(expression, pos)
        assert token, (
            f"{expression[pos:]!r} is no GitHub expression form this test reads"
        )
        pos = token.end()
        kind = token.lastgroup
        text = token[kind]
        if kind == "name":
            parts.append(f"values.get({text!r}, '')")
        elif kind == "call":
            parts.append("str.startswith")
        elif kind == "op":
            parts.append({"&&": " and ", "||": " or "}.get(text, text))
        else:
            parts.append(text)
    return eval("".join(parts), {"__builtins__": {}}, {"values": values, "str": str})


def test_reuse_step_runs_for_a_release_or_a_tag_dispatch_only() -> None:
    """The events that may skip the suite, and the commit each one looks up.

    A release keeps the receipts checker's commit exactly as before (MOR-4544).
    A dispatch on a tag is the tag's own commit (GITHUB_SHA of the dispatch), so
    the same lookup finds the full-matrix run of the rc tag push and validate
    does not repeat it. The nightly schedule and a dispatch on a branch have no
    tag evidence and run the suite as before (MOR-4375).
    """
    reuse = _reuse_step()
    tested_sha = re.fullmatch(r"\$\{\{ (.*) \}\}", str(reuse["env"]["TESTED_SHA"]))
    assert tested_sha, reuse["env"]["TESTED_SHA"]
    rc, final, head = "1" * 40, "2" * 40, "3" * 40
    tag, branch = "tag", "branch"
    cases = [
        # event_name, ref, ref_type, GITHUB_SHA, receipts tested_sha -> step runs, TESTED_SHA
        ("release", "refs/tags/v3.6.8", tag, final, rc, True, rc),
        # A release whose receipts step wrote nothing keeps today's behaviour: the
        # empty output, never GITHUB_SHA (the final commit was never the tested one).
        ("release", "refs/tags/v3.6.8", tag, final, "", True, ""),
        ("schedule", "refs/heads/main", branch, head, "", False, None),
        ("workflow_dispatch", "refs/heads/main", branch, head, "", False, None),
        (
            "workflow_dispatch",
            "refs/heads/release/3.6.x",
            branch,
            head,
            "",
            False,
            None,
        ),
        ("workflow_dispatch", "refs/tags/v3.6.8rc1", tag, rc, "", True, rc),
    ]
    for event, ref, ref_type, sha, receipts_sha, runs, expected_sha in cases:
        values = {
            "github.event_name": event,
            "github.ref": ref,
            "github.ref_type": ref_type,
            "github.sha": sha,
            "steps.receipts.outputs.tested_sha": receipts_sha,
        }
        assert bool(_evaluate(str(reuse["if"]), values)) is runs, (event, ref)
        if runs:
            assert _evaluate(tested_sha.group(1), values) == expected_sha, (event, ref)
    # The same lookup for both events: the script has no event branch of its own.
    assert "GITHUB_EVENT_NAME" not in reuse["run"]
    assert "event_name" not in reuse["run"]
