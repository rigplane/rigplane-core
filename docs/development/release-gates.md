# Release-gate tiers

What the workflows in `.github/workflows/` run at each stage between a branch and a PyPI release, on which runner labels, from which trigger, and whether branch protection requires the result. It covers Core only; Pro documents its own tiers.

Written against `main` at commit `ba2a3a18`. Triggers, jobs and runner labels come from the workflow file named in each row.

## Required and informational

The required status contexts are the ones this command returns:

```bash
gh api repos/rigplane/rigplane-core/branches/main/protection/required_status_checks
```

On 2026-10-12 it returned two contexts, `quick` and `Agent Review Gate`; [base-controlled-required-gates.md](../internals/base-controlled-required-gates.md) describes how each is produced. **Required** below means one of those two, which branch protection requires before a pull request merges; **informational** means it does not. Re-run the command before relying on either word.

## Tiers

| Tier | What runs | Runner labels | Trigger | Status |
|---|---|---|---|---|
| Development | Every pull request to `main`, before merge: the two required contexts and the other per-pull-request checks; `focused.yml` is an optional author tool | `[self-hosted, linux, light]`, `[self-hosted, linux, build]` | `pull_request`, `issue_comment`, `workflow_run`; `workflow_dispatch` for `focused.yml` and `visual.yml` | Required: `quick`, `Agent Review Gate`. All else informational |
| Merge queue | The tree that lands on `main`: `quick.yml` on the batch, with the queue-side counterpart of the pull-request `Agent Review Gate` | `[self-hosted, linux, light]`, `[self-hosted, linux, queue]` (reserved queue lane; `[self-hosted, linux, ARM64, queue-arm64]` for the `visual` e2e leg) | `merge_group` | Required: `quick`, `Agent Review Gate` |
| Integration | On a schedule, on `main`. There is no run on the push that follows the merge queue: the queue already tested that tree (MOR-3878) | `[self-hosted, linux, build]`, `[self-hosted, macOS, ARM64, platform]`, `[self-hosted, macOS, ARM64, bench]` | `schedule` | Informational |
| Release Candidate | `full.yml` on a `v*rc*` tag, or dispatched with `rc=true` | `[self-hosted, linux, build]` | `push` of a tag, `workflow_dispatch` | Informational |
| Rehearsal | `publish.yml` in rehearsal mode (MOR-4375): the release pipeline's `validate` and `build` jobs run untagged — the radio-smoke receipt step and the `publish` job are release-only, so no receipts are downloaded and nothing reaches PyPI | `[self-hosted, linux, build]` | `schedule` (nightly 06:00 UTC, default branch) and `workflow_dispatch` | Informational |
| Release (Stable) | `publish.yml`: `validate` (including the radio-smoke receipt gate), `build`, `publish` | `[self-hosted, linux, build]` | `release` `published`, pre-releases included | Not a status; the `needs` chain gates the PyPI upload |

## Development

Every pull request to `main`, before it merges. `AGENTS.md`, section "Delivery batching and CI cadence", sets which checks a change runs and when: changed-scope tests and lint while developing, then one natural `quick` run on the final candidate.

