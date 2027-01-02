# Base-controlled gate observation and authority migration

Issue [#3136](https://github.com/rigplane/rigplane-core/issues/3136) records a circular trust boundary: a pull request can
modify the same `pull_request` workflow or helper that publishes its required `quick` or `Agent Review Gate` success.
## Stage 1 is observation-only

Stage 1 leaves branch protection and the legacy publishers unchanged. The two
new commit-status contexts are telemetry and **must never be configured as
required checks**:

**Promotion prohibition: `*-observe` must never be configured as required checks.**

| Context | Producer | Candidate execution | Required |
| --- | --- | --- | --- |
| `quick` | legacy workflow or docs-only publisher | legacy PR workflow | yes, app 15368 |
| `Agent Review Gate` | legacy PR/comment workflow | API-only, with candidate-controlled PR source | yes, app 15368 |
| `quick-v2-observe` | base-owned API metadata observer | none | no |
| `Agent Review Gate v2 observe` | base-owned API-only observation workflow | none | no |

GitHub branch protection can bind a status/check to a context and app ID, but every repository workflow publishes as
GitHub Actions app ID `15368`. A candidate-controlled workflow can publish either observation context with the same
identity. Context plus app ID does not prove which workflow made the decision. The `*-observe` names make their
non-authoritative role explicit; no protection-switch command targets them.

The quick v2 workflow is metadata-only and runs its two jobs on the self-hosted light pool. It never checks out or executes pull-request
or fork code and never reads a candidate artifact, log, or cache. Since 2026-12-07 its only trigger is the
`workflow_run` completion of the canonical legacy `Tests (quick)` workflow: the `pull_request_target` path was removed
after GitHub started blocking the event by default in public repositories without an applicable Actions event policy
on 2026-12-02 (every such run ended in `startup_failure` before any job started). Its
`workflow_run` path consumes completed runs from the canonical legacy `Tests (quick)` workflow and ignores main pushes. A completed release-target run (base `release/**`, MOR-4647) is out of domain: the leg skips green and publishes nothing, before the main-only binding assessment.

The read-only producer and status publisher independently run `.github/scripts/quick-v2-metadata-policy-v1.js: assess`.
For a completed legacy run, `.github/scripts/quick-v2-metadata-policy-v1.js: bindRunPullRequest` requires exactly one
recorded `run.pull_requests` entry and binds its PR number, head, base, and repository identity. The current open PR
association must be unique and match that tuple; a shared head cannot remap an old run to another PR, and the recorded
base must equal live `main`. GitHub reports the PR's current head in that entry, so a run superseded by a newer
push (usually cancelled by quick's concurrency) is `stale_head`: the workflow-run leg publishes nothing and stays green.

After the assessments match, `.github/scripts/quick-v2-metadata-policy-v1.js: rebindForPublication` rereads the run
attempt and job topology, verifies the recorded PR association again, and makes the PR plus live `main` its final API
reads immediately before the status POST. A changed attempt, topology, or head becomes unknown/failure,
or an incompletely bound result is withheld. A moved base republishes the bound head as pending
(non-success) while the workflow job stays green, replacing any earlier success for that head. The final API reads and the status POST are not atomic because GitHub has
no transaction spanning them; keeping those reads last reduces the remaining observation-only race but cannot make
this context safe for promotion.

`quick-v2-metadata-policy-v1.js: getTreeEntry` walks trusted base controls: parents must be `040000` trees and files
must be `100644` blobs. Missing, duplicate, truncated, executable, symlink, and gitlink entries fail closed. Candidate
trees are metadata-only and these entries must match the base blobs:

- `.github/workflows/quick.yml`
- `.github/scripts/classify-quick-paths.py`
- `.github/scripts/base-gate-policy-v1.js`
- `.github/workflows/quick-v2.yml`
- `.github/scripts/quick-v2-metadata-policy-v1.js`

`classify-quick-paths.py` also selects `frontend` for changes under `src/rigplane/runtime/`, `contracts/`, `rigs/`, and
`src/rigplane/core/` files whose name contains `state`, because the frontend consumes the payloads they produce, and
emits a `web` output for non-documentation changes under `frontend/`, which `quick.yml` consumes to run
`tests/web`, `tests/test_web_*.py` and every `test_*.py` under `tests/` that names `frontend`, when `core` is not
selected. `base-gate-policy-v1.js: classifyPullFiles` mirrors the earlier rules only; it does not implement these two
additions.

The trusted base classifier predicts whether substantive `quick` must run. Workflow-level success with that job skipped
is unknown/failure. The legacy run has six job groups: `classify`, the build-tier halves `quick-frontend` and `quick-python`,
each half's sharded matrix tier (`quick-frontend-e2e (visual|ui-i18n|ui-guards|journey-1..7)` and `quick-python-tests`, MOR-4373),
and the `quick` aggregator on the light pool. Each tier appears either as its full leg set (each leg once, on its assigned
pool) or as the single skipped entry a job-level-skipped matrix collapses to. The journey legs use the MOR-4685
`--shard=i/n` split, sharded 7 ways with a port stride of 400 and duration-balancing test-count weights (`QUICK_JOURNEY_SHARD_WEIGHTS`). The Python tier runs six duration-balanced shards as `quick-python-tests (1)`–`(6)` on Python 3.11
(MOR-5314) and runs shard 1 of the same partition on the release validate interpreters as
`quick-python-tests (1-py3.12)` and `(1-py3.13)` (MOR-5174).
A base `frontend` route requires
`quick-frontend` and its e2e legs to have run, and a base `ci` route requires `quick-python`; a base `core` route pins
neither, because it also covers unknown roots that select no half and no tier (the suite tier runs only on the classifier's
core route, which the aggregator's own check enforces). Stale head/base, fork, cancellation, changed control, incomplete pagination, ambiguous association,
non-current attempt, or route/job disagreement cannot publish success.

The observation logs these metrics from the independently bound assessment:

- `route_job_concordance`: trusted route versus the complete observed job topology;
- `terminal_binding_coverage`: terminal run ID and attempt bound to exact pull/head/base;
- zero false-success and stale-head publication (`false_success_publications: 0`, `stale_head_publications: 0`).

Self-hosted minutes are not measured: the observer reports no usage metric.

## Unique authority required before promotion

In-repository GitHub Actions cannot provide a unique required-status authority.
Promotion requires a separate `RigPlane Gatekeeper` GitHub App and controller
with all of these properties:

1. Its installation app ID is distinct from GitHub Actions app ID `15368`.
2. Its private key and state live outside this repository and Actions secrets; repository workflows cannot request it.
3. It alone publishes final `quick-v3` and `Agent Review Gate v3` statuses.
4. Before dispatch it records PR, head, live `main`, run ID, workflow path/SHA, and an external nonce. It accepts only
   that trusted-default-branch run and rereads head plus `main` before success.
5. Same-repository code may use the read-only worker after merge-parent verification. Fork code uses an isolated
   ephemeral/hosted worker without repository secrets or write token; otherwise Gatekeeper publishes failure.
6. Failure, cancellation, incomplete metadata, stale state, ambiguity, and API errors fail or leave status unsatisfied.

A repository ruleset-required workflow controlled from a separate locked
repository is an acceptable alternative only if GitHub enforces that exact
workflow identity and candidate repository workflows cannot satisfy or replace
it. Ordinary context/app-ID branch protection is not that mechanism.

## Observation and promotion checklist

1. Merge stage 1 through existing required contexts without changing protection.
2. Observe `*-observe` on docs-only and same-repository code/CI, checking routing, binding, mutations, and result count.
3. Exercise failure, cancellation, base advance, incomplete/capped metadata, and a fork; require no fork worker or stale success.
4. Audit Gatekeeper or the enforced external workflow; record its distinct app ID and prove Actions cannot mint status.
5. Observe `quick-v3` and `Agent Review Gate v3` on docs, code, failure, cancellation, stale-base, and isolated-fork cases.
6. Read protection and substitute the observed app ID below; refuse the switch if it is missing or equals `15368`:

   ```bash
   gatekeeper_app_id='<DEDICATED_GATEKEEPER_APP_ID>'
   test -n "$gatekeeper_app_id"
   test "$gatekeeper_app_id" != 15368
   jq -n --argjson app_id "$gatekeeper_app_id" '{
     strict: true,
     checks: [
       {context: "Agent Review Gate v3", app_id: $app_id},
       {context: "quick-v3", app_id: $app_id}
     ]
   }' | gh api --method PATCH \
     repos/rigplane/rigplane-core/branches/main/protection/required_status_checks \
     --input -
   ```

7. Read protection back, confirm `strict: true`, exact contexts, and the
   dedicated app ID, then validate a harmless PR. The `*-observe` contexts
   remain non-required.

## Rollback and retirement ordering

Legacy producers must remain enabled while the first Gatekeeper generation is
promoted. If Gatekeeper fails, switch protection back to the still-running
legacy contexts **before** disabling or editing any v3 publisher:

Rollback invariant: switch protection back to the still-running legacy contexts **before** disabling a v3 publisher.

```bash
gh api --method PATCH \
  repos/rigplane/rigplane-core/branches/main/protection/required_status_checks \
  --input - <<'JSON'
{
  "strict": true,
  "checks": [
    {"context": "Agent Review Gate", "app_id": 15368},
    {"context": "quick", "app_id": 15368}
  ]
}
JSON
```

Read protection back and prove both legacy contexts resolve on a current-base
PR. Only then repair or disable v3. This restores availability with the known
legacy trust limitation; it is an emergency rollback, not completion of
#3136.

Stage 2 may mark legacy contexts non-required but must keep their producers
running for rollback. Deletion is a later stage and is prohibited until a
previous, independently operated Gatekeeper generation is still running and
observed as a non-required rollback target. The required-check switch always
precedes removal of the generation being retired, so protection can never
require a context whose producer has disappeared.
