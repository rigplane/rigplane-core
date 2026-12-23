'use strict';
const REPOSITORY = Object.freeze({ id: 1166377435, owner: 'rigplane', repo: 'rigplane-core', fullName: 'rigplane/rigplane-core', });
const LEGACY_WORKFLOW = Object.freeze({ id: 270532868, name: 'Tests (quick)', path: '.github/workflows/quick.yml', actionsAppId: 15368, });
const OBSERVATION_CONTEXT = 'quick-v2-observe';
const OBSERVER_PATH = '.github/scripts/quick-v2-metadata-policy-v1.js';
const POLICY_PATH = '.github/scripts/base-gate-policy-v1.js';
const CONTROL_PATHS = Object.freeze([ LEGACY_WORKFLOW.path, '.github/scripts/classify-quick-paths.py', POLICY_PATH, '.github/workflows/quick-v2.yml', OBSERVER_PATH, ]);
const SHA_PATTERN = /^[0-9a-f]{40}$/u;
const LIFECYCLE_ACTIONS = new Set([ 'opened', 'reopened', 'synchronize', 'ready_for_review', 'converted_to_draft', 'edited', ]);
class ObservationError extends Error { constructor(code, message, options = {}) { super(message);
    this.name = 'ObservationError';
    this.code = code;
    this.publish = options.publish ?? false;
    this.targetSha = options.targetSha ?? null;
  }
}
function assertSha(value, label) { if (typeof value !== 'string' || !SHA_PATTERN.test(value)) { throw new ObservationError('invalid_binding', `${label} is not an exact commit SHA`);
  }
  return value;
}
function relevantLifecycle(payload) { const action = payload?.action;
  if (!LIFECYCLE_ACTIONS.has(action)) { return false;
  }
  if (action !== 'edited') { return true;
  }
  const changes = payload?.changes;
  return changes !== null && typeof changes === 'object' && Object.prototype.hasOwnProperty.call(changes, 'base');
}
function stableAssessment(value) { const ordered = (item) => { if (Array.isArray(item)) { return item.map(ordered);
    }
    if (item !== null && typeof item === 'object') { return Object.fromEntries( Object.keys(item).sort().map((key) => [key, ordered(item[key])]), );
    }
    return item;
  };
  return JSON.stringify(ordered(value));
}
function statusDescription(code) { const descriptions = { admitted: 'Metadata/policy observation: waiting for canonical legacy quick.', draft: 'Metadata/policy observation: draft; substantive quick is not expected.', terminal_match: 'Metadata/policy observation: canonical legacy quick matched.', fork: 'Unknown: fork execution is outside this metadata observation.', stale_base: 'Unknown: pull request base is not the live main head.', stale_head: 'Unknown: legacy quick belongs to a stale pull request head.', stale_run: 'Unknown: legacy quick is not the latest run and attempt.', ambiguous_pull: 'Unknown: legacy quick has no unique current pull request.', closed_pull: 'Metadata/policy observation: pull request closed; nothing to observe.', control_diff: 'Unknown: candidate changes trusted quick observation controls.', route_mismatch: 'Unknown: trusted route and observed legacy jobs disagree.', skipped_substantive: 'Unknown: legacy quick succeeded while its worker was skipped.', terminal_failure: 'Metadata observation: canonical legacy quick did not succeed.', invalid_binding: 'Unknown: canonical legacy quick metadata did not bind.', };
  return descriptions[code] ?? descriptions.invalid_binding;
}
function assessment({kind, code, state = null, publish = false, targetSha = null, pullNumber = null, baseSha = null, headSha = null, runId = null, runAttempt = null, runConclusion = null, routes = null, jobTopology = null, metrics = null}) { return { kind, code, state, publish, targetSha, pullNumber, baseSha, headSha, runId, runAttempt, runConclusion, routes, jobTopology, description: statusDescription(code), metrics: metrics ?? { route_job_concordance: null, terminal_binding_coverage: false, false_success_publications: 0, stale_head_publications: 0, }, };
}
async function getTreeEntry(github, owner, repo, commitSha, repositoryPath) { assertSha(commitSha, 'tree commit');
  const parts = repositoryPath.split('/');
  if ( parts.length === 0 || parts.some((part) => part.length === 0 || part === '.' || part === '..') || repositoryPath.startsWith('/') || repositoryPath.includes('\\') || repositoryPath.includes('\0') ) { throw new ObservationError('invalid_binding', 'trusted control path is invalid');
  }
  const commitResponse = await github.request( 'GET /repos/{owner}/{repo}/git/commits/{commit_sha}', {owner, repo, commit_sha: commitSha}, );
  let treeSha = assertSha(commitResponse.data.tree?.sha, 'root tree');
  for (let index = 0; index < parts.length; index += 1) { const treeResponse = await github.request( 'GET /repos/{owner}/{repo}/git/trees/{tree_sha}', {owner, repo, tree_sha: treeSha}, );
    if (treeResponse.data.truncated === true || !Array.isArray(treeResponse.data.tree)) { throw new ObservationError('invalid_binding', 'trusted control tree is incomplete');
    }
    const matches = treeResponse.data.tree.filter((entry) => entry.path === parts[index]);
    if (matches.length !== 1) { throw new ObservationError('invalid_binding', 'trusted control tree path is ambiguous');
    }
    const entry = matches[0];
    const final = index === parts.length - 1;
    if (!final) { if (entry.mode !== '040000' || entry.type !== 'tree') { throw new ObservationError('invalid_binding', 'trusted control parent is not a tree');
      }
      treeSha = assertSha(entry.sha, 'nested tree');
      continue;
    }
    if (entry.mode !== '100644' || entry.type !== 'blob') { throw new ObservationError('invalid_binding', 'trusted control is not a regular non-executable file');
    }
    return {mode: entry.mode, type: entry.type, sha: assertSha(entry.sha, 'control blob')};
  }
  throw new ObservationError('invalid_binding', 'trusted control path did not resolve');
}
async function readBaseFile(github, owner, repo, baseSha, repositoryPath) { const entry = await getTreeEntry(github, owner, repo, baseSha, repositoryPath);
  const blobResponse = await github.request( 'GET /repos/{owner}/{repo}/git/blobs/{file_sha}', {owner, repo, file_sha: entry.sha}, );
  const blob = blobResponse.data;
  if ( blob.encoding !== 'base64' || typeof blob.content !== 'string' || !Number.isSafeInteger(blob.size) || blob.size <= 0 || blob.size > 250000 ) { throw new ObservationError('invalid_binding', 'trusted base control blob is invalid');
  }
  return Buffer.from(blob.content, 'base64').toString('utf8');
}
async function assertControlsUnchanged(github, owner, repo, baseSha, headSha) { for (const repositoryPath of CONTROL_PATHS) { const baseEntry = await getTreeEntry(github, owner, repo, baseSha, repositoryPath);
    let headEntry;
    try { headEntry = await getTreeEntry(github, owner, repo, headSha, repositoryPath);
    } catch { throw new ObservationError('control_diff', 'candidate control entry is invalid', { publish: true, targetSha: headSha, });
    }
    if (stableAssessment(baseEntry) !== stableAssessment(headEntry)) { throw new ObservationError('control_diff', 'candidate changes trusted controls', { publish: true, targetSha: headSha, });
    }
  }
}
async function loadRoutePolicy(github, owner, repo, baseSha) { const source = await readBaseFile(github, owner, repo, baseSha, POLICY_PATH);
  const policyModule = {exports: {}};
  new Function('module', 'exports', source)(policyModule, policyModule.exports);
  const policy = policyModule.exports;
  if (typeof policy.assertSha !== 'function' || typeof policy.classifyPullFiles !== 'function') { throw new ObservationError('invalid_binding', 'trusted route policy exports are invalid');
  }
  return policy;
}
async function listPullFiles(github, owner, repo, pull) { const files = await github.paginate( 'GET /repos/{owner}/{repo}/pulls/{pull_number}/files', {owner, repo, pull_number: pull.number, per_page: 100}, );
  if (!Array.isArray(files) || files.length !== pull.changed_files) { throw new ObservationError('invalid_binding', 'pull request file metadata is incomplete', { publish: true, targetSha: pull.head.sha, });
  }
  return files;
}
async function classifyPull(github, owner, repo, baseSha, pull) { try { const policy = await loadRoutePolicy(github, owner, repo, baseSha);
    const files = await listPullFiles(github, owner, repo, pull);
    policy.assertSha(pull.head.sha, 'head');
    policy.assertSha(baseSha, 'base');
    return policy.classifyPullFiles(files, pull.changed_files);
  } catch (error) { if (error instanceof ObservationError) { throw error;
    }
    throw new ObservationError('invalid_binding', 'trusted route classification failed', { publish: true, targetSha: pull.head?.sha ?? null, });
  }
}
function assertRepository(context, repository) { if ( context.repo.owner !== REPOSITORY.owner || context.repo.repo !== REPOSITORY.repo || repository?.id !== REPOSITORY.id || repository?.full_name !== REPOSITORY.fullName ) { throw new ObservationError('invalid_binding', 'event repository is not canonical'); } }
async function getPull(github, owner, repo, pullNumber) { if (!Number.isSafeInteger(pullNumber) || pullNumber <= 0) { throw new ObservationError('ambiguous_pull', 'pull request number is invalid'); }
  const response = await github.request( 'GET /repos/{owner}/{repo}/pulls/{pull_number}', {owner, repo, pull_number: pullNumber}, );
  return response.data;
}
function canonicalRunRepository(repository) { return repository?.id === REPOSITORY.id && repository?.name === REPOSITORY.repo && repository?.url === `https://api.github.com/repos/${REPOSITORY.fullName}`; }
function bindRunPullRequest(run, liveBaseSha) { const liveMain = assertSha(liveBaseSha, 'live main');
  const headSha = assertSha(run.head_sha, 'workflow run head');
  if (!Array.isArray(run.pull_requests) || run.pull_requests.length !== 1) { throw new ObservationError('ambiguous_pull', 'run does not record exactly one pull request association', {publish: false, targetSha: headSha}); }
  const associated = run.pull_requests[0]; const pullNumber = associated?.number;
  const associatedHead = assertSha(associated?.head?.sha, 'workflow run associated head'); const associatedBase = assertSha(associated?.base?.sha, 'workflow run associated base');
  if ( !Number.isSafeInteger(pullNumber) || pullNumber <= 0 || associated?.base?.ref !== 'main' || !canonicalRunRepository(associated?.head?.repo) || !canonicalRunRepository(associated?.base?.repo) ) { throw new ObservationError('invalid_binding', 'workflow run pull request association is not canonical', {publish: false, targetSha: headSha}); }
  // GitHub reports the PR's current head in a run's association, so a run whose PR has since moved to a new head
  // (superseded, usually cancelled by quick's concurrency) is stale, not a binding failure (MOR-3875 follow-up).
  // Checked only after the PR number, base ref and both repository identities are canonical.
  if (associatedHead !== headSha) { throw new ObservationError('stale_head', 'workflow run belongs to a superseded pull request head', {publish: false, targetSha: headSha}); }
  if (associatedBase !== liveMain) { throw new ObservationError('stale_base', 'workflow run recorded base is not live main', {publish: false, targetSha: headSha}); }
  return {pullNumber, headSha, baseSha: associatedBase};
}
// MOR-4647: release branches carry quick.yml with `branches: [main,
// 'release/**']` (MOR-4214), so every completed release-target legacy run
// also fires this observer. The observation domain is live main by design,
// so a release-target completion skips green without publication, before the
// main-only binding assessment (which would fail it as invalid_binding and
// red both jobs while posting nothing). Anything not shaped exactly like a
// canonical release-target association falls through and still fails closed.
function releaseTargetAssociation(run) {
  if (!Array.isArray(run?.pull_requests) || run.pull_requests.length !== 1) { return null; }
  const associated = run.pull_requests[0];
  if (!Number.isSafeInteger(associated?.number) || associated.number <= 0) { return null; }
  if (!canonicalRunRepository(associated?.head?.repo) || !canonicalRunRepository(associated?.base?.repo)) { return null; }
  const ref = associated?.base?.ref;
  if (typeof ref !== 'string' || !ref.startsWith('release/') || ref.length <= 'release/'.length) { return null; }
  return associated;
}
function bindPull(pull, liveBaseSha, expectedHeadSha = null) { const headSha = assertSha(pull.head?.sha, 'pull request head');
  const baseSha = assertSha(pull.base?.sha, 'pull request base');
  if (expectedHeadSha !== null && headSha !== expectedHeadSha) { throw new ObservationError('stale_head', 'run head is no longer current', { publish: false, targetSha: headSha, }); }
  // A pull request merged or closed while the observation ran has nothing left to observe: skip without posting.
  if (pull.state === 'closed' && pull.base?.ref === 'main' && pull.base?.repo?.id === REPOSITORY.id && pull.base?.repo?.full_name === REPOSITORY.fullName) { throw new ObservationError('closed_pull', 'pull request closed before publication', {publish: false, targetSha: headSha}); }
  if ( pull.state !== 'open' || pull.base?.ref !== 'main' || pull.base?.repo?.id !== REPOSITORY.id || pull.base?.repo?.full_name !== REPOSITORY.fullName ) { throw new ObservationError('invalid_binding', 'pull request target is not canonical main', { publish: true, targetSha: headSha, }); }
  if (baseSha !== liveBaseSha) { throw new ObservationError('stale_base', 'pull request base is not live main', { publish: true, targetSha: headSha, }); }
  return { headSha, baseSha, sameRepository: pull.head?.repo?.id === REPOSITORY.id && pull.head?.repo?.full_name === REPOSITORY.fullName, };
}
function bindPullToRun(pull, liveBaseSha, runBinding) { if (pull.number !== runBinding.pullNumber) { throw new ObservationError('ambiguous_pull', 'live pull request number does not match the run association', {publish: true, targetSha: runBinding.headSha}); }
  const binding = bindPull(pull, liveBaseSha, runBinding.headSha); if (binding.baseSha !== runBinding.baseSha) { throw new ObservationError('stale_base', 'live pull request base does not match the run association', {publish: true, targetSha: runBinding.headSha}); }
  return binding;
}
async function assertMergeParents(github, owner, repo, pull, baseSha, headSha) { if (pull.merge_commit_sha === null || pull.merge_commit_sha === headSha) { return false; }
  const mergeSha = assertSha(pull.merge_commit_sha, 'pull request merge commit');
  const response = await github.request( 'GET /repos/{owner}/{repo}/git/commits/{commit_sha}', {owner, repo, commit_sha: mergeSha}, );
  const parents = response.data.parents;
  if ( !Array.isArray(parents) || parents.length !== 2 || parents[0]?.sha !== baseSha || parents[1]?.sha !== headSha ) { throw new ObservationError('invalid_binding', 'pull request merge parents do not bind base and head', { publish: true, targetSha: headSha, }); }
  return true;
}
async function listAttemptJobs(github, owner, repo, runId, runAttempt) { const jobs = [];
  let totalCount = null;
  const iterator = github.paginate.iterator( 'GET /repos/{owner}/{repo}/actions/runs/{run_id}/attempts/{attempt_number}/jobs', {owner, repo, run_id: runId, attempt_number: runAttempt, per_page: 100}, );
  for await (const response of iterator) { const page = response.data;
    if (!Array.isArray(page) || !Number.isSafeInteger(page.total_count)) { throw new ObservationError('invalid_binding', 'legacy quick job metadata is invalid'); }
    const pageJobs = page;
    totalCount ??= page.total_count;
    jobs.push(...pageJobs);
  }
  if (totalCount === null || jobs.length !== totalCount) { throw new ObservationError('invalid_binding', 'legacy quick job topology is incomplete'); }
  return jobs;
}
// MOR-3875: legacy quick runs classify, two parallel worker halves, and the
// `quick` aggregator on the light pool. classify sits on the light pool. The
// halves run on build pools (MOR-4214), not on the 2 GiB gate pool.
// MOR-4373: each half additionally has a sharded matrix tier —
// `quick-python-tests (1)`..`(6)` (MOR-5314) beside quick-python and
// `quick-frontend-e2e (visual|ui-i18n|ui-guards|journey-N)` beside quick-frontend
// (MOR-4685: the journey leg is itself QUICK_JOURNEY_SHARDS
// `playwright --shard=i/n` legs). MOR-5174: the python tier also carries
// shard 1 once on each interpreter the release validate uses, as the
// `quick-python-tests (1-py3.12)` and `(1-py3.13)` legs of the same matrix
// (the version is inside the one matrix key, preserving plain shard names).
// A matrix job whose job-level `if` is false collapses to exactly ONE entry
// named after the job id (verified on Pro's skipped pytest matrix), so each
// tier's topology is valid either as its full leg set or as that single
// skipped entry. The frontend tier is required exactly by the frontend route
// (base frontend implies classifier frontend); no base route pins the python
// suite tier, because the base core route also covers unknown roots whose
// runs legitimately skip it — the aggregator's own selection check is what
// fails a skipped selected tier there.
// Owner direction 2026-11-20: quick-frontend, the journey e2e legs
// and the python halves request the arch-neutral build set, so any build
// runner (ARM64 or X64) may serve them. A job's `labels` field is the
// REQUESTED runs-on set, not the runner's architecture, so the rules below
// police the request: an arch-neutral request matches, and an architecture
// request on an arch-neutral worker is still a routing mismatch (the
// immutable gate test pins both directions). The visual e2e leg is the one
// architecture pin left — its pixel baselines are arm64 Linux Chromium
// renders — so it must request the ARM64 queue-arm64 lane (2026-11-25: on
// the build pool arch-neutral jobs took every ARM64 slot and starved it).
// MOR-4097: merge_group runs of the worker jobs request the reserved queue
// lane (self-hosted,Linux,queue; ARM64,queue-arm64 for the visual leg) instead of
// the build set. This observer only binds pull_request runs (see
// assertCanonicalRun), which request the build set for every worker except
// the visual leg, so a queue request on any other observed worker is a mismatch.
// MOR-4789: lowercase scheme spelling; build/queue remain reservation exceptions.
const BUILD_POOL_LABELS = Object.freeze(['self-hosted', 'linux', 'build']);
const ARM64_VISUAL_LABELS = Object.freeze(['self-hosted', 'linux', 'arm64', 'queue-arm64']);
const LIGHT_LABELS = Object.freeze(['self-hosted', 'linux', 'light']);
const PYTHON_TEST_LEGS = Object.freeze([
  'quick-python-tests (1)',
  'quick-python-tests (2)',
  'quick-python-tests (3)',
  'quick-python-tests (4)',
  'quick-python-tests (5)',
  'quick-python-tests (6)',
  'quick-python-tests (1-py3.12)',
  'quick-python-tests (1-py3.13)',
]);
const FRONTEND_E2E_LEGS = Object.freeze(['quick-frontend-e2e (visual)', 'quick-frontend-e2e (ui-i18n)', 'quick-frontend-e2e (ui-guards)', 'quick-frontend-e2e (journey-1)', 'quick-frontend-e2e (journey-2)', 'quick-frontend-e2e (journey-3)', 'quick-frontend-e2e (journey-4)', 'quick-frontend-e2e (journey-5)', 'quick-frontend-e2e (journey-6)', 'quick-frontend-e2e (journey-7)']);
function hasLabels(job, labels) { return Array.isArray(job?.labels) && labels.every((label) => job.labels.some((actual) => typeof actual === 'string' && actual.toLowerCase() === label)); }
// Neutral or ARM64 build request (the pre-2026-11-20 frontend shape) is
// valid; an X64 request on a frontend worker is not.
const frontendWorkerPool = (job) => hasLabels(job, BUILD_POOL_LABELS) && !hasLabels(job, ['x64']);
// Neutral or X64 build request (the pre-2026-11-20 python shape) is valid;
// an ARM64 request on a python worker is not.
const pythonWorkerPool = (job) => hasLabels(job, BUILD_POOL_LABELS) && !hasLabels(job, ['arm64']);
// The visual leg keeps the ARM64 pin (arm64 pixel baselines) on the
// queue-arm64 lane, so its request must include that lane's labels.
const visualLegPool = (job) => hasLabels(job, ARM64_VISUAL_LABELS);
function ranOnRunner(job) { return job !== undefined && job.conclusion !== 'skipped' && typeof job.runner_name === 'string' && job.runner_name.length > 0; }
function tierShape(jobs, legs, bareName) {
  const bare = jobs.filter((job) => job.name === bareName);
  const legJobs = legs.map((name) => jobs.filter((job) => job.name === name));
  const ranInFull = bare.length === 0 && legJobs.every((found) => found.length === 1);
  return {
    ranInFull,
    skipped: bare.length === 1 && legJobs.every((found) => found.length === 0),
    // Empty unless the tier ran in full, so a skipped tier contributes no
    // worker to bind to a runner.
    legs: ranInFull ? legJobs.map((found) => found[0]) : [],
    bare: bare[0],
  };
}
function evaluateJobTopology(run, jobs, routes, draft) {
  const shadowUpload = jobs.find((job) => job.name === 'shadow-mapped-upload');
  const singleNames = ['classify', 'quick-frontend', 'quick-python', 'quick'];
  const singles = singleNames.map((name) => jobs.filter((job) => job.name === name));
  const pythonTests = tierShape(jobs, PYTHON_TEST_LEGS, 'quick-python-tests');
  const frontendE2e = tierShape(jobs, FRONTEND_E2E_LEGS, 'quick-frontend-e2e');
  const expectedCount = singleNames.length + (pythonTests.ranInFull ? PYTHON_TEST_LEGS.length : 1) + (frontendE2e.ranInFull ? FRONTEND_E2E_LEGS.length : 1) + Number(Boolean(shadowUpload));
  const topologyMatches = singles.every((found) => found.length === 1) && (pythonTests.ranInFull || pythonTests.skipped) && (frontendE2e.ranInFull || frontendE2e.skipped) && jobs.length === expectedCount && jobs.every((job) => job.run_attempt === run.run_attempt && job.status === 'completed');
  const [classify, frontend, python, quick] = singles.map((found) => found[0]);
  const workers = [[frontend, frontendWorkerPool], [python, pythonWorkerPool], ...pythonTests.legs.map((job) => [job, pythonWorkerPool]), ...frontendE2e.legs.map((job) => [job, job.name === 'quick-frontend-e2e (visual)' ? visualLegPool : frontendWorkerPool])];
  const frontendRequired = routes.frontend === true;
  const pythonRequired = routes.ci === true;
  const classifyMatches = classify?.conclusion === 'success' && hasLabels(classify, LIGHT_LABELS);
  const workersBound = workers.every(([job, pool]) => job?.conclusion === 'skipped' || (ranOnRunner(job) && pool(job)));
  const skippedWork = quick?.conclusion === 'skipped' || (frontendRequired && frontend?.conclusion === 'skipped') || (frontendRequired && frontendE2e.skipped && frontendE2e.bare?.conclusion === 'skipped') || (pythonRequired && python?.conclusion === 'skipped');
  const quickWasSubstantive = ranOnRunner(quick) && (!frontendRequired || (ranOnRunner(frontend) && frontendE2e.legs.every((job) => ranOnRunner(job)))) && (!pythonRequired || ranOnRunner(python));
  const labelsMatch = hasLabels(quick, LIGHT_LABELS) && workersBound;
  const routeConcordance = topologyMatches && classifyMatches && labelsMatch && routes.docs === false && draft === false && quickWasSubstantive;
  // A draft pull request can classify and upload the shadow report while the workers and aggregator are skipped.
  // That is the expected draft shape, observed as pending (as the lifecycle leg does), not a skipped-substantive failure.
  const draftShape = draft === true && run.conclusion === 'success' && topologyMatches && classifyMatches && jobs.every((job) => job.name === 'classify' || job === shadowUpload || job.conclusion === 'skipped');
  if (draftShape) { return {ok: false, pending: true, code: 'draft', routeConcordance: false};
  }
  if (run.conclusion === 'success' && skippedWork) { return {ok: false, code: 'skipped_substantive', routeConcordance: false};
  }
  if (!routeConcordance) { return {ok: false, code: 'route_mismatch', routeConcordance: false};
  }
  if (run.conclusion !== 'success' || quick.conclusion !== 'success' || workers.some(([job]) => job.conclusion !== 'success' && job.conclusion !== 'skipped') || (pythonTests.skipped && pythonTests.bare.conclusion !== 'skipped') || (frontendE2e.skipped && frontendE2e.bare.conclusion !== 'skipped')) { return {ok: false, code: 'terminal_failure', routeConcordance: true};
  }
  return {ok: true, code: 'terminal_match', routeConcordance: true};
}
async function assessLifecycle({github, context, liveBaseSha}) { if (!relevantLifecycle(context.payload)) { return assessment({kind: 'lifecycle', code: 'irrelevant_edit'});
  }
  assertRepository(context, context.payload.repository);
  const pullNumber = context.payload.pull_request?.number;
  const pull = await getPull(github, REPOSITORY.owner, REPOSITORY.repo, pullNumber);
  let binding = null;
  try { binding = bindPull(pull, liveBaseSha);
    if (!binding.sameRepository) { return assessment({ kind: 'lifecycle', code: 'fork', state: 'failure', publish: true, targetSha: binding.headSha, pullNumber: pull.number, baseSha: binding.baseSha, headSha: binding.headSha, });
    }
    await assertControlsUnchanged( github, REPOSITORY.owner, REPOSITORY.repo, binding.baseSha, binding.headSha, );
    const routes = await classifyPull( github, REPOSITORY.owner, REPOSITORY.repo, binding.baseSha, pull, );
    const code = pull.draft ? 'draft' : 'admitted';
    return assessment({ kind: 'lifecycle', code, state: 'pending', publish: true, targetSha: binding.headSha, pullNumber: pull.number, baseSha: binding.baseSha, headSha: binding.headSha, routes, });
  } catch (error) { if (error instanceof ObservationError) { if (error.code === 'closed_pull') { return assessment({ kind: 'lifecycle', code: 'closed_pull', state: 'success', publish: false, targetSha: error.targetSha, pullNumber: pull.number, baseSha: pull.base?.sha ?? null, headSha: pull.head?.sha ?? null, });
      }
      if (error.code === 'stale_base') { return assessment({ kind: 'lifecycle', code: 'stale_base', state: 'pending', publish: true, targetSha: error.targetSha, pullNumber: pull.number, baseSha: binding?.baseSha ?? pull.base?.sha ?? null, headSha: binding?.headSha ?? pull.head?.sha ?? null, });
      }
      return assessment({ kind: 'lifecycle', code: error.code, state: 'failure', publish: error.publish, targetSha: error.targetSha, pullNumber: pull.number, baseSha: binding?.baseSha ?? pull.base?.sha ?? null, headSha: binding?.headSha ?? pull.head?.sha ?? null, });
    }
    throw error;
  }
}
async function assertUniqueCurrentPullMatchesRun(github, owner, repo, runBinding) { const associated = await github.paginate( 'GET /repos/{owner}/{repo}/commits/{commit_sha}/pulls', {owner, repo, commit_sha: runBinding.headSha, per_page: 100}, );
  const matches = associated.filter((pull) => pull.state === 'open' && pull.head?.sha === runBinding.headSha && pull.base?.ref === 'main' && pull.base?.repo?.id === REPOSITORY.id && pull.base?.repo?.full_name === REPOSITORY.fullName, );
  // The run's own pull request merged or closed before the observation finished (for example #4582 merged by the queue
  // between the producer and the publisher): no open pull request is left to observe, so skip without posting.
  if (matches.length === 0 && associated.some((pull) => pull.number === runBinding.pullNumber && pull.state === 'closed' && pull.head?.sha === runBinding.headSha && pull.base?.ref === 'main' && pull.base?.repo?.id === REPOSITORY.id && pull.base?.repo?.full_name === REPOSITORY.fullName)) { throw new ObservationError('closed_pull', 'run pull request closed before observation', {publish: false, targetSha: runBinding.headSha}); }
  if (matches.length !== 1) { throw new ObservationError('ambiguous_pull', 'run has no unique current pull request', { publish: true, targetSha: runBinding.headSha, }); } if (matches[0].number !== runBinding.pullNumber || matches[0].base?.sha !== runBinding.baseSha) { throw new ObservationError('ambiguous_pull', 'unique current pull request does not match the run association', { publish: true, targetSha: runBinding.headSha, }); }
}
async function assertCanonicalRun(github, context, run, payloadRun, liveBaseSha) { assertRepository(context, run.repository);
  if ( run.workflow_id !== LEGACY_WORKFLOW.id || run.path !== LEGACY_WORKFLOW.path || run.name !== LEGACY_WORKFLOW.name || run.event !== 'pull_request' || run.status !== 'completed' ) { throw new ObservationError('invalid_binding', 'workflow run identity is not canonical'); }
  const runBinding = bindRunPullRequest(run, liveBaseSha); const headSha = runBinding.headSha;
  if (payloadRun.id !== run.id || payloadRun.run_attempt !== run.run_attempt) { throw new ObservationError('stale_run', 'workflow run attempt is no longer current', { publish: true, targetSha: headSha, }); }
  const [workflowResponse, suiteResponse] = await Promise.all([ github.request('GET /repos/{owner}/{repo}/actions/workflows/{workflow_id}', { owner: REPOSITORY.owner, repo: REPOSITORY.repo, workflow_id: LEGACY_WORKFLOW.id, }), github.request('GET /repos/{owner}/{repo}/check-suites/{check_suite_id}', { owner: REPOSITORY.owner, repo: REPOSITORY.repo, check_suite_id: run.check_suite_id, }), ]);
  const workflow = workflowResponse.data; const suite = suiteResponse.data;
  if ( workflow.id !== LEGACY_WORKFLOW.id || workflow.path !== LEGACY_WORKFLOW.path || workflow.name !== LEGACY_WORKFLOW.name || workflow.state !== 'active' || suite.head_sha !== headSha || suite.app?.id !== LEGACY_WORKFLOW.actionsAppId ) { throw new ObservationError('invalid_binding', 'workflow or check-suite identity did not bind', { publish: true, targetSha: headSha, }); }
  return runBinding;
}
async function assertLatestRun(github, owner, repo, run) { const runs = await github.paginate( 'GET /repos/{owner}/{repo}/actions/workflows/{workflow_id}/runs', { owner, repo, workflow_id: LEGACY_WORKFLOW.id, event: 'pull_request', head_sha: run.head_sha, per_page: 100, }, );
  const canonical = runs.filter((candidate) => candidate.workflow_id === LEGACY_WORKFLOW.id && candidate.path === LEGACY_WORKFLOW.path && candidate.event === 'pull_request' && candidate.head_sha === run.head_sha, );
  canonical.sort((left, right) => (right.run_number - left.run_number) || (right.id - left.id), );
  if (canonical.length === 0 || canonical[0].id !== run.id || canonical[0].run_attempt !== run.run_attempt) { throw new ObservationError('stale_run', 'workflow run is not the latest for this head', { publish: true, targetSha: run.head_sha, }); }
}
function jobTopologySnapshot(jobs) { return stableAssessment(jobs.map((job) => ({ id: job.id ?? null, name: job.name, status: job.status, conclusion: job.conclusion, run_attempt: job.run_attempt, runner_id: job.runner_id ?? null, runner_name: job.runner_name ?? null, labels: Array.isArray(job.labels) ? [...job.labels].sort() : null, })).sort((left, right) => (left.id ?? 0) - (right.id ?? 0))); }
function assertRunPublicationSnapshot(run, result, expectedBinding) { const reboundRun = bindRunPullRequest(run, result.baseSha);
  if ( run.id !== result.runId || run.run_attempt !== result.runAttempt || run.status !== 'completed' || run.conclusion !== result.runConclusion || stableAssessment(reboundRun) !== stableAssessment(expectedBinding) ) { throw new ObservationError('stale_run', 'workflow run attempt or association changed', {publish: true, targetSha: result.headSha}); }
  return reboundRun;
}
function assertJobTopologyUnchanged(jobs, expectedTopology, headSha) { if (jobTopologySnapshot(jobs) !== expectedTopology) { throw new ObservationError('stale_run', 'workflow run job topology changed', {publish: true, targetSha: headSha}); } }
async function assessWorkflowRun({github, context, liveBaseSha}) { const payloadRun = context.payload.workflow_run;
  if (payloadRun?.event !== 'pull_request') { return assessment({kind: 'workflow_run', code: 'ignored_non_pr'}); }
  const response = await github.request( 'GET /repos/{owner}/{repo}/actions/runs/{run_id}', {owner: REPOSITORY.owner, repo: REPOSITORY.repo, run_id: payloadRun.id}, ); const run = response.data;
  if (releaseTargetAssociation(run) !== null) { return assessment({kind: 'workflow_run', code: 'out_of_domain'}); }
  let headSha = assertSha(run.head_sha, 'workflow run head'); let runBinding = null;
  try { runBinding = await assertCanonicalRun(github, context, run, payloadRun, liveBaseSha);
    headSha = runBinding.headSha;
    await assertUniqueCurrentPullMatchesRun( github, REPOSITORY.owner, REPOSITORY.repo, runBinding, );
    const pull = await getPull(github, REPOSITORY.owner, REPOSITORY.repo, runBinding.pullNumber);
    const binding = bindPullToRun(pull, liveBaseSha, runBinding);
    if (!binding.sameRepository || run.head_repository?.id !== REPOSITORY.id || run.head_repository?.full_name !== REPOSITORY.fullName) { return assessment({ kind: 'workflow_run', code: 'fork', state: 'failure', publish: true, targetSha: headSha, pullNumber: runBinding.pullNumber, baseSha: binding.baseSha, headSha, runId: run.id, runAttempt: run.run_attempt, }); }
    await assertLatestRun(github, REPOSITORY.owner, REPOSITORY.repo, run);
    await assertControlsUnchanged( github, REPOSITORY.owner, REPOSITORY.repo, binding.baseSha, headSha, );
    const routes = await classifyPull( github, REPOSITORY.owner, REPOSITORY.repo, binding.baseSha, pull, );
    await assertMergeParents( github, REPOSITORY.owner, REPOSITORY.repo, pull, binding.baseSha, headSha, );
    const jobs = await listAttemptJobs( github, REPOSITORY.owner, REPOSITORY.repo, run.id, run.run_attempt, );
    const result = evaluateJobTopology(run, jobs, routes, pull.draft);
    return assessment({ kind: 'workflow_run', code: result.code, state: result.ok ? 'success' : (result.pending === true ? 'pending' : 'failure'), publish: true, targetSha: headSha, pullNumber: runBinding.pullNumber, baseSha: binding.baseSha, headSha, runId: run.id, runAttempt: run.run_attempt, runConclusion: run.conclusion, routes, jobTopology: jobTopologySnapshot(jobs), metrics: { route_job_concordance: result.routeConcordance, terminal_binding_coverage: true, false_success_publications: result.ok ? 0 : 0, stale_head_publications: 0, }, });
  } catch (error) { if (error instanceof ObservationError) { if (error.code === 'stale_base' || error.code === 'closed_pull' || (error.code === 'stale_head' && !error.publish)) { return assessment({ kind: 'workflow_run', code: error.code, state: 'success', publish: false, targetSha: error.targetSha, pullNumber: runBinding?.pullNumber ?? null, baseSha: runBinding?.baseSha ?? null, headSha, runId: run.id, runAttempt: run.run_attempt, runConclusion: run.conclusion, }); }
      return assessment({ kind: 'workflow_run', code: error.code, state: 'failure', publish: error.publish, targetSha: error.targetSha, pullNumber: runBinding?.pullNumber ?? null, baseSha: runBinding?.baseSha ?? null, headSha, runId: run.id, runAttempt: run.run_attempt, runConclusion: run.conclusion, }); }
    throw error;
  }
}
function publicationFailure(result, code, publish = true) { return { ...result, code, state: 'failure', publish, description: statusDescription(code), metrics: {...result.metrics, false_success_publications: 0}, }; }
async function rebindForPublication({github, result}) { if (!result.publish) { return result; }
  try { if ( typeof result.headSha !== 'string' || !SHA_PATTERN.test(result.headSha) || typeof result.baseSha !== 'string' || !SHA_PATTERN.test(result.baseSha) || result.targetSha !== result.headSha || !Number.isSafeInteger(result.pullNumber) || result.pullNumber <= 0 ) { return publicationFailure(result, 'invalid_binding', false); }
    const headSha = result.headSha; const runBinding = {pullNumber: result.pullNumber, headSha, baseSha: result.baseSha};
    if (result.kind === 'workflow_run') { if (!Number.isSafeInteger(result.runId) || result.runId <= 0 || !Number.isSafeInteger(result.runAttempt) || result.runAttempt <= 0 || typeof result.jobTopology !== 'string') { return publicationFailure(result, 'invalid_binding', false); }
      const {data: run} = await github.request( 'GET /repos/{owner}/{repo}/actions/runs/{run_id}', {owner: REPOSITORY.owner, repo: REPOSITORY.repo, run_id: result.runId}, ); assertRunPublicationSnapshot(run, result, runBinding);
      await assertLatestRun(github, REPOSITORY.owner, REPOSITORY.repo, run); await assertUniqueCurrentPullMatchesRun(github, REPOSITORY.owner, REPOSITORY.repo, runBinding);
      const jobs = await listAttemptJobs(github, REPOSITORY.owner, REPOSITORY.repo, result.runId, result.runAttempt); assertJobTopologyUnchanged(jobs, result.jobTopology, headSha);
    }
    const [branchResponse, pullResponse] = await Promise.all([ github.request('GET /repos/{owner}/{repo}/branches/{branch}', {owner: REPOSITORY.owner, repo: REPOSITORY.repo, branch: 'main'}), github.request('GET /repos/{owner}/{repo}/pulls/{pull_number}', {owner: REPOSITORY.owner, repo: REPOSITORY.repo, pull_number: result.pullNumber}), ]);
    const liveBaseSha = assertSha(branchResponse.data.commit?.sha, 'final live main'); if (liveBaseSha !== result.baseSha) { throw new ObservationError('stale_base', 'live main moved before publication', {publish: true, targetSha: headSha}); } bindPullToRun(pullResponse.data, liveBaseSha, runBinding);
    return result;
  } catch (error) { if (error instanceof ObservationError) { if (error.code === 'closed_pull') { return { ...result, code: 'closed_pull', state: 'success', publish: false, description: statusDescription('closed_pull'), metrics: {...result.metrics, false_success_publications: 0}, }; }
      if (error.code === 'stale_base') { return { ...result, code: 'stale_base', state: 'pending', publish: true, description: statusDescription('stale_base'), metrics: {...result.metrics, false_success_publications: 0}, }; }
      return publicationFailure(result, error.code, true); }
    return publicationFailure(result, 'invalid_binding', true);
  }
}
async function assess({github, context, liveBaseSha}) { assertSha(liveBaseSha, 'live main');
  if (context.eventName === 'pull_request_target') { return assessLifecycle({github, context, liveBaseSha}); }
  if (context.eventName === 'workflow_run') { return assessWorkflowRun({github, context, liveBaseSha}); }
  return assessment({kind: 'unknown', code: 'ignored_event'});
}
module.exports = { CONTROL_PATHS, LEGACY_WORKFLOW, OBSERVATION_CONTEXT, OBSERVER_PATH, REPOSITORY, assess, assertControlsUnchanged, assertJobTopologyUnchanged, assertRunPublicationSnapshot, assertUniqueCurrentPullMatchesRun, bindPull, bindRunPullRequest, evaluateJobTopology, getTreeEntry, jobTopologySnapshot, listAttemptJobs, rebindForPublication, releaseTargetAssociation, relevantLifecycle, stableAssessment, };