| Workflow | Trigger | Runner labels | What it runs | Status |
|---|---|---|---|---|
| `quick.yml` (jobs `quick-frontend`, `quick-frontend-e2e`, `quick-python`, `quick-python-tests`, `quick`) | `pull_request` to `main` (opened, reopened, synchronize, ready_for_review) and `merge_group`; documentation paths ignored on `pull_request` | `quick-frontend` and the `quick-frontend-e2e` legs `ui-i18n`, `ui-guards` and `journey-1`–`journey-7`: `[self-hosted, Linux, build]` (arch-neutral: any ARM64 or X64 build runner may serve them, owner direction 2026-11-20); the `visual` leg: `[self-hosted, Linux, ARM64, queue-arm64]` on every event (its pixel baselines are arm64 Linux renders; on the build pool arch-neutral jobs took every ARM64 slot and starved it, 2026-11-25); `quick-python` and the `quick-python-tests` matrix (six plain shards and two release-interpreter legs): `[self-hosted, Linux, build]` (arch-neutral, same direction), all in parallel; on `merge_group` the same workers request the reserved queue lane instead — `[self-hosted, Linux, queue]` (queue runners carry no `build` label, so a merge group does not wait behind pull-request runs, MOR-4097) (not the 2 GiB gate pool: MOR-4214); `quick` (aggregator): `[self-hosted, linux, light]`; `classify`: `[self-hosted, linux, light]` | Path-selected. `quick-python`: Ruff, import-linter, three `validate --dry-run` golden gates and the workflow-control tests. `quick-python-tests` (core route only): `pytest tests/` balanced by recorded duration across six shards by `.github/scripts/pytest_shard.py` on Python 3.11 (MOR-5314), plus shard 1 of the same partition on Python 3.12 and 3.13 (`1-py3.12` and `1-py3.13`, matching `publish.yml` validate). `quick-frontend`: frontend lint, i18n check, type-check, Vitest, build. `quick-frontend-e2e` (frontend route): the Playwright tiers — pixel-only i18n visual smoke (`visual`), the rest of the i18n suite (`ui-i18n`), fixture-harness capture, placeholder-guard and chrome-top inset (`ui-guards`), FTX-1 RIT e2e (`journey-1`), operator journey sharded 7 ways by `playwright --shard=i/n` (tests per shard weighted by `QUICK_JOURNEY_SHARD_WEIGHTS` to balance duration), each leg shifting all journey server ports by `(shard - 1) * 400` so legs sharing a CI host cannot collide (`journey-1`–`journey-7`, MOR-4685). `quick` runs no checks: it fails unless every selected half and tier succeeded and every unselected one was skipped | Required (`quick`) |
| `docs-only-quick.yml` | `pull_request` to `main` (opened, reopened, synchronize, ready_for_review); skips fork heads, whose read-only token cannot publish the status | `[self-hosted, linux, light]` | No tests. Publishes the `quick` status as success when every changed file passes `.github/scripts/docs-only-paths.js: allDocumentationFiles` | Required (`quick`), for documentation-only heads |
| `agent-review-gate.yml` | `pull_request` (opened, reopened, synchronize, ready_for_review, labeled, unlabeled), `pull_request_review` (submitted, dismissed), `issue_comment` (created, edited, deleted) and `workflow_dispatch` (input `pr_number`, to re-evaluate after a review thread is resolved) | `[self-hosted, linux, light]` | Publishes `Agent Review Gate`: green when a trusted exact-head `Agent Review: PASS` directive (posted after the local Codex CLI review of that head) exists and no active BLOCKED directive does; the GitHub Codex bot review and its open threads are advisory text only | Required (`Agent Review Gate`) |
| `agent-review-gate-v2.yml`, `quick-v2.yml` | `issue_comment` and `workflow_run` of `Tests (quick)` respectively (`pull_request_target` removed 2026-12-07: GitHub blocks the event by default in public repositories without an applicable Actions event policy) | `[self-hosted, linux, light]` | Publish the observation-only contexts `Agent Review Gate v2 observe` and `quick-v2-observe` | Informational; [base-controlled-required-gates.md](../internals/base-controlled-required-gates.md) says they must never be configured as required checks |
| `visual.yml` | `pull_request` to `main` when a non-documentation file under `frontend/` changes; `workflow_dispatch` | `changes`: `[self-hosted, linux, light]`; `visual`: `[self-hosted, linux, build]` | Pixel-diff against the approved baselines; the `regenerate` dispatch input renders new baselines and uploads them as an artifact | Informational |
| `consumer-contracts-gate.yml` | `pull_request` to `main`, path-filtered | `[self-hosted, linux, light]` | `scripts/run_consumer_contracts.py`: checks the expectations in `contracts/consumer-expectations/` against the producer surface | Informational |
| `state-types-gate.yml` | `pull_request` to `main`, path-filtered | `[self-hosted, linux, light]` | `scripts/gen_state_types.py --check`: fails when the generated block of `frontend/src/lib/types/state.ts` is stale | Informational |
| `rebrand-gate.yml` | `pull_request` to `main` (no path filter) and `merge_group` | `[self-hosted, linux, light]` | `.github/scripts/check-rebrand-allowlist.sh` (job `grep-gate`) | Reports on every PR and merge group so it can be a required context; required once the ruleset lists `grep-gate` |
| `doc-citation-gate.yml` | `pull_request` to `main`, only when `docs/**`, a `*.md` file, `.github/scripts/check-doc-citations.sh` or the workflow file changes | `[self-hosted, linux, light]` | The citation, link and dangling-citation checks of `check-doc-citations.sh` | Informational |
| `focused.yml` (optional, run by the author) | `workflow_dispatch` | `[self-hosted, linux, build]` | Checks out the commit given as the `revision` input and runs only the pytest, Ruff and Vitest targets passed as JSON arrays | Informational; not a required status |

