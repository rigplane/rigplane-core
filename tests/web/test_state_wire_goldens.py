"""The committed state wire goldens: current, and valid against the wire schema.

``scripts/gen_state_wire_goldens.py`` writes
``frontend/src/lib/transport/__tests__/fixtures/state-wire-goldens.json`` from
the web server's own producers. The vitest suite
``state-wire-goldens.integration.isolated.test.ts`` feeds the same file through
the frontend websocket client, stores and view-model adapter. These tests keep
the file equal to what the producers emit today and check each payload
against ``StateUpdateEnvelope``. Every profile in ``rigs/*.toml`` must have a
capabilities entry; the generator's excluded models contribute capabilities
only. A producer change fails them until the file
is regenerated and the diff reviewed:

    uv run python scripts/gen_state_wire_goldens.py
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.profiles import get_radio_profile
from rigplane.profiles.rig_loader import discover_rigs, load_rig
from rigplane.testing.timing import VirtualClock
from rigplane.web import runtime_helpers, server as server_module
from rigplane.web._delta_encoder import apply_delta
from rigplane.web.runtime_helpers import declared_field_paths
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.state_schema import StateUpdateEnvelope

_ROOT = Path(__file__).resolve().parents[2]
_GENERATOR_PATH = _ROOT / "scripts" / "gen_state_wire_goldens.py"
_REGEN_COMMAND = "uv run python scripts/gen_state_wire_goldens.py"
_LIFECYCLE_PREFIXES = ("connection.connection.", "health.health.")
# Each read of the ticking test clock below advances it by this much, so any
# value derived from elapsed monotonic time (a helper health age) grows by
# whole seconds instead of staying below 1 ms.
_MONOTONIC_JUMP_S = 5.0


def _load_generator() -> Any:
    spec = importlib.util.spec_from_file_location(
        "gen_state_wire_goldens", _GENERATOR_PATH
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_GENERATOR = _load_generator()
_GOLDENS: dict[str, dict[str, Any]] = json.loads(
    _GENERATOR.GOLDEN_PATH.read_text(encoding="utf-8")
)
_ENVELOPE_CASES = [
    (model, case)
    for model, entry in sorted(_GOLDENS.items())
    for case in ("allObserved", "allUnobserved")
    if case in entry
]
_POLLED_SQUELCH_CASES = (
    "polledSquelchRaised",
    "polledSquelchZero",
    "polledSquelchUnanswered",
)
_POLLED_SQUELCH_DELTA_CASES = (
    "polledSquelchDeltaRaised",
    "polledSquelchDeltaZero",
    "polledSquelchLeafStreamRaised",
)
_POLLED_SQUELCH_MODELS = _GENERATOR.polled_squelch_models()
_POLLED_SQUELCH_ENVELOPES = [
    (model, case) for model in _POLLED_SQUELCH_MODELS for case in _POLLED_SQUELCH_CASES
]
_ALL_RIG_MODELS = sorted(discover_rigs(_ROOT / "rigs"))
# The generator keeps these profiles' state payloads out of the golden; their
# capabilities entries must still be there.
_EXCLUDED_MODELS = _GENERATOR._EXCLUDED_MODELS
_INCLUDED_MODELS = [model for model in _ALL_RIG_MODELS if model not in _EXCLUDED_MODELS]


def _case_param(model: str, case: str) -> Any:
    return pytest.param(model, case, id=f"{model}-{case}")


def _declared_store_paths(model: str) -> set[str]:
    acquisition = get_radio_profile(model).state_acquisition
    if acquisition is None:
        return set()
    return {str(path) for path in declared_field_paths(acquisition)}


def _observed_store_paths(envelope: dict[str, Any]) -> set[str]:
    return {
        status["storePath"]
        for status in envelope["data"]["fieldStatus"].values()
        if status["observed"]
    }


def test_committed_golden_is_current() -> None:
    """The committed file equals what the producers emit now."""
    committed = _GENERATOR.GOLDEN_PATH.read_text(encoding="utf-8")

    assert committed == _GENERATOR.render_goldens(), (
        f"state-wire-goldens.json is stale; regenerate and commit it: {_REGEN_COMMAND}"
    )


def test_ftx1_mic_gain_replay_publishes_refusal_and_recovery() -> None:
    entry = _GOLDENS["FTX-1"]
    refused = entry["micGainRefused"]
    recovered = entry["micGainRecovered"]
    generation = entry["micGainCapabilities"]["providerGeneration"]
    for envelope in (refused, recovered):
        assert StateUpdateEnvelope.model_validate(envelope).type == "full"
        assert envelope["providerGeneration"] == generation
        assert envelope["data"]["connection"]["rigConnected"] is True

    before, after = refused["data"], recovered["data"]
    assert before["main"]["mode"] == "CW-U"
    assert before["micGain"] is None
    assert before["fieldStatus"]["micGain"] == {
        "availability": "unavailable",
        "freshness": "unknown",
        "message": (
            "The radio refused to report mic gain. The control is unavailable "
            "until the radio answers. The app is still connected."
        ),
        "observed": False,
        "storePath": "global.operator_controls.mic_gain",
    }
    assert recovered["stateRevision"] > refused["stateRevision"]
    assert after["main"]["mode"] == "USB"
    assert after["micGain"] == 50
    assert after["fieldStatus"]["micGain"]["availability"] == "available"
    assert "message" not in after["fieldStatus"]["micGain"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "field", "code", "limit_hz", "above_hz", "below_hz"),
    [
        pytest.param(
            "FTX-1",
            "att",
            "aboveFrequency",
            60_000_000,
            432_000_000,
            14_074_000,
            id="ftx1-att",
        ),
        pytest.param(
            "POLICY-SEAM-TEST",
            "preamp",
            "preampBandLimit",
            30_000_000,
            50_000_000,
            7_100_000,
            id="policy-seam-test-preamp",
        ),
    ],
)
async def test_profile_http_replay_publishes_reason_and_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    field: str,
    code: str,
    limit_hz: int,
    above_hz: int,
    below_hz: int,
) -> None:
    store_path = f"receiver.main.operator_controls.{field}"
    public_path = f"main.{field}"
    clock = VirtualClock(start=_GENERATOR._PINNED_MONOTONIC)
    clock.scope_to(monkeypatch, server_module)
    monkeypatch.setattr(runtime_helpers, "time", SimpleNamespace(monotonic=clock))
    if model == "FTX-1":
        entry = _GOLDENS[model]
        for name in _GENERATOR._JITTER_ENV_VARS:
            monkeypatch.delenv(name, raising=False)
        with _GENERATOR._pinned_liveness():
            produced = await _GENERATOR._build_mic_gain_goldens(
                WebConfig(radio_model=model)
            )
        for case in ("attAboveLimit", "attRecovered"):
            assert produced[case] == entry[case]
        refused, recovered = entry["attAboveLimit"], entry["attRecovered"]
        generation = entry["micGainCapabilities"]["providerGeneration"]
    else:
        path = tmp_path / "policy-seam-test.toml"
        path.write_text(
            f"""\
