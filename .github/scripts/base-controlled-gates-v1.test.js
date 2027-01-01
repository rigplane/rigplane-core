'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const ROOT = path.resolve(__dirname, '..', '..');
const TARGET_ROOT = process.env.GATE_TARGET_ROOT ? path.resolve(process.env.GATE_TARGET_ROOT) : ROOT;
const routePolicy = require(path.join(ROOT, '.github/scripts/base-gate-policy-v1.js'));
const observer = require(path.join(ROOT, '.github/scripts/quick-v2-metadata-policy-v1.js'));
const readTarget = (relative) => fs.readFileSync(path.join(TARGET_ROOT, relative), 'utf8');

function topologyErrors({quick, review, migration}) {
  const errors = [];
  if (quick.includes('\n  pull_request_target:\n') || !quick.includes('\n  workflow_run:\n') || quick.includes('\n  pull_request:\n')) {
    errors.push('quick observer must use workflow-run events only (pull_request_target is platform-blocked)');
  }
  for (const required of [
    'workflows: ["Tests (quick)"]', 'types: [completed]', 'permissions: {}', 'actions: read',
    'checks: read', 'contents: read', 'pull-requests: read', 'statuses: write',
    'Read-only legacy quick metadata observer', 'Exact-head metadata observation publisher',
    '.github/scripts/quick-v2-metadata-policy-v1.js', 'rebindForPublication',
    "if: (github.event.pull_request.state || 'open') == 'open'",
    "if: always() && needs.observe.result != 'skipped'",
  ]) {
    if (!quick.includes(required)) errors.push(`quick observer is missing ${required}`);
  }
  const statusWrites = quick.match(/statuses: write/gu) ?? [];
  const pins = quick.match(/actions\/github-script@ed597411d8f924073f98dfc5c65a23a2325f34cd/gu) ?? [];
  if (statusWrites.length !== 1 || pins.length !== 2) errors.push('publisher permission or action pin count changed');
  for (const forbidden of [
    'self-hosted, Linux, ARM64, build',
    'self-hosted, Linux, ARM64, gate',
    'actions/checkout',
    'actions/upload-artifact',
    'actions/download-artifact',
    '/logs', '/artifacts', '/caches', 'secrets.', 'github.workflow_sha',
  ]) {
    if (quick.includes(forbidden)) errors.push(`quick observer contains forbidden surface: ${forbidden}`);
  }
  if (review.includes('\n  pull_request_target:\n') || review.includes('\n  pull_request:\n') || !review.includes("context: 'Agent Review Gate v2 observe'")) {
    errors.push('review observation contract changed unexpectedly');
  }
  for (const required of [
    'must never be configured as required checks', 'metadata-only',
    'route_job_concordance', 'terminal_binding_coverage',
    'status POST are not atomic',
    'distinct from GitHub Actions app ID `15368`', '"strict": true',
  ]) {
    if (!migration.includes(required)) errors.push(`migration contract is missing: ${required}`);
  }
  return errors;
}

function sources() { return {quick: readTarget('.github/workflows/quick-v2.yml'), review: readTarget('.github/workflows/agent-review-gate-v2.yml'), migration: readTarget('docs/internals/base-controlled-required-gates.md')}; }
function canonicalPull(number, head, base) { const repo = {id: observer.REPOSITORY.id, full_name: observer.REPOSITORY.fullName}; return {number, state: 'open', base: {ref: 'main', sha: base, repo}, head: {sha: head, repo}}; }
function runPull(number, head, base) {
  const repo = {id: observer.REPOSITORY.id, name: observer.REPOSITORY.repo, url: `https://api.github.com/repos/${observer.REPOSITORY.fullName}`};
  return {id: 9000, run_attempt: 1, head_sha: head, pull_requests: [{number, head: {sha: head, repo}, base: {ref: 'main', sha: base, repo}}]};
}

test('trusted route policy rejects incomplete and injected path metadata', () => {
  const docs = routePolicy.classifyPullFiles([{filename: 'docs/guide.md'}, {filename: 'frontend/README.MD'}, {filename: 'mkdocs.yml'}], 3);
  assert.deepEqual(docs, {core: false, frontend: false, ci: false, docs: true});
  // Machine-readable data files under docs/ are not documentation: they must
  // route to a substantive quick run, never the docs-only path (MOR-2580).
  assert.deepEqual(routePolicy.classifyPullFiles([{filename: 'docs/internals/ui-radio-control-contract.toml'}], 1), {core: true, frontend: false, ci: false, docs: false});
  assert.deepEqual(routePolicy.classifyPullFiles([{filename: 'docs/guide.md'}, {filename: 'docs/validation/templates/x6200.json'}], 2), {core: true, frontend: false, ci: false, docs: false});
  assert.deepEqual(routePolicy.classifyPullFiles([{filename: '.claude/settings.json'}], 1), {core: false, frontend: false, ci: false, docs: true});
  // Test-read Markdown under docs/ is not documentation either: it must
  // route to a substantive quick run, never the docs-only path (MOR-2589).
  assert.deepEqual(routePolicy.classifyPullFiles([{filename: 'docs/PROJECT.md'}], 1), {core: true, frontend: false, ci: false, docs: false});
  assert.deepEqual(routePolicy.classifyPullFiles([{filename: 'docs/guide.md'}, {filename: 'docs/api/web.md'}], 2), {core: true, frontend: false, ci: false, docs: false});
  for (const filename of ['../README.md', 'docs/../src/radio.py']) {
    assert.throws(() => routePolicy.classifyPullFiles([{filename}], 1), undefined, filename);
  }
  for (const filename of ['frontend/README.md\n', 'frontend/README.rst\r\n']) {
    const result = routePolicy.classifyPullFiles([{filename}], 1);
    assert.equal(result.docs, false, filename);
    assert.equal(result.core || result.frontend || result.ci, true, filename);
  }
  assert.throws(() => routePolicy.classifyPullFiles([{filename: 'docs/a.md'}], 2));
  assert.throws(() => routePolicy.classifyPullFiles([{filename: 'docs/a.md'}], 3000));
});

function parseWorkflowJobIf(workflowText, jobName) {
  const jobsMarker = '\njobs:\n';
  const start = workflowText.indexOf(jobsMarker);
  assert.notEqual(start, -1, 'missing jobs: mapping');
  const body = workflowText.slice(start + jobsMarker.length);
  const headers = [...body.matchAll(/^  ([\w-]+):\n/gm)];
  const index = headers.findIndex((match) => match[1] === jobName);
  assert.notEqual(index, -1, `missing job ${jobName}`);
  const jobStart = headers[index].index + headers[index][0].length;
  const jobEnd = index + 1 < headers.length ? headers[index + 1].index : body.length;
  const jobText = body.slice(jobStart, jobEnd);
  const ifMatch = /^    if: (.+)$/m.exec(jobText);
  assert.notEqual(ifMatch, null, `missing if: on job ${jobName}`);
  return ifMatch[1].trim();
}