While a pull request is a draft, the self-hosted jobs `quick-frontend`, `quick-frontend-e2e`, `quick-python`, `quick-python-tests` and `quick` (`quick.yml`) and `visual` (`visual.yml`) are skipped by their `if:` conditions (`github.event.pull_request.draft == false`). They start when the pull request is marked ready for review.

`quick.yml` passes no `-m` to pytest, so `addopts` in `pyproject.toml` (`-m 'not slow and not benchmark'`) deselects the `slow`-marked tests. `tests/test_ci_pytest_invocation.py: test_quick_passes_no_marker_selection` pins that. The ledger meta-tests described in [Test-quality gates](test-quality-gates.md) run in the sharded `pytest tests/` steps of `quick` (`quick-python-tests`). The duration-balanced partition uses `tests/fixtures/pytest_durations.json` and falls back to crc32 if the timing data is missing or invalid. Both algorithms assign each selected test to exactly one of the six shards (MOR-5314). The Python 3.12 and 3.13 legs each run shard 1 (MOR-5174).

For one week after rollout (MOR-5324), the `classify` job records which Python
test files a mapped mode would select on `pull_request` runs. A separate
`shadow-mapped-upload` job publishes the `shadow-mapped-tests` artifact.
The existing workflow outputs still select the tests that actually run.

Build `expected-runs.json` from the Actions list of `quick.yml` pull-request
runs in the observation window, including cancelled runs and runs with no
artifacts. Map each run ID to its attempts, in order starting at 1. Each attempt
has a `conclusion` and a `shards` object mapping matrix labels to pytest exit
codes (0 for success, the process exit code from a failed **Run tests** step,
or `null` when the code is unknown). Use the jobs from each attempt and compare
their timestamps to omit reused jobs from retries. Include a record for every
attempt, even if its jobs or conclusion are unavailable. For example,
`{"100":[{"conclusion":"failure","shards":{"1":0,"5":1}},{"conclusion":"success","shards":{"5":0}}]}`
shows a partial initial record and a retry of shard 5. An empty `shards` object
is unknown evidence, including for a retry with no recorded shard jobs; do not
infer completeness from a successful workflow conclusion alone.

To estimate runner minutes, also record `timing` on each attempt, keyed by each
recorded shard: `{"job_seconds":40,"test_seconds":20}`. Derive job seconds
from that job's Actions `started_at`/`completed_at`, and test seconds from the
same attempt's **Run tests** step timestamps. Preserve the full JUnit XML with
per-test `time` values and the list of all expected PR quick runs, including
missing data. A missing, invalid, or incomplete timing makes that run's estimate
unknown; never fill it with zero.

Collect the shadow JSON under each run ID and download each shard artifact by
its ID from the corresponding job's upload log, before the one-day retention
expires. Both attempts can publish the same artifact name. Extract each under
`<run-id>/attempt-<number>/shard-pytest-output-<matrix-label>/`.
Run `python3 .github/scripts/shadow_mapped_compare.py <collection-directory>` at the end
of the week. Observed failures count across attempts, so a green retry keeps
the initial failure. Coverage is unknown if the shadow is missing, an attempt
was aborted, or expected shard evidence is incomplete. The reported misses are
a lower bound and the selected file share uses only runs with complete evidence.