[radio]
id = "policy_seam_test"
model = "{model}"
receiver_count = 1
has_lan = false
has_wifi = false
[capabilities]
features = ["scope"]
[modes]
list = ["USB"]
[filters]
list = ["FIL1"]
[vfo]
scheme = "ab"
[state_acquisition]
provider = "icom_civ"
default_cadence_seconds = 1.0
default_freshness_ttl_seconds = 2.0
[state_acquisition.capabilities]
polling_only = ["{store_path}"]
[state_acquisition.field_policies."{store_path}"]
available_when = [{{ field = "receiver.main.active.freq_mode.freq_hz", max = {limit_hz} }}]
unavailable_reason = {{ code = "{code}", limit_hz = {limit_hz} }}
""",
            encoding="utf-8",
        )
        profile = load_rig(path).to_profile()
        radio = SimpleNamespace(
            model=profile.model,
            profile=profile,
            capabilities=set(profile.capabilities),
            connected=True,
            control_connected=True,
            radio_ready=True,
            managed_tx=None,
        )
        server = WebServer(radio)
        source = SourceMetadata(source="poll_response", provider="icom_civ")
        freq = FieldPath.active("main", "freq_mode", "freq_hz")
        store = server.command_state_store
        store.apply_current(
            Observation(
                path=freq, value=above_hz, source=source, timestamp_monotonic=clock.now
            )
        )
        refused = await _GENERATOR._capture_http_state_envelope(server)
        clock.advance(1.0)
        store.apply_current(
            Observation(
                path=freq, value=below_hz, source=source, timestamp_monotonic=clock.now
            )
        )
        store.apply_current(
            Observation(
                path=FieldPath.receiver("main", "operator_controls", field),
                value=0,
                source=source,
                timestamp_monotonic=clock.now,
            )
        )
        recovered = await _GENERATOR._capture_http_state_envelope(server)
        generation = refused["providerGeneration"]

    for envelope in (refused, recovered):
        assert StateUpdateEnvelope.model_validate(envelope).type == "full"
        assert envelope["providerGeneration"] == generation
        assert envelope["data"]["active"] == "MAIN"
        assert envelope["data"]["connection"]["rigConnected"] is True

    before, after = refused["data"], recovered["data"]
    assert before["main"]["freqHz"] == above_hz
    assert before["main"][field] is None
    assert before["fieldStatus"][public_path] == {
        "availability": "unavailable",
        "freshness": "unknown",
        "observed": False,
        "storePath": store_path,
        "unavailableReason": {"code": code, "limitHz": limit_hz},
    }
    assert after["stateRevision"] > before["stateRevision"]
    assert after["main"]["freqHz"] == below_hz
    assert after["main"][field] == 0
    assert after["fieldStatus"][public_path]["availability"] == "available"
    assert "unavailableReason" not in after["fieldStatus"][public_path]


def test_generator_check_reports_no_drift() -> None:
    """``--check`` agrees the committed file is byte-for-byte canonical."""
    result = subprocess.run(
        [sys.executable, str(_GENERATOR_PATH), "--check"],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, (
        f"--check reported drift; regenerate and commit it: {_REGEN_COMMAND}\n"
        f"{result.stdout}{result.stderr}"
    )


def test_monotonic_progress_does_not_drift_the_render(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The render still equals the committed file under a running clock.

    The generator pins the server module itself to its own fixed virtual
    clock, so this test runs every clock the generator leaves alone — the
    web helper ages (``connection_liveness_payload`` reads
    ``runtime_helpers.time.monotonic`` for ``lastFrameAgeMs``, and
    ``classify_radio_health`` reads it for ``idle_s``) — on one shared
    ticking :class:`VirtualClock` scoped to that module. Each read advances
    the clock several seconds, so an unpinned age is huge while the
    committed golden says 0 (or a fixed verdict). Same assertion as before;
    the clock is virtual and module-scoped instead of process-global.
    """
    committed = _GENERATOR.GOLDEN_PATH.read_text(encoding="utf-8")
    clock = VirtualClock(start=_GENERATOR._PINNED_MONOTONIC)

    def _ticking_monotonic() -> float:
        clock.advance(_MONOTONIC_JUMP_S)
        return clock()

    monkeypatch.setattr(
        runtime_helpers, "time", SimpleNamespace(monotonic=_ticking_monotonic)
    )
    rendered = _GENERATOR.render_goldens()

    assert rendered == committed, (
        "the render varies with the monotonic clock; pin the clock-derived "
        f"fields in the generator: {_REGEN_COMMAND}"
    )


