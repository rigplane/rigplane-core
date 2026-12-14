# MOR-5509 PR2: candidate split (planning only)

Source: `origin/main...391a723cd4`; all line coordinates below refer to that head unless marked old. **This is a reconstruction proposal, not a verified green stack.** No tests, network, review, or intermediate trees were run. Linear acceptance/dependencies must be checked by the coordinator before execution. The P2s belong to MOR-5698 and are not fixes in this stack.

## Order and measured budget

Counts below are exact allocations of the *existing diff*, additions + deletions, not predictions of resulting PR diffs. Product includes scripts and generated frontend source; test/doc includes tests, test fixtures and docs. New P1 fixes, compatibility shims, generated fixtures and cross-slice reverts change the counts; remeasure each actual parent-to-head diff. The 900 limit is strict (<900); no measured allocation proves final compliance.

| PR | Title; parent | Existing product +/− (total) | Existing tests/docs +/− (total) | P1 |
|---|---|---:|---:|---|
| 1 | Contracts and discovery descriptors; main | 149/6 (155) | 0/0 (0) | — |
| 2 | Scope runtime and wire primitives; PR1 | 465/84 (549) | 136/12 (148) | P1-2 |
| 3 | Soapy acquisition and discovery; PR2 | 215/99 (314) | 157/10 (167) | P1-3 |
| 4 | Web selection and CLI wiring; PR3 | 675/155 (830) | 595/74 (669) | fixture producers for P1-1 |
| 5 | Frontend source picker; PR4 | 204/58 (262) | 197/10 (207) | P1-1 |

Method: `git diff --numstat origin/main...391a723cd4`; classify each entire file by the table below, and sum added and deleted columns separately. No original diff hunk is counted twice. These are allocated patch sizes, not independently measured staged trees. Total must equal the source diff: 3301 changed lines.

## Complete allocation

All rows mean the entire original diff for that file, including all hunk groups. Thus the named large files are deliberately not split between PRs; only the compatibility edits described below introduce additional changes. Counts are `added/deleted`.

| File | PR | +/− |
|---|---:|---:|
| `docs/api/scope.md` | 4 | 13/4 |
| `docs/guide/sdr-panadapter.md` | 4 | 20/7 |
| `docs/superpowers/specs/2026-12-12-iq-device-identity.md` | 4 | 43/0 |
| `frontend/src/components-v2/layout/RadioLayout.svelte` | 5 | 6/3 |
| `frontend/src/components-v2/layout/__tests__/RadioLayout.isolated.test.ts` | 5 | 2/2 |
| `frontend/src/components-v2/spectrum/ScopeSourceBadge.svelte` | 5 | 12/3 |
| `frontend/src/components-v2/spectrum/ScopeSourceSelector.svelte` | 5 | 72/13 |
| `frontend/src/components-v2/spectrum/__tests__/SdrScopeSourceUi.component.test.ts` | 5 | 24/1 |
| `frontend/src/components-v2/wiring/SemanticRadioSurfaces.svelte` | 5 | 6/3 |
| `frontend/src/components/spectrum/SpectrumPanel.svelte` | 5 | 22/13 |
| `frontend/src/components/spectrum/__tests__/SpectrumPanel.component.test.ts` | 5 | 139/2 |
| `frontend/src/lib/runtime/__tests__/scope-wire-fixture.ts` | 5 | 9/3 |
| `frontend/src/lib/runtime/__tests__/scope-wire-v2.test.ts` | 5 | 11/2 |
| `frontend/src/lib/runtime/adapters/presentation-capabilities.ts` | 5 | 2/3 |
| `frontend/src/lib/runtime/adapters/scope-adapter.ts` | 5 | 1/8 |
| `frontend/src/lib/runtime/frontend-runtime.ts` | 5 | 2/1 |
| `frontend/src/lib/runtime/scope-frame.ts` | 5 | 14/2 |
| `frontend/src/lib/runtime/scope-stream.ts` | 5 | 6/1 |
| `frontend/src/lib/stores/__tests__/capabilities.test.ts` | 5 | 12/0 |
| `frontend/src/lib/stores/capabilities.svelte.ts` | 5 | 7/8 |
| `frontend/src/lib/transport/http-client.ts` | 5 | 33/0 |
| `frontend/src/lib/types/capabilities.ts` | 5 | 21/0 |
| `frontend/src/lib/types/state.ts` | 4 | 20/0 |
| `scripts/gen_state_types.py` | 4 | 9/0 |
| `src/rigplane/cli/__init__.py` | 4 | 142/83 |
| `src/rigplane/profiles/__init__.py` | 1 | 14/0 |
| `src/rigplane/scope/hub.py` | 2 | 109/23 |
| `src/rigplane/scope/models.py` | 2 | 6/0 |
| `src/rigplane/sdr/__init__.py` | 2 | 6/1 |
| `src/rigplane/sdr/controller.py` | 2 | 52/16 |
| `src/rigplane/sdr/descriptors.py` | 1 | 47/4 |
| `src/rigplane/sdr/fake.py` | 2 | 17/1 |
| `src/rigplane/sdr/protocol.py` | 1 | 40/2 |
| `src/rigplane/sdr/runtime.py` | 2 | 70/8 |
| `src/rigplane/sdr/scope_source.py` | 2 | 164/29 |
| `src/rigplane/sdr/soapy_source.py` | 3 | 215/99 |
| `src/rigplane/sdr/types.py` | 1 | 48/0 |
| `src/rigplane/sdr/xiegu_udp_source.py` | 2 | 19/2 |
| `src/rigplane/web/api_contract.py` | 4 | 22/0 |
| `src/rigplane/web/handlers/scope.py` | 4 | 12/3 |
| `src/rigplane/web/protocol.py` | 2 | 22/4 |
| `src/rigplane/web/server.py` | 4 | 445/68 |
| `src/rigplane/web/state_schema.py` | 4 | 8/0 |
| `src/rigplane/web/web_routing.py` | 4 | 17/1 |
| `tests/fixtures/audio-scope-render/generate.py` | 2 | 2/0 |
| `tests/fixtures/scope-scroll-c/generate.py` | 2 | 2/0 |
| `tests/fixtures/scope-wire/generate.py` | 2 | 2/0 |
| `tests/fixtures/scope-wire/reference_decoder.py` | 2 | 19/4 |
| `tests/scope/test_iq_scope_source.py` | 2 | 31/1 |
| `tests/scope/test_scope_models.py` | 2 | 1/0 |
| `tests/scope/test_wire_v2.py` | 2 | 20/0 |
| `tests/sdr/test_controller.py` | 2 | 10/5 |
| `tests/sdr/test_discovery.py` | 3 | 65/9 |
| `tests/sdr/test_soapy_source.py` | 3 | 92/1 |
| `tests/sdr/test_xiegu_udp_source.py` | 2 | 49/2 |
| `tests/web/test_iq_scope_wiring.py` | 4 | 124/47 |
| `tests/web/test_scope_server_lifecycle.py` | 4 | 356/12 |
| `tests/web/test_sdr_scope_source.py` | 4 | 39/4 |