In [quick run 47193983508, attempt 1][mor-5324-cost], the Actions timestamps
showed 1 second for the mapping step and 14 seconds of runner time for the
upload job, including setup and teardown. At that rate, 584 PR quick runs
(the count for Nov 27 through Dec 3, 2026 UTC) would cost about 146 additional
light runner-minutes per week if each run executes both once. Applying the same
cost to all 632 attempts in that window would give about 158 runner-minutes.
Both projections assume the same traffic and runner timings, exclude queue
wait, and treat retries that reuse those jobs as free in the first projection.
The selected file share measures file count. Runtime savings require timing data.
The comparator estimates gross shard runner minutes by retaining each job's
measured non-test time and scaling its measured test-step time by the fraction
of JUnit testcase time belonging to selected files, separately for each shard
and attempt. This assumes selected tests consume wall time in the same
proportion as their summed testcase times; xdist scheduling and per-shard
imbalance can change the actual result. It assumes all original shard jobs and
their fixed setup still run, excludes the shadow overhead above and all other
jobs, and is not a prediction of elapsed CI time. Sum the estimate over a full
week of eligible PR pushes; report the number with complete timing and unknown
runs alongside it. Subtract separately measured shadow overhead only when the
same population and retry accounting are used. Missing data prevents a claim
of total weekly savings.

Remove the shadow step, upload job, and temporary CI test invocation after
the observation window.

[mor-5324-cost]: https://github.com/rigplane/rigplane-core/actions/runs/47193983508/attempts/1

## Merge queue

`quick.yml` also runs on `merge_group`, with the same `classify` job and the same `quick` job as the pull-request run (no second copy). `merge-queue-gates.yml` re-derives the pull-request-level `Agent Review Gate` for the queue ref. `rebrand-gate.yml` also runs on `merge_group` (job `grep-gate`), so it can be a required context without stalling the queue. The informational path-filtered gates (`visual.yml`, `consumer-contracts-gate.yml`, `state-types-gate.yml`, `doc-citation-gate.yml`) do not run on `merge_group`, because that event cannot be path-filtered and they are not required contexts; the scheduled `full.yml` run calls them on `main`.