@pytest.mark.parametrize("model", sorted(_EXCLUDED_MODELS))
def test_excluded_models_contribute_capabilities_only(model: str) -> None:
    assert sorted(_GOLDENS[model]) == ["capabilities"]


def test_every_rig_profile_has_a_capabilities_entry() -> None:
    """Every ``rigs/*.toml`` profile must have a capabilities entry."""
    assert _EXCLUDED_MODELS <= set(_ALL_RIG_MODELS)
    missing = [
        model
        for model in _ALL_RIG_MODELS
        if "capabilities" not in _GOLDENS.get(model, {})
    ]

    assert missing == []


@pytest.mark.parametrize("model", _INCLUDED_MODELS)
def test_all_observed_exists_only_for_profiles_with_acquisition(model: str) -> None:
    has_acquisition = get_radio_profile(model).state_acquisition is not None

    assert ("allObserved" in _GOLDENS[model]) is has_acquisition


@pytest.mark.parametrize(
    ("model", "case"), [_case_param(model, case) for model, case in _ENVELOPE_CASES]
)
def test_envelope_matches_wire_schema(model: str, case: str) -> None:
    validated = StateUpdateEnvelope.model_validate(_GOLDENS[model][case])

    assert validated.type == "full"


@pytest.mark.parametrize(("model", "case"), _ENVELOPE_CASES)
def test_envelope_and_capabilities_share_one_epoch(model: str, case: str) -> None:
    entry = _GOLDENS[model]
    envelope = entry[case]

    assert envelope["type"] == "full"
    assert envelope["stateContractVersion"] == envelope["data"]["stateContractVersion"]
    assert envelope["providerGeneration"] == envelope["data"]["providerGeneration"]
    assert envelope["providerGeneration"] == entry["capabilities"]["providerGeneration"]
    assert envelope["stateContractVersion"] == 1