function evalQuickV2ObserveIf(expression, event) {
  assert.match(
    expression,
    /^\(github\.event\.pull_request\.state \|\| 'open'\) == 'open'$/u,
    'observe if must stay the closed-pull guard predicate',
  );
  const state = event.pull_request?.state;
  return (state ?? 'open') === 'open';
}

function evalQuickV2PublishIf(expression, observeJobResult) {
  assert.match(
    expression,
    /^always\(\) && needs\.observe\.result != 'skipped'$/u,
    'publish if must gate on observe being skipped only',
  );
  return observeJobResult !== 'skipped';
}

function quickV2JobAdmission(workflowText, event, observeJobResult = 'success') {
  const observeIf = parseWorkflowJobIf(workflowText, 'observe');
  const publishIf = parseWorkflowJobIf(workflowText, 'publish');
  const observeAdmitted = evalQuickV2ObserveIf(observeIf, event);
  const observeResult = observeAdmitted ? observeJobResult : 'skipped';
  const publishAdmitted = evalQuickV2PublishIf(publishIf, observeResult);
  return {observeAdmitted, observeResult, publishAdmitted};
}

test('quick v2 topology is light-runner, metadata-only, and separately published', () => {
  assert.deepEqual(topologyErrors(sources()), []);
  assert.equal(observer.LEGACY_WORKFLOW.id, 270532868);
  assert.equal(observer.LEGACY_WORKFLOW.path, '.github/workflows/quick.yml');
  assert.equal(observer.OBSERVATION_CONTEXT, 'quick-v2-observe');
});
test('workflow-run observation admits feature heads targeting main', () => assert.doesNotMatch(sources().quick, /\n  workflow_run:\n(?: {4}.*\n)* {4}branches:/u));