When the first entry of a merge group has a tree byte-identical to the tree of its pull request head, `quick` already passed on exactly that code: the `classify` job answers `reuse=true` (`.github/scripts/queue-tree-reuse.py`, run from the base commit, not the queued one; it also needs the head's `quick` check run to have succeeded) and the `quick` job is skipped, which satisfies the required context. Entries behind another entry, or on a moved `main`, have a different tree and run in full. Any doubt or API error answers `reuse=false`.

## Integration

On a schedule, against `main`. Every run here is informational and attached to no pull request. No workflow except `docs.yml` (documentation deploy) and `main-version-gate.yml` runs on the push to `main`: every change reaches `main` through the merge queue, whose `merge_group` run tested the exact tree that lands, so a push run only repeated it (MOR-3878). The gate is no test re-run: it checks that `main`'s version is newer than the newest release tag, on every push to `main` and daily at 06:30, on `[self-hosted, linux, light]`; a red run is reported by `main-red-policy.yml`.

Scheduled against `main` (each also has `workflow_dispatch`):

| Workflow | Schedule (UTC) | Runner labels | What it runs | Status |
|---|---|---|---|---|
| `full.yml` | Daily 06:00. A tick is skipped when that commit already passed `full.yml` (the `fresh` job) | `[self-hosted, linux, build]` | Python 3.12 and 3.13: Ruff on `src/rigplane/web`, mypy strict on the web boundary, import-linter and `pytest tests/` with `slow` deselected; plus frontend checks and build, the `capture-harness` job and the informational gates `visual.yml`, `state-types-gate.yml`, `consumer-contracts-gate.yml`, `doc-citation-gate.yml` and `rebrand-gate.yml`. Not path-selected. Also updates the tests, version and mypy badges | Informational |
| `platform-subset.yml` | Daily 01:30 | `[self-hosted, macOS, ARM64, platform]` | A fixed list of platform-sensitive test files; see [Platform subset workflow](../internals/ci-platform-subset.md) | Informational |
| `bench-nightly.yml` | Daily 01:30 (weekday and weekend entries) | `[self-hosted, macOS, ARM64, bench]` | Checks of the bench radios; see [Bench nightly](../internals/bench-nightly.md) | Informational |
| `soak-nightly.yml` | Daily 03:17 | `[self-hosted, linux, build]` | A soak of the web stack against the IC-7610 simulator, 3600 s unless the `duration` dispatch input says otherwise; see [Operated soak](../internals/soak.md) | Informational |
| `stryker-nightly.yml` | Daily 03:17 | `[self-hosted, linux, build]` | Stryker mutation run on the frontend view-model modules; see [Frontend mutation testing](mutation-testing-frontend.md) | Informational |
| `mutmut-weekly.yml` | Sunday 22:30 | `[self-hosted, linux, build]` | mutmut sweep configured by `[tool.mutmut]` in `pyproject.toml`; see [Mutation testing](mutation-testing.md) | Informational |

## Release Candidate

The RC tier is `full.yml` on a release-candidate tag (`vX.Y.ZrcN`, pattern `v*rc*`), or one dispatch on `main` or on the release branch (`release/<major>.<minor>.x`; the release skill uses this run as the suite record for the branch head):

```bash
gh workflow run full.yml --ref main -f rc=true
gh workflow run full.yml --ref release/<major>.<minor>.x -f rc=true
```

`rc` is a boolean `workflow_dispatch` input, default false. When it is true, or the run is on a tag, the `Run tests` step passes `-m "not benchmark"`, which replaces the `addopts` selection, so the `slow`-marked tests run as well. RC tags and all dispatches run the `test` job on Python 3.11, 3.12 and 3.13, along with the other jobs described above. `tests/test_ci_pytest_invocation.py: test_full_runs_the_slow_tests_only_for_an_rc_dispatch_or_rc_tag` pins the selection for `rc` true, false and unset, and for a tag. The final is a separate version-only commit on top of the candidate (see "rc receipts for a version-only final" below), so the candidate run plus the checker's version-only proof cover the final tree.

The run is a workflow run on `main`, on the release branch or on the tag, not a status on any pull request, and it is informational for merges. One reader exists (MOR-4544), on two events: on a release, `publish.yml`'s `validate` looks for a successful tag-push run of this workflow on the radio-tested commit (the commit the receipts checker validated) and, if there is one, skips re-running the suite; a `workflow_dispatch` of `publish.yml` on a tag makes the same lookup with the tag's own commit (`GITHUB_SHA` of the dispatch), so a candidate tag whose run passed is not tested again, while the nightly schedule and a dispatch on a branch always run the suite. The receipts check itself is never skipped and stays release-only.

## Rehearsal

Since MOR-4375, `publish.yml` also runs untagged: nightly on the default branch at 06:00 UTC (`schedule`) and on demand (`workflow_dispatch`, no inputs). A rehearsal runs the release pipeline's `validate` and `build` jobs with no release: the radio-smoke receipt step is skipped (`if: github.event_name == 'release'` — there is no release to download receipts from) and the `publish` job is skipped the same way, so a rehearsal never reaches `uv publish` and never touches PyPI. The build job's installed-profile smoke uses `GITHUB_SHA` — the scheduled or dispatched ref's head, no tag needed — and `uv build` versions the wheel from the checked-out `pyproject.toml`.

A candidate is cut only from a commit whose rehearsal run is green on the ref being cut (`AGENTS.md`, "Release-candidate freeze"). A release is cut as `release/<major>.<minor>.x` from a green `main` commit; `main` itself is never frozen. GitHub runs scheduled workflows on the default branch only, so the active release branch is rehearsed with `gh workflow run publish.yml --ref release/<major>.<minor>.x` once the trigger change has been carried onto that branch. The rehearsal status is informational — nothing in GitHub requires it. Before the release branch is merged back into `main` (a normal PR, squashed by the queue), run the `git cherry` check described in `AGENTS.md`, "Release branches". After the back-merge, main's version moves to the next development version (`X.Y.(Z+1).dev0` after a released `vX.Y.Z`): a normal PR edits the `version` line in `pyproject.toml` and the project's own entry in `uv.lock`, and `scripts/release/check_main_version.py: check` must pass — the tree's version strictly newer than the newest `v*` tag, the two version files in agreement (MOR-4714). Since MOR-5813 nothing depends on remembering this: `main-version-gate.yml` runs the checker on every push to `main` and once a day (a red is reported by `main-red-policy.yml`), and the release pre-flight runs it against `origin/main`, so the next candidate is not cut while main is behind.

## Release (Stable)

`publish.yml` runs on `release` `published` (its nightly rehearsal triggers are covered above):

1. `validate` on `[self-hosted, linux, build]`, Python 3.12 and 3.13 (3.11 is not in its matrix). After checkout it installs uv and the matrix Python, then the radio-smoke receipt gate runs (see below): it downloads `radio-smoke-rx.json` and `radio-smoke-tx.json` from the triggering release with the job's `GITHUB_TOKEN` and runs `uv run --no-project python scripts/release/check_radio_smoke.py check --tag "$TAG" --git-sha "$GITHUB_SHA"` on them — the matrix interpreter, because the runners' system python3 is 3.10 with no tomllib. A missing asset fails the download; a red receipt fails the checker — either way the job is red before the expensive steps start. The rest of the job: frontend `npm run check`, Vitest and build; Ruff check and format check on `src/` and `tests/`; mypy strict on `src/rigplane/web`; import-linter; `pytest tests/ -n auto -m 'not benchmark'`, so `slow`-marked tests run (`test_publish_validate_runs_the_slow_tests` in `tests/test_ci_pytest_invocation.py`).
2. `build`, which `needs` `validate`: frontend build, `uv build`, an installed-profile smoke of the wheel, artifact upload.
3. `publish`, which `needs` `build`: uploads to PyPI through the `pypi` environment. On 2026-10-12 that environment had no protection rules (`gh api repos/rigplane/rigplane-core/environments`), so no approval step sits between `build` and `publish`; the job's `if: github.event_name == 'release'` (MOR-4375) is what keeps the nightly rehearsal away from the upload.

The release exists before this workflow starts, so a red `validate` or `build` stops the PyPI upload and leaves the tag and the GitHub Release in place. `publish.yml` has no `prerelease` condition, so it also runs for a release marked pre-release: on 2026-10-12 `gh release list` showed `v3.0.0b15` as a pre-release, and `gh run list --workflow publish.yml` showed a `release`-event run for it. The only workflow that checks the pre-release flag is `dispatch-downstream.yml`, listed below.

### Radio-smoke receipts

Both receipts are JSON objects written before the release is published and uploaded as release assets — `radio-smoke-rx.json` by the RX-only smoke procedure and `radio-smoke-tx.json` by the live TX smoke (Pro `qa/bench/dogfood/tx_smoke.py`, which keys an IC-705 into a dummy load). The format below is the contract between those producers and `scripts/release/check_radio_smoke.py`; the checker exits non-zero with one line per violation when any rule breaks.

| Field | Fragment | Type | Rule |
|---|---|---|---|
| `schema` | both | number | exactly `1` |
| `kind` | both | string | `"rx"` in the RX fragment, `"tx"` in the TX fragment |
| `core_version` | both | string | the tag version without its leading `v` — or, for a version-only final (see below), the candidate version `X.Y.ZrcN` with the same `X.Y.Z` |
| `git_sha` | both | string | the tagged commit (`GITHUB_SHA` of the release event) — or, for a version-only final, the candidate commit, with both receipts naming the same one |
| `verdict` | both | string | `"PASS"` |
| `generated_at` | both | string | ISO 8601 timestamp, parseable and not in the future |
| `radios` | `rx` | object | non-empty map of radio name to `"PASS"` |
| `audio_rows` | `rx` | object | optional map of `session/row` to `{verdict, frames_received}` — since MOR-5313 every listed audio row carries its delivered-frame count (integer ≥ 0), and a `PASS` row needs at least one frame |
| `sequences` | `tx` | object | exactly the keys `single`, `rekey_150ms`, `rekey_immediate`, `double_cycle`, `force_off_inflight`, each `"PASS"` |
| `stuck_tx` | `tx` | boolean | `false` — no wedged transmitter was observed |
| `release_debt` | `tx` | boolean | `false` — no undrained TX-side work remained |
| `ended_rx` | `tx` | boolean | `true` — a fresh radio-sourced RX observation closed the run |

### rc receipts for a version-only final

Release candidates keep the rc version in `pyproject.toml` and the project's entry in
`uv.lock`. Before cutting the RC tag, check the committed candidate's version files and
release heading:

```sh
uv run --no-project python scripts/release/promotion_proof.py check \
  --candidate HEAD --candidate-only --repo .
```

The final is a separate commit. Its only permitted differences are the project version
assignment in `pyproject.toml`, the project's version assignment in `uv.lock`, and
candidate-to-final version substitutions in the release heading and compare links of
`docs/CHANGELOG.md`. The changelog may already use the final heading, or remain unchanged;
its body and all other lines must remain unchanged. Added, removed, renamed, or mode-changed
files are forbidden. Before pushing the final tag, prove the committed final against the
RC tag:

```sh
uv run --no-project python scripts/release/promotion_proof.py check \
  --candidate vX.Y.ZrcN --final HEAD --repo .
```

`scripts/release/promotion_proof.py: prove_promotion` implements this rule. A different
change requires a new RC. The candidate's RX+TX smoke receipts cover a version-only final;
`publish.yml` validates the final unless an eligible `full.yml` run is reused (MOR-4544).

So a receipt pair produced against the candidate (`core_version` `X.Y.ZrcN`, `git_sha` the candidate commit, tag `vX.Y.ZrcN` on it) also validates for the final tag `vX.Y.Z` — the receipts keep naming what was really tested, and the checker (`uv run --no-project python scripts/release/check_radio_smoke.py check --tag vX.Y.Z --git-sha FINAL --rx … --tx … --repo …`) proves the version-only diff in the checked-out repo. `publish.yml`'s `validate` job checks out full history with tags (`fetch-depth: 0`) and passes `--repo "$GITHUB_WORKSPACE"` for exactly this. A receipt pair naming the final tag version and commit validates exactly as before, without touching the repo. A mix of one final-matching and one candidate receipt fails.

The candidate path requires all of the following; each failure prints one `rc:`-prefixed line and fails the gate (any git or parse error fails closed):

0. rx and tx name the same candidate (`core_version` and `git_sha` equal; the version is `X.Y.ZrcN` with the same `X.Y.Z` as the tag, `N >= 1`, and the sha is 40 hex) — a mix of one final-matching and one candidate receipt fails;
1. tag `vX.Y.ZrcN` resolves through `refs/tags/` to the receipt `git_sha` (a same-named branch is not a tag), and the candidate commit is an ancestor of the final commit;
2. `promotion_proof.py: prove_promotion` checks that the tree has only permitted
   version-line changes, and that both TOML files contain the claimed candidate and
   final versions. It rejects changes to changelog body lines and unrelated files.

A candidate of a different `X.Y.Z`, a malformed sha, a missing repo/commit/tag, or any git error fails closed. Verdict, timestamps and the per-kind rules are unchanged in both modes.

## Outside the tiers

`docs.yml` and `dispatch-downstream.yml` publish rather than check; the other three start only from a manual or reusable trigger.

| Workflow | Trigger | Runner labels | What it does |
|---|---|---|---|
| `docs.yml` | `push` to `main` when `docs/**`, `mkdocs.yml`, `src/rigplane/**`, the build script or the workflow file change; `workflow_dispatch` | `deploy`: `[self-hosted, linux, light, home]`; `build` and `indexnow`: `[self-hosted, linux, light]` | Builds the versioned documentation site, deploys it to GitHub Pages from `main`, then pings IndexNow. No `pull_request` trigger |
| `dispatch-downstream.yml` | `release` `published`, only when the release is not a pre-release and its body lacks `[no-downstream-bump]` | `[self-hosted, linux, light, home]` | Opens version-bump pull requests in downstream repositories when its app secrets are set |
| `fleet-native-focused.yml` | `workflow_call` only | Selected by its matrix | Native Core CLI checks, run when another workflow calls it |
| `private-core-artifact.yml`, `private-core-b14-artifact.yml` | `workflow_dispatch` only | `[self-hosted, linux, build, X64]` | Build Core artifacts from a commit pinned in the workflow and upload them |

## What no workflow enforces

Live radio smoke **is** enforced: since MOR-3839, `publish.yml`'s `validate` job refuses a release whose `radio-smoke-rx.json` or `radio-smoke-tx.json` assets are missing, malformed, attached to the wrong tag or commit, or carry anything but PASS (see "Radio-smoke receipts" above). What no workflow still enforces: a bench-certification night, a 24-hour soak, or an open-issue count as a condition of an RC dispatch or of `publish.yml`. The nightly rehearsal (MOR-4375) likewise runs green or red, but nothing in GitHub mechanically blocks cutting a candidate from a commit whose rehearsal is not green — that condition lives in `AGENTS.md` ("Release-candidate freeze") and remains operator judgement.