@pytest.mark.parametrize(
    "model", [model for model, case in _ENVELOPE_CASES if case == "allObserved"]
)
def test_all_observed_observes_every_declared_path(model: str) -> None:
    declared = _declared_store_paths(model)
    observed = _observed_store_paths(_GOLDENS[model]["allObserved"])

    assert declared
    assert declared - observed == set()


@pytest.mark.parametrize("model", _INCLUDED_MODELS)
def test_all_unobserved_observes_only_lifecycle_paths(model: str) -> None:
    observed = _observed_store_paths(_GOLDENS[model]["allUnobserved"])

    assert observed
    assert all(path.startswith(_LIFECYCLE_PREFIXES) for path in observed)
    assert _declared_store_paths(model) & observed == set()


def test_polled_squelch_cases_exist_exactly_for_profiles_that_poll_squelch() -> None:
    """The SQL-tag cases exist for every profile that polls the level, no more."""
    with_cases = {
        model
        for model, entry in _GOLDENS.items()
        if any(
            case in entry
            for case in (
                *_POLLED_SQUELCH_CASES,
                *_POLLED_SQUELCH_DELTA_CASES,
                "polledSquelchCapabilities",
            )
        )
    }

    assert with_cases == set(_POLLED_SQUELCH_MODELS)
    assert {"IC-705", "IC-7300"} <= with_cases
    for model in with_cases:
        assert set(_GOLDENS[model]) >= {
            *_POLLED_SQUELCH_CASES,
            *_POLLED_SQUELCH_DELTA_CASES,
            "polledSquelchCapabilities",
        }


@pytest.mark.parametrize(("model", "case"), _POLLED_SQUELCH_ENVELOPES)
def test_polled_squelch_envelope_matches_wire_schema(model: str, case: str) -> None:
    validated = StateUpdateEnvelope.model_validate(_GOLDENS[model][case])

    assert validated.type == "full"


@pytest.mark.parametrize("case", ("polledSquelchDeltaRaised", "polledSquelchDeltaZero"))
@pytest.mark.parametrize("model", _POLLED_SQUELCH_MODELS)
def test_polled_squelch_delta_is_a_wire_delta_carrying_the_moved_leaf(
    model: str, case: str
) -> None:
    """The live squelch-change frame: a schema-valid delta with the level and its status."""
    envelope = _GOLDENS[model][case]
    validated = StateUpdateEnvelope.model_validate(envelope)
    raised = case == "polledSquelchDeltaRaised"
    changed = envelope["changed"]

    assert validated.type == "delta"
    assert (changed["main"]["squelch"] > 0) is raised
    assert changed["fieldStatus"]["main.squelch"]["observed"] is True
    assert changed["fieldStatus"]["main.squelch"]["availability"] == "available"
    # The delta belongs to the same stream as the polled full envelopes.
    full = _GOLDENS[model]["polledSquelchRaised"]
    assert envelope["stateContractVersion"] == full["stateContractVersion"]
    assert envelope["providerGeneration"] == full["providerGeneration"]


@pytest.mark.parametrize(("model", "case"), _POLLED_SQUELCH_ENVELOPES)
def test_polled_squelch_envelope_and_capabilities_share_one_epoch(
    model: str, case: str
) -> None:
    entry = _GOLDENS[model]
    envelope = entry[case]
    capabilities = entry["polledSquelchCapabilities"]

    assert envelope["stateContractVersion"] == capabilities["stateContractVersion"]
    assert envelope["providerGeneration"] == capabilities["providerGeneration"]
    assert capabilities["model"] == model