test('quick v2 observation warns and never fails its own run for what it observes', () => {
  const { quick } = sources();
  assert.equal(quick.match(/core\.setFailed\(/gu), null);
  assert.equal(quick.match(/result\.state === 'failure'\) \{ core\.warning\(result\.description\);/gu).length, 2);
});

test('quick v2 job conditions admit workflow runs and publish after observe failure', () => {
  const quick = sources().quick;
  const workflowRun = {
    event_name: 'workflow_run',
    workflow_run: {id: 99, run_attempt: 1, event: 'pull_request'},
  };
  const admitted = quickV2JobAdmission(quick, workflowRun);
  assert.equal(admitted.observeAdmitted, true, 'workflow_run');
  assert.equal(admitted.observeResult, 'success', 'workflow_run');
  assert.equal(admitted.publishAdmitted, true, 'workflow_run');
  const failedObserve = quickV2JobAdmission(quick, workflowRun, 'failure');
  assert.equal(failedObserve.observeAdmitted, true);
  assert.equal(failedObserve.observeResult, 'failure');
  assert.equal(failedObserve.publishAdmitted, true);
  const cancelledObserve = quickV2JobAdmission(quick, workflowRun, 'cancelled');
  assert.equal(cancelledObserve.publishAdmitted, true);
});

test('topology contract catches permission, execution, event, and pin regressions', () => {
  const original = sources();
  const mutations = [
    ['runs-on: [self-hosted, Linux, light]', 'runs-on: [self-hosted, Linux, ARM64, build]'],
    ['permissions: {}', 'permissions:\n  statuses: write'],
    ['actions: read', 'actions: read\n      statuses: write'],
    ['with:\n          script:', 'uses: actions/upload-artifact@v4\n        with:\n          script:'],
    ['ed597411d8f924073f98dfc5c65a23a2325f34cd', 'v8'], ['workflow_run:', 'pull_request:'],
  ];
  for (const [from, to] of mutations) assert.notDeepEqual(topologyErrors({...original, quick: original.quick.replace(from, to)}), []);
});

test('edited lifecycle events are no-ops unless base metadata changed', () => {
  assert.equal(observer.relevantLifecycle({action: 'opened'}), true);
  assert.equal(observer.relevantLifecycle({action: 'converted_to_draft'}), true);
  assert.equal(observer.relevantLifecycle({action: 'edited', changes: {base: {ref: {from: 'release'}}}}), true);
  assert.equal(observer.relevantLifecycle({action: 'edited', changes: {title: {from: 'old'}}}), false);
  assert.equal(observer.relevantLifecycle({action: 'edited', changes: {body: {from: 'old'}}}), false);
});

test('terminal topology refuses skipped success and injected or incomplete jobs', () => {
  const run = {conclusion: 'success', run_attempt: 2};
  const routes = {core: true, frontend: false, ci: false, docs: false};
  const gate = ['self-hosted', 'Linux', 'ARM64', 'gate'];
  const frontendPool = ['self-hosted', 'Linux', 'ARM64', 'build'];
  const pythonPool = ['self-hosted', 'Linux', 'X64', 'build'];
  const light = ['self-hosted', 'Linux', 'light'];
  const ran = (name, labels, runner) => ({name, status: 'completed', conclusion: 'success', run_attempt: 2, runner_name: runner, labels});
  const skipped = (name, labels) => ({name, status: 'completed', conclusion: 'skipped', run_attempt: 2, runner_name: null, labels});
  // MOR-4373: a core-only run. quick-python-tests runs in full on the X64
  // build pool; the frontend tier is job-level skipped, which
  // collapses each matrix to exactly one bare entry named after the job id.
  // MOR-5174: shard 1 also runs once on each interpreter the release
  // validate uses, as two further legs of the same matrix.
  const valid = [
    ran('classify', light, 'mm-light-core-1'),
    skipped('quick-frontend', frontendPool),
    skipped('quick-frontend-e2e', frontendPool),
    ran('quick-python', pythonPool, 'nsu-build-core-1'),
    ...[1, 2, 3, 4, 5, 6].map((index) => ran(`quick-python-tests (${index})`, pythonPool, `nsu-build-core-${index}`)),
    ...['3.12', '3.13'].map((version) => ran(`quick-python-tests (1-py${version})`, pythonPool, `nsu-build-core-py${version}`)),
    ran('quick', light, 'mm-light-core-1'),
  ];
  const ok = {ok: true, code: 'terminal_match', routeConcordance: true};
  assert.deepEqual(observer.evaluateJobTopology(run, valid, routes, false), ok);
  const upload = {...ran('shadow-mapped-upload', light, 'mm-light-core-2'), conclusion: 'failure'};
  assert.deepEqual(observer.evaluateJobTopology(run, [...valid, upload], routes, false), ok);
  assert.equal(observer.evaluateJobTopology(run, [...valid, upload, upload], routes, false).code, 'route_mismatch');
  // A frontend run selects quick-frontend AND its e2e matrix in full
  // (MOR-4685: the journey leg is itself seven --shard legs; plus the
  // ui-i18n and ui-guards legs off the ARM64 lane).
  const both = structuredClone(valid);
  both[1] = ran('quick-frontend', frontendPool, 'mini-server-build-core-1');
  // The visual leg runs on the ARM64 queue-arm64 lane (2026-11-25).
  const visualPool = ['self-hosted', 'Linux', 'ARM64', 'queue-arm64'];
  both[2] = ran('quick-frontend-e2e (visual)', visualPool, 'mini-server-queue-core-1');
  both.splice(3, 0,
    ran('quick-frontend-e2e (ui-i18n)', frontendPool, 'mini-server-build-core-10'),
    ran('quick-frontend-e2e (ui-guards)', frontendPool, 'mini-server-build-core-11'),
    ran('quick-frontend-e2e (journey-1)', frontendPool, 'mini-server-build-core-3'),
    ran('quick-frontend-e2e (journey-2)', frontendPool, 'mini-server-build-core-4'),
    ran('quick-frontend-e2e (journey-3)', frontendPool, 'mini-server-build-core-5'),
    ran('quick-frontend-e2e (journey-4)', frontendPool, 'mini-server-build-core-6'),
    ran('quick-frontend-e2e (journey-5)', frontendPool, 'mini-server-build-core-7'),
    ran('quick-frontend-e2e (journey-6)', frontendPool, 'mini-server-build-core-8'),
    ran('quick-frontend-e2e (journey-7)', frontendPool, 'mini-server-build-core-9'));
  assert.deepEqual(observer.evaluateJobTopology(run, both, {...routes, frontend: true}, false), ok);
  const lowercase = structuredClone(both);
  for (const job of lowercase) job.labels = job.labels.map((label) => label.toLowerCase());
  assert.deepEqual(observer.evaluateJobTopology(run, lowercase, {...routes, frontend: true}, false), ok);
  const lowercaseSwapped = structuredClone(lowercase);
  lowercaseSwapped[1].labels = pythonPool.map((label) => label.toLowerCase());
  assert.equal(observer.evaluateJobTopology(run, lowercaseSwapped, {...routes, frontend: true}, false).code, 'route_mismatch');
  const lowercaseGate = structuredClone(valid);
  lowercaseGate[3].labels = gate.map((label) => label.toLowerCase());
  assert.equal(observer.evaluateJobTopology(run, lowercaseGate, routes, false).code, 'route_mismatch');
  const lowercasePythonSwapped = structuredClone(valid);
  lowercasePythonSwapped[3].labels = frontendPool.map((label) => label.toLowerCase());
  assert.equal(observer.evaluateJobTopology(run, lowercasePythonSwapped, routes, false).code, 'route_mismatch');
  // The old ARM64 build request on the visual leg is now a route mismatch.
  const visualOnBuild = structuredClone(both); visualOnBuild[2].labels = frontendPool;
  assert.equal(observer.evaluateJobTopology(run, visualOnBuild, {...routes, frontend: true}, false).code, 'route_mismatch');
  const lightClassify = structuredClone(valid); lightClassify[0].labels = light; lightClassify[0].runner_name = 'mm-light-core-2';
  assert.deepEqual(observer.evaluateJobTopology(run, lightClassify, routes, false), ok);
  for (const labels of [light, [...light, 'ARM64'], [...light, 'X64']]) {
    const lightPools = structuredClone(valid);
    lightPools[0].labels = labels;
    lightPools[lightPools.length - 1].labels = labels;
    assert.deepEqual(observer.evaluateJobTopology(run, lightPools, routes, false), ok);
  }
  const skippedAggregator = structuredClone(valid); skippedAggregator[skippedAggregator.length - 1].conclusion = 'skipped'; skippedAggregator[skippedAggregator.length - 1].runner_name = null;
  assert.equal(observer.evaluateJobTopology(run, skippedAggregator, routes, false).code, 'skipped_substantive');
  // An unknown root selects neither half nor tier: the skipped-shape legacy
  // run (every matrix collapsed to its bare entry) is still a match.
  const noWork = [
    ran('classify', light, 'mm-light-core-1'),
    skipped('quick-frontend', frontendPool),
    skipped('quick-frontend-e2e', frontendPool),
    skipped('quick-python', pythonPool),
    skipped('quick-python-tests', pythonPool),
    ran('quick', light, 'mm-light-core-1'),
  ];
  assert.deepEqual(observer.evaluateJobTopology(run, noWork, {core: false, frontend: false, ci: false, docs: false}, false), ok);
  // The ci-only route runs quick-python's control tests but not the sharded
  // suite: quick-python-tests is selected by the core route alone (MOR-4373).
  const ciOnly = structuredClone(noWork);
  ciOnly[3] = ran('quick-python', pythonPool, 'nsu-build-core-1');
  assert.deepEqual(observer.evaluateJobTopology(run, ciOnly, {core: false, frontend: false, ci: true, docs: false}, false), ok);
  assert.equal(observer.evaluateJobTopology(run, valid, {...routes, frontend: true}, false).code, 'skipped_substantive');
  // A required tier collapsing to its bare skipped entry while quick
  // succeeded is skipped-substantive. Only the frontend tier is pinned by a
  // base route (frontend ⟹ classifier frontend): the python suite tier is
  // selected by the classifier's core route, which the base policy cannot
  // express (its core route also covers unknown roots that select no tier),
  // so a base core route accepts the python tier in either shape — the
  // aggregator's own check_half is what fails a skipped selected tier.
  const e2eSkipped = structuredClone(both).filter((job) => !job.name.startsWith('quick-frontend-e2e ('));
  e2eSkipped.splice(2, 0, skipped('quick-frontend-e2e', frontendPool));
  assert.equal(observer.evaluateJobTopology(run, e2eSkipped, {...routes, frontend: true}, false).code, 'skipped_substantive');
  const frontendSkipped = structuredClone(both); frontendSkipped[1] = skipped('quick-frontend', frontendPool);
  assert.equal(observer.evaluateJobTopology(run, frontendSkipped, {...routes, frontend: true}, false).code, 'skipped_substantive');
  // A base core route covers unknown roots whose legacy run legitimately
  // skips the python suite tier, so the tier in its skipped shape stays a
  // terminal match there (same leniency quick-python always had on core).
  const pythonTestsSkipped = structuredClone(valid).filter((job) => !job.name.startsWith('quick-python-tests ('));
  pythonTestsSkipped.splice(4, 0, skipped('quick-python-tests', pythonPool));
  assert.equal(observer.evaluateJobTopology(run, pythonTestsSkipped, routes, false).code, 'terminal_match');
  const hostedWorker = structuredClone(valid); hostedWorker[3].labels = ['ubuntu-latest'];
  assert.equal(observer.evaluateJobTopology(run, hostedWorker, routes, false).code, 'route_mismatch');
  // MOR-4214: the halves and their tiers belong on their build pools; the
  // 2 GiB gate pool or a swapped architecture is a routing mismatch.
  const gatePython = structuredClone(valid); gatePython[3].labels = gate; gatePython[3].runner_name = 'mm-gate-core-1';
  assert.equal(observer.evaluateJobTopology(run, gatePython, routes, false).code, 'route_mismatch');
  const swapped = structuredClone(both); swapped[1].labels = pythonPool;
  assert.equal(observer.evaluateJobTopology(run, swapped, {...routes, frontend: true}, false).code, 'route_mismatch');
  const buildAggregator = structuredClone(valid); buildAggregator[buildAggregator.length - 1].labels = ['self-hosted', 'Linux', 'ARM64', 'build'];
  assert.equal(observer.evaluateJobTopology(run, buildAggregator, routes, false).code, 'route_mismatch');
  assert.equal(observer.evaluateJobTopology(run, valid.filter((job) => job.name !== 'quick-frontend'), routes, false).code, 'route_mismatch');
  assert.equal(observer.evaluateJobTopology(run, [...valid, {...valid[3], name: 'quick-shadow'}], routes, false).code, 'route_mismatch');
  // MOR-4373 shard-tier failure shapes: a missing leg, a duplicated leg, a
  // leg on the wrong pool, and the bare entry present alongside its legs
  // (a shape GitHub never produces) are all topology failures.
  const missingLeg = valid.filter((job) => job.name !== 'quick-python-tests (3)');
  assert.equal(observer.evaluateJobTopology(run, missingLeg, routes, false).code, 'route_mismatch');
  // MOR-5174: a release-interpreter leg missing from the python tier is
  // exactly as incomplete as a missing plain shard, and a failed one is a
  // terminal failure like any other leg. Only the leg fails: the run and the
  // aggregator stay successful, so the verdict has to come from the
  // observer's own worker check rather than from `run.conclusion`.
  const missingReleasePythonLeg = valid.filter((job) => job.name !== 'quick-python-tests (1-py3.13)');
  assert.equal(observer.evaluateJobTopology(run, missingReleasePythonLeg, routes, false).code, 'route_mismatch');
  const failedReleasePythonLeg = structuredClone(valid);
  failedReleasePythonLeg.find((job) => job.name === 'quick-python-tests (1-py3.13)').conclusion = 'failure';
  assert.equal(observer.evaluateJobTopology(run, failedReleasePythonLeg, routes, false).code, 'terminal_failure');
  // MOR-4685: the journey tier is seven shard legs, so a frontend run
  // missing ONE journey shard is exactly as incomplete as a missing python
  // shard leg.
  const missingJourneyShard = both.filter((job) => job.name !== 'quick-frontend-e2e (journey-2)');
  assert.equal(observer.evaluateJobTopology(run, missingJourneyShard, {...routes, frontend: true}, false).code, 'route_mismatch');
  const duplicateLeg = [...valid, valid.find((job) => job.name === 'quick-python-tests (2)')];
  assert.equal(observer.evaluateJobTopology(run, duplicateLeg, routes, false).code, 'route_mismatch');
  const wrongPoolLeg = structuredClone(valid); wrongPoolLeg[4].labels = frontendPool; wrongPoolLeg[4].runner_name = 'mini-server-build-core-1';
  assert.equal(observer.evaluateJobTopology(run, wrongPoolLeg, routes, false).code, 'route_mismatch');
  const gateLeg = structuredClone(valid); gateLeg[4].labels = gate; gateLeg[4].runner_name = 'mm-gate-core-1';
  assert.equal(observer.evaluateJobTopology(run, gateLeg, routes, false).code, 'route_mismatch');
  const bareAmongLegs = [...valid, skipped('quick-python-tests', pythonPool)];
  assert.equal(observer.evaluateJobTopology(run, bareAmongLegs, routes, false).code, 'route_mismatch');
  // The same isolation for a plain shard and for a half: the run and the
  // aggregator stay successful and only the worker fails.
  const failedLeg = structuredClone(valid); failedLeg[5].conclusion = 'failure';
  assert.equal(observer.evaluateJobTopology(run, failedLeg, routes, false).code, 'terminal_failure');
  assert.equal(observer.evaluateJobTopology({...run, conclusion: 'cancelled'}, valid, routes, false).code, 'terminal_failure');
  const failedWorker = structuredClone(valid); failedWorker[3].conclusion = 'failure';
  assert.equal(observer.evaluateJobTopology(run, failedWorker, routes, false).code, 'terminal_failure');
  assert.equal(observer.evaluateJobTopology(run, valid, {...routes, docs: true}, false).code, 'route_mismatch');
});

test('draft legacy quick (classify only, everything else skipped) is observed as pending, not skipped-substantive', () => {
  // Runs 43615827602 / 43617025915: draft PRs #4583 / #4584 failed the observer with skipped_substantive.
  const run = {conclusion: 'success', run_attempt: 1};
  const routes = {core: true, frontend: true, ci: false, docs: false};
  const light = ['self-hosted', 'Linux', 'light'];
  const frontendPool = ['self-hosted', 'Linux', 'ARM64', 'build'];
  const pythonPool = ['self-hosted', 'Linux', 'X64', 'build'];
  const skipped = (name, labels) => ({name, status: 'completed', conclusion: 'skipped', run_attempt: 1, runner_name: null, labels});
  const draftJobs = [
    {name: 'classify', status: 'completed', conclusion: 'success', run_attempt: 1, runner_name: 'mm-light-core-1', labels: light},
    skipped('quick-frontend', frontendPool),
    skipped('quick-frontend-e2e', frontendPool),
    skipped('quick-python', pythonPool),
    skipped('quick-python-tests', pythonPool),
    skipped('quick', light),
  ];
  const upload = {...draftJobs[0], name: 'shadow-mapped-upload'};
  assert.deepEqual(observer.evaluateJobTopology(run, [...draftJobs, upload], routes, true), {ok: false, pending: true, code: 'draft', routeConcordance: false});
  // The same shape on a ready pull request is still a skipped-substantive failure.
  assert.equal(observer.evaluateJobTopology(run, draftJobs, routes, false).code, 'skipped_substantive');
  // A draft run that did not succeed, or whose classify did not succeed, is not the draft shape.
  assert.notEqual(observer.evaluateJobTopology({...run, conclusion: 'failure'}, draftJobs, routes, true).code, 'draft');
  const badClassify = structuredClone(draftJobs); badClassify[0].conclusion = 'failure';
  assert.notEqual(observer.evaluateJobTopology(run, badClassify, routes, true).code, 'draft');
  // A draft run with any worker that actually ran is not the draft shape either.
  const ranWorker = structuredClone(draftJobs); ranWorker[3] = {...ranWorker[3], conclusion: 'success', runner_name: 'nsu-build-core-1'};
  assert.notEqual(observer.evaluateJobTopology(run, ranWorker, routes, true).code, 'draft');
});

test('a run whose own pull request closed (merged) before publication skips green without posting', async () => {
  // Run 43612813657: #4582 merged by the queue between the producer and the publisher -> ambiguous_pull failure.
  const base = 'b'.repeat(40); const head = 'a'.repeat(40);
  const binding = {pullNumber: 41, headSha: head, baseSha: base};
  const closed = {...canonicalPull(41, head, base), state: 'closed'};
  await assert.rejects(
    observer.assertUniqueCurrentPullMatchesRun({paginate: async () => [closed]}, observer.REPOSITORY.owner, observer.REPOSITORY.repo, binding),
    (error) => error.code === 'closed_pull' && error.publish === false,
  );
  // A closed pull request with another number does not excuse a missing open one.
  await assert.rejects(
    observer.assertUniqueCurrentPullMatchesRun({paginate: async () => [{...closed, number: 42}]}, observer.REPOSITORY.owner, observer.REPOSITORY.repo, binding),
    (error) => error.code === 'ambiguous_pull' && error.publish === true,
  );
  assert.throws(() => observer.bindPull(closed, base, head), (error) => error.code === 'closed_pull' && error.publish === false);
  // A closed pull request against another branch still fails closed.
  assert.throws(() => observer.bindPull({...closed, base: {...closed.base, ref: 'release'}}, base, head), (error) => error.code === 'invalid_binding');
  const result = {kind: 'lifecycle', code: 'admitted', state: 'pending', publish: true, targetSha: head, pullNumber: 41, baseSha: base, headSha: head, runId: null, runAttempt: null, jobTopology: null, metrics: {false_success_publications: 0}};
  const github = {request: async (route) => {
    if (route.startsWith('POST ')) throw new Error('must not post');
    if (route.includes('/branches/')) return {data: {commit: {sha: base}}};
    if (route.includes('/pulls/')) return {data: closed};
    throw new Error(`unexpected route ${route}`);
  }};
  const rebound = await observer.rebindForPublication({github, result});
  assert.deepEqual([rebound.code, rebound.state, rebound.publish], ['closed_pull', 'success', false]);
});

test('legacy attempt jobs consume the normalized pagination shape', async () => {
  const light = ['self-hosted', 'Linux', 'light'];
  const classify = {name: 'classify', status: 'completed', conclusion: 'success', run_attempt: 1, runner_name: 'mm-light-core-1', labels: light};
  const quick = {name: 'quick', status: 'completed', conclusion: 'success', run_attempt: 1, runner_name: 'mm-light-core-1', labels: light};
  // Pinned actions/github-script paginate.iterator normalizes the list-jobs
  // response: the page data is the jobs array itself, not an object with a
  // `jobs` key (MOR-2434).
  const page = (jobs, total_count) => ({data: Object.assign([...jobs], {total_count})});
  const github = {paginate: {iterator: async function* () {
    yield page([classify], 2);
    yield page([quick], 2);
  }}};
  const jobs = await observer.listAttemptJobs(github, observer.REPOSITORY.owner, observer.REPOSITORY.repo, 9000, 1);
  assert.deepEqual(jobs, [classify, quick]);
  const incomplete = {paginate: {iterator: async function* () { yield page([classify], 2); }}};
  await assert.rejects(observer.listAttemptJobs(incomplete, observer.REPOSITORY.owner, observer.REPOSITORY.repo, 9000, 1), /topology is incomplete/u);
  const wrapped = {paginate: {iterator: async function* () { yield {data: {total_count: 2, jobs: [classify, quick]}}; }}};
  await assert.rejects(observer.listAttemptJobs(wrapped, observer.REPOSITORY.owner, observer.REPOSITORY.repo, 9000, 1), /job metadata is invalid/u);
});

test('exact pull binding rejects stale base/head and identifies forks', () => {
  const base = 'b'.repeat(40); const head = 'a'.repeat(40); const pull = canonicalPull(41, head, base);
  assert.deepEqual(observer.bindPull(pull, base, head), {headSha: head, baseSha: base, sameRepository: true});
  assert.throws(() => observer.bindPull(pull, 'c'.repeat(40), head), /live main/u);
  assert.throws(() => observer.bindPull(pull, base, 'd'.repeat(40)), /no longer current/u);
  pull.head.repo = {id: 99, full_name: 'outside/fork'};
  assert.equal(observer.bindPull(pull, base, head).sameRepository, false);
});

test('legacy run tuple rejects stale base and same-head different-PR reuse', async () => {
  const base = 'b'.repeat(40); const head = 'a'.repeat(40);
  const binding = observer.bindRunPullRequest(runPull(41, head, base), base);
  assert.deepEqual(binding, {pullNumber: 41, headSha: head, baseSha: base});
  assert.throws(() => observer.bindRunPullRequest(runPull(41, head, base), 'c'.repeat(40)), /recorded base is not live main/u);
  for (const pullRequests of [[], [runPull(41, head, base).pull_requests[0], runPull(42, head, base).pull_requests[0]]]) {
    const run = runPull(41, head, base); run.pull_requests = pullRequests;
    assert.throws(() => observer.bindRunPullRequest(run, base), /exactly one pull request association/u);
  }
  const github = {paginate: async () => [canonicalPull(42, head, base)]};
  await assert.rejects(observer.assertUniqueCurrentPullMatchesRun(github, observer.REPOSITORY.owner, observer.REPOSITORY.repo, binding), /does not match the run association/u);
});

test('final publication snapshot rejects changed attempt and job topology', () => {
  const base = 'b'.repeat(40); const head = 'a'.repeat(40);
  const run = {...runPull(41, head, base), status: 'completed', conclusion: 'success'};
  const result = {runId: run.id, runAttempt: run.run_attempt, runConclusion: run.conclusion, baseSha: base, headSha: head};
  const binding = {pullNumber: 41, headSha: head, baseSha: base};
  assert.deepEqual(observer.assertRunPublicationSnapshot(run, result, binding), binding);
  assert.throws(() => observer.assertRunPublicationSnapshot({...run, run_attempt: 2}, result, binding), /attempt or association changed/u);
  const jobs = [{id: 1, name: 'quick', status: 'completed', conclusion: 'success', run_attempt: 1, runner_id: 2, runner_name: 'runner', labels: ['build', 'linux', 'self-hosted']}];
  const topology = observer.jobTopologySnapshot(jobs);
  assert.doesNotThrow(() => observer.assertJobTopologyUnchanged(jobs, topology, head));
  assert.throws(() => observer.assertJobTopologyUnchanged([{...jobs[0], conclusion: 'failure'}], topology, head), /job topology changed/u);
});

test('final publication rebind turns head movement into failure and base movement into a pending publication', async () => {
  const base = 'b'.repeat(40); const head = 'a'.repeat(40);
  const result = {kind: 'lifecycle', code: 'admitted', state: 'pending', publish: true, targetSha: head, pullNumber: 41, baseSha: base, headSha: head, runId: null, runAttempt: null, jobTopology: null, metrics: {false_success_publications: 0}};
  const githubFor = (pull, liveMain) => ({request: async (route) => {
    if (route.includes('/branches/')) return {data: {commit: {sha: liveMain}}};
    if (route.includes('/pulls/')) return {data: pull};
    throw new Error(`unexpected route ${route}`);
  }});
  // The earlier published observation rebinds cleanly while the base is current.
  const sameBase = await observer.rebindForPublication({github: githubFor(canonicalPull(41, head, base), base), result});
  assert.deepEqual([sameBase.code, sameBase.state, sameBase.publish, sameBase.targetSha], ['admitted', 'pending', true, head]);
  const movedHead = await observer.rebindForPublication({github: githubFor(canonicalPull(41, 'd'.repeat(40), base), base), result});
  assert.deepEqual([movedHead.code, movedHead.state, movedHead.targetSha], ['stale_head', 'failure', head]);
  // After the base moves, the same head republishes as pending (non-success)
  // instead of leaving the earlier observation in place, while the job stays green.
  const movedBase = await observer.rebindForPublication({github: githubFor(canonicalPull(41, head, 'c'.repeat(40)), 'c'.repeat(40)), result});
  assert.deepEqual([movedBase.code, movedBase.state, movedBase.publish, movedBase.targetSha], ['stale_base', 'pending', true, head]);
});

test('stale base republishes the lifecycle observation as pending for the bound head', async () => {
  const base = 'b'.repeat(40); const head = 'a'.repeat(40); const live = 'c'.repeat(40);
  const pull = canonicalPull(41, head, base);
  const github = {request: async (route) => {
    if (route.includes('/pulls/')) return {data: pull};
    throw new Error(`unexpected route ${route}`);
  }};
  const context = {eventName: 'pull_request_target', repo: {owner: observer.REPOSITORY.owner, repo: observer.REPOSITORY.repo}, payload: {action: 'synchronize', repository: {id: observer.REPOSITORY.id, full_name: observer.REPOSITORY.fullName}, pull_request: {number: 41}}};
  // The same head and base bind cleanly while the base is current, so an
  // earlier observation could have published success for this head.
  assert.deepEqual(observer.bindPull(pull, base, head), {headSha: head, baseSha: base, sameRepository: true});
  // After the base moves, the bound head republishes as pending (non-success)
  // instead of leaving the earlier success in place, while the job stays green.
  const result = await observer.assess({github, context, liveBaseSha: live});
  assert.deepEqual([result.kind, result.code, result.state, result.publish, result.targetSha], ['lifecycle', 'stale_base', 'pending', true, head]);
});

test('stale base republishes the workflow-run observation as pending for the bound head', async () => {
  const base = 'b'.repeat(40); const head = 'a'.repeat(40); const live = 'c'.repeat(40);
  const run = {...runPull(41, head, base), id: 9001, event: 'pull_request', status: 'completed', conclusion: 'success', workflow_id: observer.LEGACY_WORKFLOW.id, path: observer.LEGACY_WORKFLOW.path, name: observer.LEGACY_WORKFLOW.name, repository: {id: observer.REPOSITORY.id, full_name: observer.REPOSITORY.fullName}, head_repository: {id: observer.REPOSITORY.id, full_name: observer.REPOSITORY.fullName}, check_suite_id: 7};
  const github = {request: async (route) => {
    if (route.includes('/actions/runs/')) return {data: run};
    throw new Error(`unexpected route ${route}`);
  }};
  const context = {eventName: 'workflow_run', repo: {owner: observer.REPOSITORY.owner, repo: observer.REPOSITORY.repo}, payload: {workflow_run: {event: 'pull_request', id: 9001, run_attempt: 1}}};
  // The same run binds cleanly while the base is current, so an earlier
  // observation could have published success for this head.
  assert.deepEqual(observer.bindRunPullRequest(run, base), {pullNumber: 41, headSha: head, baseSha: base});
  // After the base moves, the workflow-run leg skips: it publishes nothing for
  // a head it did not evaluate, and both jobs stay green (MOR-3875).
  const result = await observer.assess({github, context, liveBaseSha: live});
  assert.deepEqual([result.kind, result.code, result.state, result.publish, result.targetSha], ['workflow_run', 'stale_base', 'success', false, head]);
});

test('stale workflow-run base skips publication end to end without posting a status', async () => {
  const base = 'b'.repeat(40); const head = 'a'.repeat(40); const live = 'c'.repeat(40);
  const run = {...runPull(41, head, base), id: 9001, event: 'pull_request', status: 'completed', conclusion: 'success', workflow_id: observer.LEGACY_WORKFLOW.id, path: observer.LEGACY_WORKFLOW.path, name: observer.LEGACY_WORKFLOW.name, repository: {id: observer.REPOSITORY.id, full_name: observer.REPOSITORY.fullName}, head_repository: {id: observer.REPOSITORY.id, full_name: observer.REPOSITORY.fullName}, check_suite_id: 7};
  const posted = [];
  const github = {request: async (route) => {
    if (route.startsWith('POST ')) { posted.push(route); return {data: {}}; }
    if (route.includes('/actions/runs/')) return {data: run};
    throw new Error(`unexpected route ${route}`);
  }};
  const context = {eventName: 'workflow_run', repo: {owner: observer.REPOSITORY.owner, repo: observer.REPOSITORY.repo}, payload: {workflow_run: {event: 'pull_request', id: 9001, run_attempt: 1}}};
  // Same sequence as the quick-v2.yml publish job: assess, rebind, then post
  // only when the assessment says to publish.
  let result = await observer.assess({github, context, liveBaseSha: live});
  assert.deepEqual([result.kind, result.code, result.state, result.publish], ['workflow_run', 'stale_base', 'success', false]);
  result = await observer.rebindForPublication({github, result});
  assert.deepEqual([result.code, result.state, result.publish], ['stale_base', 'success', false]);
  if (result.publish) {
    await github.request('POST /repos/{owner}/{repo}/statuses/{sha}', {});
  }
  assert.deepEqual(posted, []);
});

test('superseded cancelled workflow run skips green without posting a status', async () => {
  // GitHub reports the PR's current head in run.pull_requests, so a quick run
  // cancelled by a newer push no longer matches its association (run 41694954134).
  const base = 'b'.repeat(40); const oldHead = 'a'.repeat(40); const newHead = 'e'.repeat(40);
  const run = {...runPull(41, newHead, base), head_sha: oldHead, id: 9001, event: 'pull_request', status: 'completed', conclusion: 'cancelled', workflow_id: observer.LEGACY_WORKFLOW.id, path: observer.LEGACY_WORKFLOW.path, name: observer.LEGACY_WORKFLOW.name, repository: {id: observer.REPOSITORY.id, full_name: observer.REPOSITORY.fullName}, head_repository: {id: observer.REPOSITORY.id, full_name: observer.REPOSITORY.fullName}, check_suite_id: 7};
  assert.throws(() => observer.bindRunPullRequest(run, base), /superseded pull request head/u);
  const posted = [];
  const github = {request: async (route) => {
    if (route.startsWith('POST ')) { posted.push(route); return {data: {}}; }
    if (route.includes('/actions/runs/')) return {data: run};
    throw new Error(`unexpected route ${route}`);
  }};
  const context = {eventName: 'workflow_run', repo: {owner: observer.REPOSITORY.owner, repo: observer.REPOSITORY.repo}, payload: {workflow_run: {event: 'pull_request', id: 9001, run_attempt: 1}}};
  let result = await observer.assess({github, context, liveBaseSha: base});
  assert.deepEqual([result.kind, result.code, result.state, result.publish, result.targetSha], ['workflow_run', 'stale_head', 'success', false, oldHead]);
  result = await observer.rebindForPublication({github, result});
  assert.deepEqual([result.code, result.state, result.publish], ['stale_head', 'success', false]);
  if (result.publish) {
    await github.request('POST /repos/{owner}/{repo}/statuses/{sha}', {});
  }
  assert.deepEqual(posted, []);
});

test('superseded head with a non-canonical association still fails closed without posting', async () => {
  // The stale_head skip applies only after PR number, base ref and both repository identities are canonical.
  const base = 'b'.repeat(40); const oldHead = 'a'.repeat(40); const newHead = 'e'.repeat(40);
  const foreign = {id: 1, name: 'rigplane-core', url: 'https://api.github.com/repos/attacker/rigplane-core'};
  const variants = {
    wrongBaseRef: (pr) => { pr.base = {...pr.base, ref: 'release'}; },
    foreignHeadRepo: (pr) => { pr.head = {...pr.head, repo: foreign}; },
    foreignBaseRepo: (pr) => { pr.base = {...pr.base, repo: foreign}; },
    badPullNumber: (pr) => { pr.number = 0; },
  };
  for (const [name, mutate] of Object.entries(variants)) {
    const run = {...runPull(41, newHead, base), head_sha: oldHead, id: 9001, event: 'pull_request', status: 'completed', conclusion: 'cancelled', workflow_id: observer.LEGACY_WORKFLOW.id, path: observer.LEGACY_WORKFLOW.path, name: observer.LEGACY_WORKFLOW.name, repository: {id: observer.REPOSITORY.id, full_name: observer.REPOSITORY.fullName}, head_repository: {id: observer.REPOSITORY.id, full_name: observer.REPOSITORY.fullName}, check_suite_id: 7};
    run.pull_requests = [structuredClone(run.pull_requests[0])];
    mutate(run.pull_requests[0]);
    assert.throws(() => observer.bindRunPullRequest(run, base), (error) => error.code === 'invalid_binding' && error.publish === false, name);
    const posted = [];
    const github = {request: async (route) => {
      if (route.startsWith('POST ')) { posted.push(route); return {data: {}}; }
      if (route.includes('/actions/runs/')) return {data: run};
      throw new Error(`unexpected route ${route}`);
    }};
    const context = {eventName: 'workflow_run', repo: {owner: observer.REPOSITORY.owner, repo: observer.REPOSITORY.repo}, payload: {workflow_run: {event: 'pull_request', id: 9001, run_attempt: 1}}};
    const result = await observer.assess({github, context, liveBaseSha: base});
    assert.deepEqual([result.code, result.state, result.publish], ['invalid_binding', 'failure', false], name);
    assert.deepEqual(posted, [], name);
  }
});

test('stale live pull base on the workflow-run path also skips without posting', async () => {
  const head = 'a'.repeat(40); const live = 'c'.repeat(40); const moved = 'd'.repeat(40);
  const run = {...runPull(41, head, live), id: 9001, event: 'pull_request', status: 'completed', conclusion: 'success', workflow_id: observer.LEGACY_WORKFLOW.id, path: observer.LEGACY_WORKFLOW.path, name: observer.LEGACY_WORKFLOW.name, repository: {id: observer.REPOSITORY.id, full_name: observer.REPOSITORY.fullName}, head_repository: {id: observer.REPOSITORY.id, full_name: observer.REPOSITORY.fullName}, check_suite_id: 7};
  const posted = [];
  const github = {
    paginate: async (route) => {
      if (route.includes('/commits/')) return [canonicalPull(41, head, live)];
      throw new Error(`unexpected page ${route}`);
    },
    request: async (route) => {
      if (route.startsWith('POST ')) { posted.push(route); return {data: {}}; }
      if (route.includes('/actions/runs/')) return {data: run};
      if (route.includes('/actions/workflows/')) return {data: {id: observer.LEGACY_WORKFLOW.id, path: observer.LEGACY_WORKFLOW.path, name: observer.LEGACY_WORKFLOW.name, state: 'active'}};
      if (route.includes('/check-suites/')) return {data: {head_sha: head, app: {id: 15368}}};
      if (route.includes('/pulls/')) return {data: canonicalPull(41, head, moved)};
      throw new Error(`unexpected route ${route}`);
    },
  };
  const context = {eventName: 'workflow_run', repo: {owner: observer.REPOSITORY.owner, repo: observer.REPOSITORY.repo}, payload: {workflow_run: {event: 'pull_request', id: 9001, run_attempt: 1}}};
  // The run recorded the live base, but the live pull has since moved to
  // another base: the head was not evaluated against anything current.
  let result = await observer.assess({github, context, liveBaseSha: live});
  assert.deepEqual([result.kind, result.code, result.state, result.publish, result.targetSha], ['workflow_run', 'stale_base', 'success', false, head]);
  result = await observer.rebindForPublication({github, result});
  assert.deepEqual([result.code, result.state, result.publish], ['stale_base', 'success', false]);
  if (result.publish) {
    await github.request('POST /repos/{owner}/{repo}/statuses/{sha}', {});
  }
  assert.deepEqual(posted, []);
});

test('release-target legacy quick completion skips green without posting a status', async () => {
  // MOR-4647: release branches carry quick.yml with branches [main,
  // 'release/**'] (MOR-4214), so a completed release-target run fires the
  // observer. The domain is live main by design: it skips green and publishes
  // nothing, instead of failing both jobs as invalid_binding.
  const base = 'b'.repeat(40); const head = 'a'.repeat(40);
  const run = {...runPull(41, head, base), id: 9001, event: 'pull_request', status: 'completed', conclusion: 'success', workflow_id: observer.LEGACY_WORKFLOW.id, path: observer.LEGACY_WORKFLOW.path, name: observer.LEGACY_WORKFLOW.name, repository: {id: observer.REPOSITORY.id, full_name: observer.REPOSITORY.fullName}, head_repository: {id: observer.REPOSITORY.id, full_name: observer.REPOSITORY.fullName}, check_suite_id: 7};
  run.pull_requests = [{...run.pull_requests[0], base: {...run.pull_requests[0].base, ref: 'release/3.3.x'}}];
  assert.notEqual(observer.releaseTargetAssociation(run), null);
  assert.equal(observer.releaseTargetAssociation(runPull(41, head, base)), null);
  // The main-only binding itself stays strict: a direct bind of the release
  // association still fails closed without publication.
  assert.throws(() => observer.bindRunPullRequest(run, base), (error) => error.code === 'invalid_binding' && error.publish === false);
  const posted = [];
  const github = {request: async (route) => {
    if (route.startsWith('POST ')) { posted.push(route); return {data: {}}; }
    if (route.includes('/actions/runs/')) return {data: run};
    throw new Error(`unexpected route ${route}`);
  }};
  const context = {eventName: 'workflow_run', repo: {owner: observer.REPOSITORY.owner, repo: observer.REPOSITORY.repo}, payload: {workflow_run: {event: 'pull_request', id: 9001, run_attempt: 1}}};
  // Same sequence as the quick-v2.yml publish job: assess, rebind, then post
  // only when the assessment says to publish. The fake answers only the run
  // fetch: the skip must need no further API reads.
  let result = await observer.assess({github, context, liveBaseSha: base});
  assert.deepEqual([result.kind, result.code, result.publish], ['workflow_run', 'out_of_domain', false]);
  assert.notEqual(result.state, 'failure');
  result = await observer.rebindForPublication({github, result});
  assert.deepEqual([result.code, result.publish], ['out_of_domain', false]);
  assert.notEqual(result.state, 'failure');
  if (result.publish) {
    await github.request('POST /repos/{owner}/{repo}/statuses/{sha}', {});
  }
  assert.deepEqual(posted, []);
});

test('quick v2 reports no hard-coded self-hosted minutes', async () => {
  const policySource = fs.readFileSync(path.join(ROOT, '.github/scripts/quick-v2-metadata-policy-v1.js'), 'utf8');
  assert.doesNotMatch(policySource, /v2_self_hosted_minutes/u);
  const base = 'b'.repeat(40); const head = 'a'.repeat(40); const live = 'c'.repeat(40);
  const pull = canonicalPull(41, head, base);
  const github = {request: async (route) => {
    if (route.includes('/pulls/')) return {data: pull};
    throw new Error(`unexpected route ${route}`);
  }};
  const context = {eventName: 'pull_request_target', repo: {owner: observer.REPOSITORY.owner, repo: observer.REPOSITORY.repo}, payload: {action: 'synchronize', repository: {id: observer.REPOSITORY.id, full_name: observer.REPOSITORY.fullName}, pull_request: {number: 41}}};
  const result = await observer.assess({github, context, liveBaseSha: live});
  assert.equal('v2_self_hosted_minutes' in (result.metrics ?? {}), false);
});

function workflowJobs(root) {
  const dir = path.join(root, '.github/workflows');
  const jobs = [];
  for (const file of fs.readdirSync(dir).filter((name) => /\.ya?ml$/u.test(name)).sort()) {
    const text = fs.readFileSync(path.join(dir, file), 'utf8');
    const lines = text.split('\n');
    let inJobs = false; let current = null; let currentRunsOn = null;
    const flush = () => {
      if (inJobs && current !== null && currentRunsOn !== null) jobs.push({file, job: current, runsOn: currentRunsOn, text: jobText});
      current = null; currentRunsOn = null; jobText = '';
    };
    let jobText = '';
    for (const line of lines) {
      if (/^jobs:\s*$/.test(line)) { inJobs = true; continue; }
      if (!inJobs) continue;
      const jobMatch = /^  ([A-Za-z0-9_-]+):\s*$/.exec(line);
      if (jobMatch) { flush(); current = jobMatch[1]; continue; }
      if (current !== null) {
        jobText += `${line}\n`;
        const runsMatch = /^\s+runs-on:\s*(.*)\s*$/.exec(line);
        if (runsMatch) currentRunsOn = runsMatch[1];
      }
    }
    flush();
  }
  return jobs;
}

test('migrated light jobs carry their explicit tool setup', () => {
  const jobs = workflowJobs(TARGET_ROOT);
  const byName = new Map(jobs.map(({file, job, runsOn, text}) => [`.github/workflows/${file}:${job}`, {runsOn, text}]));
  const problems = [];
  const requireIn = (key, needle, why) => {
    const entry = byName.get(key);
    if (!entry) { problems.push(`${key} is missing`); return; }
    if (!entry.text.includes(needle)) problems.push(`${key} lacks ${why}: ${needle}`);
  };
  for (const [key, {runsOn, text}] of byName) {
    if (!/light/.test(runsOn)) continue;
    if (/(^|\s)python3(\s|$)/.test(text) && !text.includes('actions/setup-python@')) problems.push(`${key} runs python3 without actions/setup-python`);
    if (/\buv\s+(run|sync)\b/.test(text) && !text.includes('astral-sh/setup-uv@') && !text.includes('uv python install')) problems.push(`${key} runs uv without astral-sh/setup-uv`);
    const runLines = text.split('\n').filter((line) => /^\s+run:/.test(line));
    if (runLines.some((line) => /(\s|^)(node\s|npm\s|npx\s)/.test(line)) && !text.includes('actions/setup-node@')) problems.push(`${key} runs node/npm without actions/setup-node`);
    if (/(^|\s)gh(\s|$)/.test(text) && !text.includes('command -v gh')) problems.push(`${key} uses gh without a command -v gh guard`);
  }
  requireIn('.github/workflows/quick.yml:classify', 'actions/setup-python@v5', 'explicit Python setup');
  requireIn('.github/workflows/artifact-cleanup.yml:cleanup', 'actions/setup-python@v5', 'explicit Python setup');
  requireIn('.github/workflows/certification-status.yml:status', 'actions/setup-python@v5', 'explicit Python setup');
  requireIn('.github/workflows/docs.yml:indexnow', 'actions/setup-python@v5', 'explicit Python setup');
  requireIn('.github/workflows/dispatch-downstream.yml:bump-downstream', 'actions/setup-python@v5', 'explicit Python setup');
  requireIn('.github/workflows/dispatch-downstream.yml:bump-downstream', 'command -v gh', 'GitHub CLI guard');
  assert.deepEqual(problems, []);
});

function treeGithub(finalEntry, options = {}) {
  const root = '1'.repeat(40); const githubTree = '2'.repeat(40); const workflowsTree = '3'.repeat(40);
  const responses = {[root]: [{path: '.github', mode: '040000', type: 'tree', sha: githubTree}], [githubTree]: [{path: 'workflows', mode: '040000', type: 'tree', sha: workflowsTree}], [workflowsTree]: [finalEntry]};
  return {request: async (route, args) => {
    if (route.includes('/git/commits/')) return {data: {tree: {sha: root}}};
    if (route.includes('/git/trees/')) {
      const entries = responses[args.tree_sha] ?? [];
      return {data: {truncated: options.truncated === args.tree_sha, tree: options.duplicate === args.tree_sha ? [...entries, ...entries] : entries}};
    }
    throw new Error(`unexpected route ${route}`);
  }};
}

test('tree walk accepts only complete 040000 parents and a 100644 blob', async () => {
  const blob = '4'.repeat(40); const commit = 'a'.repeat(40);
  const entry = {path: 'quick.yml', mode: '100644', type: 'blob', sha: blob};
  assert.deepEqual(await observer.getTreeEntry(treeGithub(entry), 'rigplane', 'rigplane-core', commit, '.github/workflows/quick.yml'), {mode: '100644', type: 'blob', sha: blob});
  for (const [mode, type] of [['100755', 'blob'], ['120000', 'blob'], ['160000', 'commit']]) {
    await assert.rejects(observer.getTreeEntry(treeGithub({...entry, mode, type}), 'rigplane', 'rigplane-core', commit, '.github/workflows/quick.yml'), /regular non-executable/u);
  }
  await assert.rejects(observer.getTreeEntry(treeGithub(entry, {duplicate: '3'.repeat(40)}), 'rigplane', 'rigplane-core', commit, '.github/workflows/quick.yml'), /ambiguous/u);
  await assert.rejects(observer.getTreeEntry(treeGithub(entry, {truncated: '2'.repeat(40)}), 'rigplane', 'rigplane-core', commit, '.github/workflows/quick.yml'), /incomplete/u);
  await assert.rejects(observer.getTreeEntry(treeGithub(entry), 'rigplane', 'rigplane-core', commit, '.github/../quick.yml'), /path is invalid/u);
});
