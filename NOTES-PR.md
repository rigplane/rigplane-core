# LIVE audio follows the radio’s squelch

Linear: MOR-4795  
Target: beta.25

## What changed

The owner’s question about the November 26 receive-only bench led us back to the IC-705 manual. The USB stream stayed at about −29 dBFS with the radio’s squelch closed because USB AF SQL ships set to OFF (Open). That measurement reflected the radio’s factory default. The radio already has a setting that makes its audio output follow the squelch.

- **IC-7300, IC-705, IC-7610.** Core reads AF SQL once per connection for the active audio output through the profile’s existing CI-V command map. When it reads OFF, the LIVE controls show the radio’s menu path and a Turn on button. An explicit click writes ON and reads it back. The API reports a typed refusal when activation fails. ON and unknown readbacks leave the prompt hidden, and an unknown readback leaves playback open.
- **FTX-1.** The profile opts into the existing software gate. Its 75 ms RI0 cadence stays in place. The gate affects browser LIVE playback and preserves the raw feed for the scope and audio bridge.
- **Polling.** The six Icom acquisition tables match `origin/main` exactly. AF SQL sits outside the poll scheduler.
- **UI.** The prompt, button, and refusal message are localized in English, Russian, and Japanese.

Manual references for the AF SQL addresses and labels are IC-7300 Full Manual pp. 12-9 and 19-5, IC-705 Basic Manual p. 8-15 and CI-V Reference Guide p. 7, and IC-7610 Basic Manual p. 8-5 and CI-V Reference Guide p. 5.

## Verification

Ruff, strict Web mypy, Svelte compilation for the three changed components, and the locale catalog check passed. Pytest and Vitest are pending on the Mac mini. Hardware acceptance is pending.

**Diff against `origin/main...HEAD`**  
41 files changed, 1,006 insertions, 25 deletions. This is one end-to-end change across the profile, connect and command paths, LIVE controls, and regression coverage.

**Mac mini pytest targets**

```sh
uv run pytest -q --tb=short \
  tests/test_squelch_audio.py tests/test_web_live_squelch.py \
  tests/test_acquisition_budget_fit.py tests/test_state_acquisition_policy.py \
  tests/test_state_queries.py tests/test_radio_poller_coverage.py \
  tests/test_startup_state_gate.py tests/test_mor2234_polling_dispatch_census.py \
  tests/test_yaesu_cat_poller.py tests/test_yaesu_cat_observation_adapter.py \
  tests/test_yaesu_web_projection.py tests/test_ftx1_never_writes_default_width.py \
  tests/test_ftx1_sub_acquisition.py tests/test_icom7610_serial_radio.py \
  tests/test_rig_loader.py tests/test_command_map_parity.py \
  tests/test_validation_gating.py tests/test_web_api_contract.py \
  tests/test_scope_hidden_wire_seam_mor4014.py \
  tests/web/test_state_schema_conformance.py tests/web/test_state_wire_goldens.py \
  tests/web/test_frontend_producer_fixtures.py
```

**Mac mini Vitest targets**

```sh
cd frontend
npm run test -- \
  src/semantic/__tests__/SquelchAudioPrompt.isolated.test.ts \
  src/semantic/__tests__/RxAudioInstrumentHost.isolated.test.ts \
  src/semantic/__tests__/RxAudioSurface.test.ts \
  src/lib/__tests__/transmit-capabilities.source.test.ts
```

**Expected to clear from the earlier 28 failures**

- `test_ic705_transmit_at_the_serial_budget_stretches_but_not_to_the_ceiling` should see the original 16.6 q/s explicit transmit demand.
- `test_ic7610_serial_receive_explicit_demand_under_the_budget_does_not_stretch` should see 26.1 q/s again, and `test_fit_to_budget_reproduces_the_design_ic7610_lan_receive_figure` should see 23.7 q/s.
- Removing the Icom DCD rows should also clear the IC-7300 acquisition-membership and wire-cadence assertions, the IC-7610 operator-toggle and startup assertions, the IC-7300/IC-7610 policy-reason failures, and the Icom state-fixture failures caused by the added polling declaration. The FTX-1 RI0 budget is a separate follow-up. [Earlier quick run](https://github.com/rigplane/rigplane-core/actions/runs/45939023230)