@pytest.mark.parametrize("model", _POLLED_SQUELCH_MODELS)
def test_polled_squelch_capabilities_declare_the_squelch_fact(model: str) -> None:
    """The SQL tag exists only with the ``squelch`` tag a radio-backed server serves."""
    entry = _GOLDENS[model]

    assert "squelch" in entry["polledSquelchCapabilities"]["capabilities"]
    assert "squelch" not in entry["capabilities"]["capabilities"]


@pytest.mark.parametrize(
    ("case", "raised"),
    [
        ("polledSquelchRaised", True),
        ("polledSquelchZero", False),
        ("polledSquelchUnanswered", None),
    ],
)
@pytest.mark.parametrize("model", _POLLED_SQUELCH_MODELS)
def test_polled_squelch_reply_publishes_the_level_in_the_envelope(
    model: str, case: str, raised: bool | None
) -> None:
    """A polled 0x14 0x03 reply moves the level; no reply leaves it unobserved."""
    data = _GOLDENS[model][case]["data"]
    row = data["fieldStatus"]["main.squelch"]

    if raised is None:
        assert data["main"].get("squelch") is None
    else:
        assert (data["main"]["squelch"] > 0) is raised
    assert row["observed"] is (raised is not None)
    assert row["availability"] == ("available" if raised is not None else "missing")


@pytest.mark.parametrize("model", _POLLED_SQUELCH_MODELS)
def test_polled_squelch_leaf_stream_rebuilds_what_the_top_level_delta_rebuilds(
    model: str,
) -> None:
    """MOR-4206: the frames a ``?state_delta=2`` client gets when the level rises.

    ``view-model-memo-delta.integration.isolated.test.ts`` feeds the same two
    frames through the frontend ws-client into the view model.
    """
    baseline, leaf = _GOLDENS[model]["polledSquelchLeafStreamRaised"]
    top_level = _GOLDENS[model]["polledSquelchDeltaRaised"]
    validated = StateUpdateEnvelope.model_validate(leaf)
    paths = [path for path, _value in leaf["set"]]

    assert StateUpdateEnvelope.model_validate(baseline).type == "full"
    assert validated.type == "delta"
    assert validated.deltaVersion == 2
    assert validated.changed is None
    assert ["main", "squelch"] in paths
    assert ["fieldStatus"] not in paths
    assert baseline["data"]["main"]["squelch"] == 0
    assert apply_delta(baseline["data"], leaf) == apply_delta(
        baseline["data"], top_level
    )


# ── MOR-5172: the connected G7250 over LAN ───────────────────────────────
# The frontend companion
# `frontend/src/components-v2/wiring/__tests__/semantic-scope-projection.component.test.ts`
# replays these two documents through the real ws-client into the scope
# wiring: the read-only width must draw the passband overlay with the
# known-zero shift. Both documents come from a real radio-backed server
# (only the CI-V hardware faked at the frame boundary), so a server that
# stops publishing the width capability or the width observation fails
# here and in the generator drift check above — never silently.


def test_connected_lan_case_exists_only_for_g7250() -> None:
    with_case = {model for model, entry in _GOLDENS.items() if "connectedLan" in entry}
    assert with_case == {"G7250"}
    assert "connectedLanCapabilities" in _GOLDENS["G7250"]


def test_connected_lan_envelope_matches_wire_schema() -> None:
    validated = StateUpdateEnvelope.model_validate(_GOLDENS["G7250"]["connectedLan"])
    assert validated.type == "full"


def test_connected_lan_envelope_and_capabilities_share_one_epoch() -> None:
    entry = _GOLDENS["G7250"]
    envelope = entry["connectedLan"]
    capabilities = entry["connectedLanCapabilities"]
    assert envelope["stateContractVersion"] == envelope["data"]["stateContractVersion"]
    assert envelope["providerGeneration"] == envelope["data"]["providerGeneration"]
    assert envelope["providerGeneration"] == capabilities["providerGeneration"]
    assert capabilities["model"] == "G7250"


def test_connected_lan_capabilities_publish_the_readback_and_scope_tags() -> None:
    """The width/scope facts exist only because a radio backs the server."""
    entry = _GOLDENS["G7250"]
    connected = entry["connectedLanCapabilities"]
    assert "filter_width_readback" in connected["capabilities"]
    assert "scope" in connected["capabilities"]
    assert connected["scope"] is True
    assert "radio" in connected["scopeSources"]
    # The no-radio body publishes no tags: these are connected-only facts.
    assert "filter_width_readback" not in entry["capabilities"]["capabilities"]
    assert "scope" not in entry["capabilities"]["capabilities"]