## Boundaries, dependencies and gates

- **PR1:** complete `descriptors.py`, `types.py`, `protocol.py`, `profiles/__init__.py` diffs. The protocol group is import change at 14, `IqSource` documentation at 25, optional `IqResolvedSource`, `IqRetuneSource`, `IqStartGuard`, `IqFailureSource` at 89–124. No discovery test is moved early: changed Soapy discovery tests rely on PR3. Add narrowly targeted descriptor and contract tests here. Check whether replacing descriptor APIs breaks the existing Soapy implementation; if so preserve the old call signatures until PR3. This compatibility work is unmeasured. Risks: protocol runtime structural checks and old callers; inspect all consumers.

- **PR2:** whole diffs for controller, runtime, fake, scope source, UDP source, SDR exports, hub, models, web protocol and assigned scope/SDR tests and fixtures. `controller.py`: imports/constructor through 120; state and events 151–252; follow/retune handling 264–298. `scope_source.py`: imports and lazy provider/identity 6–155; view and lifecycle 175–301; callbacks/controller/stop 309–411. Implement MOR-5511 external-retune ordering contract and deterministic race regression here, including any protocol change needed; do not ship the racy head even temporarily. `hub.py`: source/subscription metadata 6–142, registration and selection 212–318, delivery and health 433–577. `web/protocol.py`: encode 150–172 and decode 196–231. These changes are coupled by frame identity; keep their imports and model fields together. Risks: existing server and old Soapy must still work with new hub/runtime; adapt the smallest interfaces while preserving existing behavior, then remove the bridge when PR3/4 lands. Check setup-failure cleanup, external retune ordering and wire compatibility independently.

- **PR3:** all of `soapy_source.py` and the two assigned tests. Discovery helpers `_soapy_device_paths`, `_inspect_soapy`, `_discovery_main` are head 65–224; session readback around 295–321; `SoapyIqSource` acquisition, readback and cleanup 418–670; `_stream_loop` 674–702. P1-3: add virtual-clock regressions proving sample-free timeout/zero/overflow through the two-second deadline, teardown and reconnect, and samples clearing the condition; verify boundary times and failure reason. Ensure the previous PR remains usable without PR3. Risk: device discovery API/return types, failed stream-setup cleanup and thread shutdown; use fake Soapy only.

