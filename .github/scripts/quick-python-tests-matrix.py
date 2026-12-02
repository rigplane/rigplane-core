#!/usr/bin/env python3
"""The effective matrix and resolver values of quick.yml's ``quick-python-tests`` job.

MOR-5174. One step, ``Resolve the shard and the interpreter``, decodes the matrix
label into ``SHARD`` and ``UV_PYTHON`` and writes both to ``GITHUB_ENV``;
``Run tests`` then runs ``--shard "$SHARD/$QUICK_PYTHON_SHARDS"``. Two edits
elsewhere in the job change what a leg runs without touching that step, and
neither shows in a source snippet:

- the runner applies a workflow-, job- or step-level ``env:`` entry after the
  ``GITHUB_ENV`` file, so a step-level ``SHARD: "2"`` makes every leg run shard
  2 and ``quick`` can pass without shards 1, 3 and 4 ever running;
- ``strategy.matrix.exclude`` and ``include`` decide which legs exist at all,
  so an excluded ``1-py3.13`` silently drops the 3.13 leg.

``violations()`` reads the parsed workflow and names every such difference. It
is one check for both routes. The core route
(``tests/test_publish_workflow_contract.py``) calls it in process on the
documents PyYAML gives it. The ci route runs
``.github/scripts/quick-path-filters.test.py`` under a bare ``python3`` that has
no PyYAML, so that test takes the parsed documents from ``main()``:
``uv run --no-project --with 'pyyaml>=6' python3 <this file>``, the ephemeral
environment quick.yml gives its other PyYAML steps. That exchange is
``ParsedWorkflows`` with ``encode`` and ``decode``, its only writer and reader.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, NamedTuple

ROOT = Path(__file__).resolve().parents[2]
QUICK = ROOT / ".github" / "workflows" / "quick.yml"
PUBLISH = QUICK.with_name("publish.yml")
JOB = "quick-python-tests"
RESOLVER = "Resolve the shard and the interpreter"
# The one matrix key. The interpreter axis rides inside it as ``1-py<V>``
# labels: GitHub names a leg from every matrix key, so a second key would
# rename the four plain legs the quick-v2 observer pins.
AXIS = "shard"
# What an ``env:`` entry must not redeclare, and what the redeclaration does.
DECLARED = {
    "SHARD": "every leg then runs that shard",
    "UV_PYTHON": "every leg then tests that interpreter",
    "QUICK_PYTHON_SHARDS": (
        'that is the denominator of --shard "$SHARD/$QUICK_PYTHON_SHARDS"'
    ),
}
# The workflow level declares QUICK_PYTHON_SHARDS itself; nothing below it may.
WORKFLOW_LEVEL = ("SHARD", "UV_PYTHON")
BELOW_WORKFLOW = ("SHARD", "UV_PYTHON", "QUICK_PYTHON_SHARDS")
# ``SHARD=`` or ``UV_PYTHON=`` in a step's run: an export, or a second writer
# to GITHUB_ENV.
ASSIGNMENT = re.compile(r"\b(?:SHARD|UV_PYTHON)=")
# ``$SHARD``, ``${SHARD}`` or ``$UV_PYTHON`` read by a step.
READ = re.compile(r"\$\{?(?:SHARD|UV_PYTHON)\b")


def parse_workflow(path: Path) -> dict[str, Any]:
    """``path`` parsed with PyYAML.

    The import is deferred: the ci route loads this module under a ``python3``
    that has no PyYAML and never calls this function.
    """
    import yaml

    workflow: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(workflow, dict):
        raise SystemExit(f"{path} did not parse to a mapping")
    return workflow


class ParsedWorkflows(NamedTuple):
    """Both workflows, parsed: what ``main()`` prints and the ci route reads back."""

    quick: dict[str, Any]
    publish: dict[str, Any]


def encode(documents: ParsedWorkflows) -> str:
    """The envelope as ``main()`` prints it."""
    return json.dumps(documents._asdict())


def decode(text: str) -> ParsedWorkflows:
    """The envelope ``encode`` wrote; ``ValueError`` for anything else."""
    fields = sorted(ParsedWorkflows._fields)

    def refuse(problem: str) -> ValueError:
        return ValueError(f"not the envelope {Path(__file__).name} prints: {problem}")

    try:
        envelope = json.loads(text)
    except ValueError as exc:
        raise refuse(f"not JSON ({exc})") from exc
    if not isinstance(envelope, dict):
        raise refuse(f"it is a {type(envelope).__name__}, not an object")
    if sorted(envelope) != fields:
        raise refuse(f"its keys are {sorted(envelope)}, expected {fields}")
    for field in fields:
        if not isinstance(envelope[field], dict):
            raise refuse(
                f"{field} is a {type(envelope[field]).__name__}, not an object"
            )
    return ParsedWorkflows(envelope["quick"], envelope["publish"])


def main(argv: list[str] | None = None) -> int:
    """Print quick.yml and publish.yml parsed, in the envelope the ci route reads."""
    parser = argparse.ArgumentParser(
        description="Print quick.yml and publish.yml parsed with PyYAML, as JSON."
    )
    parser.add_argument("--quick", type=Path, default=QUICK)
    parser.add_argument("--publish", type=Path, default=PUBLISH)
    args = parser.parse_args(argv)
    documents = ParsedWorkflows(
        parse_workflow(args.quick), parse_workflow(args.publish)
    )
    sys.stdout.write(encode(documents) + "\n")
    return 0


def _mapping(node: Any, *keys: str) -> dict[str, Any]:
    """The mapping at ``keys`` under ``node``, or ``{}`` where the path leaves the mappings."""
    for key in keys:
        if not isinstance(node, dict):
            return {}
        node = node.get(key)
    return node if isinstance(node, dict) else {}


def _plain_shard(entry: Any) -> bool:
    return isinstance(entry, int) and not isinstance(entry, bool)


def _overrides(where: str, scope: str, env: Any, names: tuple[str, ...]) -> list[str]:
    if not isinstance(env, dict):
        return []
    return [
        f"{where}: {scope}-level env sets {name}={env[name]!r}; it wins over "
        f"the GITHUB_ENV entry and {DECLARED[name]}"
        for name in names
        if name in env
    ]


def violations(quick: dict[str, Any], publish: dict[str, Any]) -> list[str]:
    """Every way the effective legs or the resolver's two values can differ from the design.

    Empty is a pass. ``quick`` and ``publish`` are the parsed workflows.
    """
    job = _mapping(quick, "jobs", JOB)
    if not job:
        return [f"quick.yml has no `{JOB}` job"]
    found: list[str] = []

    # Which legs exist: the matrix list is the effective matrix only while
    # it is the whole matrix.
    matrix = _mapping(job, "strategy", "matrix")
    keys = list(matrix)
    shard = matrix.get(AXIS)
    if not isinstance(shard, list):
        found.append(
            f"{JOB}: strategy.matrix.{AXIS} is {type(shard).__name__}, not a "
            "literal list; an expression cannot be checked"
        )
        shard = []
    if keys != [AXIS]:
        detail = ""
        excluded = matrix.get("exclude")
        if isinstance(excluded, list):
            dropped = [
                entry.get(AXIS)
                for entry in excluded
                if isinstance(entry, dict) and entry.get(AXIS) in shard
            ]
            if dropped:
                detail = f"; exclude would drop legs {dropped}"
        found.append(
            f"{JOB}: strategy.matrix keys are {keys}, expected exactly "
            f"['{AXIS}']: include, exclude or a second key changes which legs "
            f"exist or renames them{detail}"
        )
    plain = [entry for entry in shard if _plain_shard(entry)]
    labelled = [entry for entry in shard if not _plain_shard(entry)]
    count = _mapping(quick, "env").get("QUICK_PYTHON_SHARDS")
    try:
        expected_plain: list[int] | None = list(range(1, int(count) + 1))
    except (TypeError, ValueError):
        expected_plain = None
    if plain != expected_plain:
        found.append(
            f"{JOB}: the plain shards are {plain}, expected {expected_plain} "
            f"(env.QUICK_PYTHON_SHARDS={count!r})"
        )
    validate = _mapping(publish, "jobs", "validate", "strategy", "matrix").get(
        "python-version"
    )
    expected_labelled = (
        [f"1-py{version}" for version in validate]
        if isinstance(validate, list)
        else None
    )
    if labelled != expected_labelled:
        found.append(
            f"{JOB}: the interpreter labels are {labelled}, expected "
            f"{expected_labelled} (publish.yml validate python-version)"
        )

    # What a leg reads: only the resolver may set SHARD and UV_PYTHON, and
    # nothing may be read before it has.
    found += _overrides(JOB, "workflow", quick.get("env"), WORKFLOW_LEVEL)
    found += _overrides(JOB, "job", job.get("env"), BELOW_WORKFLOW)
    steps = job.get("steps") if isinstance(job.get("steps"), list) else []
    resolvers = [
        index
        for index, step in enumerate(steps)
        if isinstance(step, dict) and step.get("name") == RESOLVER
    ]
    if len(resolvers) != 1:
        found.append(
            f"{JOB}: {len(resolvers)} steps are named `{RESOLVER}`, expected "
            "exactly one"
        )
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        name = f"`{step['name']}`" if step.get("name") else f"#{index + 1}"
        found += _overrides(
            f"{JOB} step {name}", "step", step.get("env"), BELOW_WORKFLOW
        )
        run = str(step.get("run") or "")
        if index in resolvers:
            continue
        if ASSIGNMENT.search(run):
            found.append(
                f"{JOB} step {name}: assigns SHARD or UV_PYTHON itself; only "
                f"`{RESOLVER}` may set either"
            )
        if resolvers and index < resolvers[0] and READ.search(run):
            found.append(
                f"{JOB} step {name}: reads $SHARD or $UV_PYTHON before "
                f"`{RESOLVER}` writes them"
            )
    return found


def _step(doc: dict[str, Any], name: str) -> dict[str, Any]:
    for step in doc["jobs"][JOB]["steps"]:
        if step.get("name") == name:
            return step
    raise LookupError(f"{JOB} has no step named {name!r}")


def _matrix(doc: dict[str, Any]) -> dict[str, Any]:
    return doc["jobs"][JOB]["strategy"]["matrix"]


def _env(node: dict[str, Any], name: str, value: Any) -> None:
    node.setdefault("env", {})[name] = value


# Each mutation is one way to change what a leg runs without touching the
# resolver; the string is what ``violations()`` must then say. Both routes
# apply every one to the real parsed workflow.
MUTATIONS: dict[str, tuple[Callable[[dict[str, Any]], None], str]] = {
    "a step-level SHARD beats GITHUB_ENV": (
        lambda doc: _env(_step(doc, "Run tests"), "SHARD", "2"),
        "step `Run tests`: step-level env sets SHARD='2'",
    ),
    "a job-level UV_PYTHON beats GITHUB_ENV": (
        lambda doc: _env(doc["jobs"][JOB], "UV_PYTHON", "3.11"),
        "job-level env sets UV_PYTHON='3.11'",
    ),
    "a workflow-level SHARD beats GITHUB_ENV": (
        lambda doc: _env(doc, "SHARD", "2"),
        "workflow-level env sets SHARD='2'",
    ),
    "a step-level QUICK_PYTHON_SHARDS moves the --shard denominator": (
        lambda doc: _env(_step(doc, "Run tests"), "QUICK_PYTHON_SHARDS", "1"),
        "step `Run tests`: step-level env sets QUICK_PYTHON_SHARDS='1'",
    ),
    "exclude drops the 3.13 leg": (
        lambda doc: _matrix(doc).update(exclude=[{AXIS: "1-py3.13"}]),
        "exclude would drop legs ['1-py3.13']",
    ),
    "include adds a leg": (
        lambda doc: _matrix(doc).update(include=[{AXIS: 5}]),
        "strategy.matrix keys are ['shard', 'include']",
    ),
    "a second matrix key renames the legs": (
        lambda doc: _matrix(doc).update(python_version=["3.11"]),
        "strategy.matrix keys are ['shard', 'python_version']",
    ),
    "an expression matrix": (
        lambda doc: _matrix(doc).update(
            {AXIS: "${{ fromJSON(needs.classify.outputs.shards) }}"}
        ),
        "is str, not a literal list",
    ),
    "a step exports SHARD itself": (
        lambda doc: _step(doc, "Run tests").update(
            run="export SHARD=2\n" + _step(doc, "Run tests")["run"]
        ),
        "step `Run tests`: assigns SHARD or UV_PYTHON itself",
    ),
    "a second writer to GITHUB_ENV": (
        lambda doc: _step(doc, "Set up Python").update(
            run='echo "SHARD=2" >> "$GITHUB_ENV"'
        ),
        "step `Set up Python`: assigns SHARD or UV_PYTHON itself",
    ),
    "a step reads $SHARD before the resolver": (
        lambda doc: doc["jobs"][JOB]["steps"].insert(
            0, {"name": "Early", "run": "echo $SHARD"}
        ),
        f"step `Early`: reads $SHARD or $UV_PYTHON before `{RESOLVER}` writes them",
    ),
}


if __name__ == "__main__":
    sys.exit(main())