def test_connected_lan_polled_is_the_next_width_poll() -> None:
    """The same width reply observed again: newer marker, same 2400 Hz."""
    entry = _GOLDENS["G7250"]
    baseline = entry["connectedLan"]
    polled = entry["connectedLanPolled"]
    assert StateUpdateEnvelope.model_validate(polled).type == "full"
    assert polled["data"]["main"]["filterWidth"] == 2400
    base_status = baseline["data"]["fieldStatus"]["main.filterWidth"]
    poll_status = polled["data"]["fieldStatus"]["main.filterWidth"]
    assert poll_status["observed"] is True
    assert poll_status["lastObservedMonotonic"] > base_status["lastObservedMonotonic"]
    assert polled["observationSeq"] > baseline["observationSeq"]


def test_connected_lan_observes_the_width_scenario() -> None:
    """Selected freq/mode/filter and the LAN width read, all observed fresh."""
    data = _GOLDENS["G7250"]["connectedLan"]["data"]
    main = data["main"]
    field_status = data["fieldStatus"]
    assert data["active"] == "MAIN"
    assert main["freqHz"] == 1_825_000
    assert main["mode"] == "USB"
    assert main["filter"] == 2
    assert main["filterWidth"] == 2400
    # The G7250 reports no slot letter: the slot stays unobserved, which is
    # what lets the frontend project the slotless single selection.
    assert main["activeSlot"] is None
    assert field_status["main.activeSlot"]["observed"] is False
    for path in (
        "active",
        "main.freqHz",
        "main.mode",
        "main.filter",
        "main.filterWidth",
    ):
        assert field_status[path]["observed"] is True, path
        assert field_status[path]["availability"] == "available", path


# ── MOR-4711: the slotted A/B capture scenario ─────────────────────────────
# The frontend companion
# `frontend/src/semantic/__tests__/VfoSurface.slotted-band-wire.isolated.test.ts`
# replays this envelope through the real ws-client/store/adapter into the
# panel tray: each panel's band badge must name its OWN slot's band, and the
# inactive panel must not borrow the active slot's filter width.


def test_slotted_ab_bands_case_exists_only_for_ic705() -> None:
    with_case = {
        model for model, entry in _GOLDENS.items() if "slottedAbBands" in entry
    }
    assert with_case == {"IC-705"}
    assert "slottedAbBandsCapabilities" in _GOLDENS["IC-705"]


def test_slotted_ab_bands_envelope_matches_wire_schema() -> None:
    validated = StateUpdateEnvelope.model_validate(_GOLDENS["IC-705"]["slottedAbBands"])
    assert validated.type == "full"


def test_slotted_ab_bands_envelope_and_capabilities_share_one_epoch() -> None:
    entry = _GOLDENS["IC-705"]
    envelope = entry["slottedAbBands"]
    capabilities = entry["slottedAbBandsCapabilities"]
    assert envelope["stateContractVersion"] == envelope["data"]["stateContractVersion"]
    assert envelope["providerGeneration"] == envelope["data"]["providerGeneration"]
    assert envelope["providerGeneration"] == capabilities["providerGeneration"]
    assert capabilities["model"] == "IC-705"


def test_slotted_ab_bands_observes_the_capture_scenario() -> None:
    """Two slots on different bands, active A, an observed receiver width."""
    entry = _GOLDENS["IC-705"]
    data = entry["slottedAbBands"]["data"]
    main = data["main"]
    field_status = data["fieldStatus"]
    assert main["activeSlot"] == "A"
    assert main["vfoA"]["freqHz"] == 7_074_000
    assert main["vfoB"]["freqHz"] == 14_219_000
    assert main["freqHz"] == 7_074_000
    assert main["filterWidth"] == 3000
    for path in (
        "main.activeSlot",
        "main.vfoA.freqHz",
        "main.vfoB.freqHz",
        "main.filterWidth",
    ):
        assert field_status[path]["observed"] is True
        assert field_status[path]["availability"] == "available"
    # The radio-backed capabilities publish the width tag the no-radio body
    # lacks — the BW tray tab's structural gate.
    assert "filter_width" in entry["slottedAbBandsCapabilities"]["capabilities"]
    assert "filter_width" not in entry["capabilities"]["capabilities"]