- **PR4:** entire CLI and server integration, API contract, scope handler, routing, state schema, generator and generated state types, web tests and docs. `server.py`: imports/constants 42–283; `WebConfig` and payload types 1170–1227; construction 1552; source creation/status and VFO data 2034–2215; status publishing 3983–4042; device listing/selection 5202–5418; routing sites 5503 and 5571. `cli/__init__.py`: import 142, parser 1774–1947, `_cmd_web` 4955–5030. Keep CLI and server configuration together: their interfaces changed as one contract. PR4 must supply real Python-handler response captures with named Python producer tests for PR5; fixture work is new and uncounted. Keep MOR-5698 open for typed-source display validation and failed-retry diagnostics refresh; do not represent those defects as fixed. Risk: lifecycle, routing and identity-free clients; exercise selection failure and cleanup.

- **PR5:** all frontend implementation and tests except generated state types, already in PR4. P1-1: replace hand-authored picker/identity documents in `SdrScopeSourceUi.component.test.ts`, `SpectrumPanel.component.test.ts`, and `scope-wire-v2.test.ts` with captures produced by actual Python handlers; name the generating Python test in each test header. Include frontend fixture/adapter changes and frontend tests from the table. Risk: actual captured JSON/binary may expose wire/client differences, stale identity and picker fallback regressions.

The original hunks listed above are whole-file allocations. The unseparable semantic boundaries are the hub/model/wire identity changes in PR2 and server/CLI configuration in PR4. The first requires an old-server compatibility bridge if a direct copy breaks existing callers; the second stays together. PR1-to-PR2 descriptor compatibility and PR2-to-PR3 old Soapy compatibility are **unverified**: do not merge PR1 or PR2 until their parent-based checks show the bridges are sufficient. Exact minimal bridge cannot be responsibly specified without constructing and checking intermediate trees. No fixed final line range is claimed for new fixes.

## Branch and merge mechanics

Once execution is authorized, fetch and inspect state under repository rules, then create PR1 from the current `origin/main`; use `git checkout -b codex/MOR-5509-pr2-contracts origin/main`, and `git checkout 391a723cd4 -- <PR1 paths>` for each whole-file allocation. Apply required backwards-compatible edits and focused tests. Commit, run focused checks and independent exact-head review. Repeat from PR1 head with a distinct branch per successive PR; restore only its assigned paths from the pinned head, resolve overlaps against the parent, add its regression fixes and regenerate fixtures. Never blindly restore a whole file that already has parent fixes: it would overwrite them. Inspect `git diff --numstat <parent>...HEAD` and measure product and test/doc separately before every PR; if a candidate reaches 900 product lines, split or reduce it and recheck.

Use stacked PRs as review artifacts, but do not merge a child based on another feature branch: merge PR1 to main through its required exact-head review and green CI, retarget PR2 to main, reconcile its parent and trigger required checks, then merge PR2; repeat for PR3, PR4 and PR5. Guard every merge with `--match-head-commit`; do not delete a base while a child targets it. Recheck each retargeted exact head and required CI; if the tree changes, obtain a fresh independent review. A green status on a feature-branch base alone does not establish that main-target visual/required workflows ran.

Focused development checks: PR1 descriptor/contract consumers and lint; PR2 `tests/scope`, controller and UDP plus deterministic MOR-5511 race and protocol decoder tests; PR3 Soapy/discovery including virtual-clock stall cases; PR4 all three `tests/web` files, handler-capture producers, CLI coverage and generated state consistency; PR5 the three named component/wire tests, related frontend tests and type checks. Run natural `quick` on each final Ready main-target head, `visual` where frontend paths require it, and independent exact-head review. Check startup and basic use of each intermediate stack layer against its parent. Physical radio acceptance remains separate where required.

## Exclusions and unresolved work

- Do not take the two MOR-5698 fixes into these slices; record their existing exposure accurately and do not claim they are resolved.
- Do not retain temporary compatibility bridges after their last consumer is migrated. Audit unused `IqRetuneSource`/status/identity helpers before dropping anything: they have current consumers, so deleting them merely because they look optional is unsafe.
- Exact final counts, a proven minimal number of PRs, working intermediate shims, green tests and the precise captured fixture format are unresolved until reconstruction and focused tests. Five slices are a conservative candidate, not a proof of minimum. If a clean, testable combination remains under the limit including fixes, combine it before review; never combine on allocated counts alone.
