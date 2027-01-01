"""Capability and acquisition-policy schema for MOR-344."""

from __future__ import annotations

import json
import textwrap
import tomllib
from collections import Counter
from pathlib import Path
from typing import Any, cast

import pytest

from rigplane.core.acquisition_scheduler import (
    AcquisitionScheduler,
    FRESHNESS_DECAY_LIMIT_RATIO,
    StateFreshnessService,
    adaptive_cadence_limit,
    provider_uses_civ_acquisition,
    resolve_available_when,
)
from rigplane.core.observation_adapter import ProviderObservationAdapter
from rigplane.core.state_acquisition_policy import (
    ACQUISITION_CLASS_TABLE,
    AcquisitionPhase,
    AcquisitionPolicy,
    AdaptiveDecayPolicy,
    AvailabilityClause,
    FieldAvailability,
    FieldCapability,
    MeterCoalescingPolicy,
    RadioAcquisitionProfile,
    UnavailableReason,
    acquisition_policy_for_class,
    fit_to_budget,
)
from rigplane.core.state_pipeline_contracts import (
    LIVE_FIELD_NAMES,
    ON_DEMAND_FIELD_NAMES,
    PANEL_ADJUSTABLE_FIELD_NAMES,
    AcquisitionClass,
    DEFAULT_FIELD_REGISTRY,
    FieldPath,
    FieldScope,
    Observation,
    SourceMetadata,
    acquisition_class_for_path,
    demoted_acquisition_class,
)
from rigplane.core.state_store import FreshnessState, StateSnapshot, StateStore
from rigplane.profiles import get_radio_profile
from rigplane.rig_loader import RigLoadError, discover_rigs, load_rig
from rigplane.runtime._civ_rx import _observation_max_age
from _acquisition_query_helpers import (
    AcquisitionQueryCase,
    civ_frame_parts,
    recording_executor,
)

RIGS_DIR = Path(__file__).resolve().parent.parent / "rigs"

# Fields exempted from
# test_command_response_observable_fields_are_reachable_by_prime_or_poll.
# IC-9700 sub-receiver freq/mode is declared command_response_observable and
# resolves to the unselected-VFO (selector 1) read, but no IC-9700 has been
# on the bench to confirm the radio answers that read with SUB data, so no
# field_policies entry is added for it here.
# IC-9700 and IC-7110 share the dual-receiver MAIN/SUB shape (MOR-7138):
# SUB's active fields and the VFO bookkeeping are command-response only,
# with no polling or field-policy coverage to prime them.
_DUAL_RX_SUB_EXEMPTIONS = frozenset(
    {
        FieldPath.active("sub", "freq_mode", "freq_hz"),
        FieldPath.active("sub", "freq_mode", "mode"),
        FieldPath.global_("vfo", "last_commanded_source"),
        FieldPath.global_("vfo", "last_recalled_group"),
        FieldPath.global_("vfo", "last_recalled_channel"),
    }
)
_UNPRIMABLE_COMMAND_RESPONSE_EXEMPTIONS: dict[str, frozenset[FieldPath]] = {
    "IC-9700": _DUAL_RX_SUB_EXEMPTIONS,
    "IC-7110": _DUAL_RX_SUB_EXEMPTIONS,
    # MOR-5759 A2: CI-V 07/08 select the VFO/memory state but no documented
    # read exists on these radios, so there is nothing prime_unobserved
    # could ask for — the fields are populated by the command's own ACK.
    **{
        model: frozenset(
            {
                FieldPath.global_("vfo", "last_commanded_source"),
                FieldPath.global_("vfo", "last_recalled_group"),
                FieldPath.global_("vfo", "last_recalled_channel"),
            }
        )
        for model in ("IC-7300", "IC-705", "IC-7610", "IC-7300MK2", "IC-905")
    },
}


# --- Cadence classes -------------------------------------------------------
# Longest a class of field may lag the front panel, in seconds. The class
# MEMBERSHIP lives in the production registry since MOR-2574 step 1 --
# ``rigplane.core.state_pipeline_contracts`` exports the name sets -- so
# this file reads the sets and keeps no second copy of them. The BOUNDS
# below are literals of the owner's rulings, not reads of the production
# table: these tests guard that table, so raising a production constant
# must go red here.

#: Continuously-moving readings the profile declares ``stream_like``
#: (owner ruling 2026-09-07; 0.4s is IC-7300's cadence after the S-meter
#: gave 2.5 q/s back to fund the panel tier below).
_STREAM_METER_MAX_CADENCE_SECONDS = 0.4
#: Facts that move while the operator tunes or keys (owner ruling
#: 2026-09-07).
_LIVE_MAX_CADENCE_SECONDS = 1.0
#: Everything the operator reaches by turning a knob or opening a menu.
#: The owner's single threshold for a panel change reaching the web
#: (ruling of 2026-09-07).
_OPERATOR_SET_MAX_CADENCE_SECONDS = 5.0

#: The ten panel knobs the owner's ruling named, on the one rig it named.
_IC7300_PANEL_KNOB_PATHS = (
    FieldPath.active("main", "freq_mode", "filter_width"),
    FieldPath.global_("operator_controls", "rit_freq"),
    FieldPath.receiver("main", "operator_controls", "manual_notch_width"),
    FieldPath.receiver("main", "operator_controls", "nb_level"),
    FieldPath.receiver("main", "operator_controls", "notch_filter"),
    FieldPath.receiver("main", "operator_controls", "nr_level"),
    FieldPath.receiver("main", "operator_controls", "pbt_inner"),
    FieldPath.receiver("main", "operator_controls", "pbt_outer"),
    FieldPath.receiver("main", "operator_toggles", "auto_notch"),
    FieldPath.receiver("main", "operator_toggles", "manual_notch"),
)

#: The menu settings that stay on-demand: reached by
#: ``AcquisitionScheduler.prime_unobserved`` and refreshed by their own
#: command response, never by a cadence read.
_IC7300_ON_DEMAND_PATHS = (
    FieldPath.active("main", "freq_mode", "data_mode"),
    FieldPath.active("main", "freq_mode", "filter_num"),
    FieldPath.global_("operator_controls", "break_in"),
    FieldPath.global_("operator_controls", "break_in_delay"),
    FieldPath.global_("operator_controls", "cw_pitch"),
    FieldPath.global_("operator_controls", "key_speed"),
    FieldPath.global_("operator_controls", "vox_delay"),
    FieldPath.global_("tx_state", "monitor_on"),
    FieldPath.global_("tx_state", "rit_on"),
    FieldPath.global_("tx_state", "rit_tx"),
    FieldPath.global_("tx_state", "vox_on"),
    FieldPath.receiver("main", "operator_controls", "agc_time_constant"),
    FieldPath.receiver("main", "operator_controls", "filter_shape"),
    FieldPath.receiver("main", "operator_controls", "tone_freq"),
    FieldPath.receiver("main", "operator_controls", "tsql_freq"),
    FieldPath.receiver("main", "operator_toggles", "twin_peak_filter"),
)


def _write_toml(tmp_path: Path, content: str, name: str = "test.toml") -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(content))
    return path


def _minimal_state_acquisition_toml(state_acquisition: str) -> str:
    return f"""
    [radio]
    id = "policy_schema_test"
    model = "POLICY-SCHEMA-TEST"
    civ_addr = 0x94
    receiver_count = 1
    has_lan = true
    has_wifi = false

    [capabilities]
    features = ["audio"]

    [modes]
    list = ["USB"]

    [filters]
    list = ["FIL1"]

    [vfo]
    scheme = "ab"

    {state_acquisition}
    """


def test_radio_acquisition_profile_serializes_capabilities_and_policy() -> None:
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    s_meter = FieldPath.receiver("main", "meters", "s_meter")
    profile = RadioAcquisitionProfile(
        provider="icom_civ",
        capabilities=(
            FieldCapability(
                path=freq,
                unsolicited_push=True,
                polling=True,
                command_response_observable=True,
                supported_controls=("set_freq",),
            ),
            FieldCapability(path=s_meter, polling=True, stream_like=True),
        ),
        default_policy=AcquisitionPolicy(
            cadence_seconds=2.0,
            freshness_ttl_seconds=6.0,
            reconciliation_priority="unsolicited",
            adaptive_decay=AdaptiveDecayPolicy(
                enabled=True,
                idle_multiplier=4.0,
                max_cadence_seconds=30.0,
            ),
            meter_coalescing=MeterCoalescingPolicy(window_seconds=0.2),
            external_cat_pause="pause_polling",
        ),
    )

    payload = json.loads(json.dumps(profile.to_dict()))
    restored = RadioAcquisitionProfile.from_dict(payload)

    assert restored == profile
    assert restored.capability_for(freq).can_poll is True
    assert restored.capability_for(s_meter).stream_like is True
    # freq_hz is pollable with no own entry, so policy_for resolves it to
    # its live class policy (MOR-2574 step 2); the round trip must agree
    # with the original profile's resolution.
    assert restored.policy_for(freq) == profile.policy_for(freq)


def test_invalid_capability_and_policy_combinations_are_rejected() -> None:
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    meter = FieldPath.receiver("main", "meters", "s_meter")

    with pytest.raises(ValueError, match="unavailable fields cannot be acquired"):
        FieldCapability(
            path=freq,
            availability=FieldAvailability.UNSUPPORTED,
            polling=True,
        )

    with pytest.raises(ValueError, match="stream_like fields must be meters"):
        FieldCapability(path=freq, stream_like=True)

    with pytest.raises(ValueError, match="freshness_ttl_seconds"):
        AcquisitionPolicy(cadence_seconds=5.0, freshness_ttl_seconds=2.0)

    with pytest.raises(ValueError, match="meter_coalescing requires meter fields"):
        RadioAcquisitionProfile(
            provider="icom_civ",
            capabilities=(FieldCapability(path=freq, polling=True),),
            field_policies={
                freq: AcquisitionPolicy(
                    cadence_seconds=1.0,
                    freshness_ttl_seconds=2.0,
                    meter_coalescing=MeterCoalescingPolicy(window_seconds=0.1),
                )
            },
        )

    RadioAcquisitionProfile(
        provider="icom_civ",
        capabilities=(FieldCapability(path=meter, polling=True, stream_like=True),),
        field_policies={
            meter: AcquisitionPolicy(
                cadence_seconds=0.2,
                freshness_ttl_seconds=1.0,
                meter_coalescing=MeterCoalescingPolicy(window_seconds=0.1),
            )
        },
    )


def test_schema_from_dict_rejects_unknown_and_coerced_values() -> None:
    freq = "receiver.main.active.freq_mode.freq_hz"

    with pytest.raises(ValueError, match="unknown keys.*pollin"):
        FieldCapability.from_dict({"path": freq, "pollin": True})

    with pytest.raises(ValueError, match="polling must be a bool"):
        FieldCapability.from_dict({"path": freq, "polling": "false"})

    with pytest.raises(ValueError, match="startupRequired must be a bool"):
        FieldCapability.from_dict({"path": freq, "startupRequired": "false"})

    with pytest.raises(
        ValueError, match="supportedControls must be a sequence of strings"
    ):
        FieldCapability.from_dict({"path": freq, "supportedControls": "set_freq"})

    with pytest.raises(
        ValueError, match="supportedControls must be a sequence of strings"
    ):
        FieldCapability.from_dict({"path": freq, "supportedControls": [1]})

    with pytest.raises(ValueError, match="cadenceSeconds must be a number"):
        AcquisitionPolicy.from_dict({"cadenceSeconds": "1.0"})

    with pytest.raises(ValueError, match="enabled must be a bool"):
        AcquisitionPolicy.from_dict(
            {
                "adaptiveDecay": {
                    "enabled": "false",
                    "idleMultiplier": 2.0,
                }
            }
        )

    with pytest.raises(ValueError, match="provider must be a string"):
        RadioAcquisitionProfile.from_dict({"provider": 123})

    with pytest.raises(ValueError, match="tx_only must be a bool"):
        AcquisitionPolicy(cadence_seconds=1.0, freshness_ttl_seconds=2.0, tx_only="yes")  # type: ignore[arg-type]


def test_acquisition_policy_tx_only_defaults_false_and_round_trips() -> None:
    """MOR-1485: ``tx_only`` defaults false and survives a to_dict/from_dict trip."""

    default_policy = AcquisitionPolicy()
    assert default_policy.tx_only is False

    tx_only_policy = AcquisitionPolicy(
        cadence_seconds=1.0,
        freshness_ttl_seconds=2.0,
        tx_only=True,
    )
    payload = json.loads(json.dumps(tx_only_policy.to_dict()))
    assert payload["txOnly"] is True
    restored = AcquisitionPolicy.from_dict(payload)
    assert restored == tx_only_policy
    assert restored.tx_only is True


def test_field_capability_startup_required_defaults_true_and_round_trips() -> None:
    path = FieldPath.global_("slow_state", "scope_mode")

    default_capability = FieldCapability(path=path)
    assert default_capability.startup_required is True

    startup_optional = FieldCapability(
        path=path,
        polling=True,
        startup_required=False,
    )
    payload = json.loads(json.dumps(startup_optional.to_dict()))
    assert payload["startupRequired"] is False
    restored = FieldCapability.from_dict(payload)
    assert restored == startup_optional
    assert restored.startup_required is False


def test_field_capability_direct_construction_rejects_coerced_controls() -> None:
    freq = FieldPath.active("main", "freq_mode", "freq_hz")

    with pytest.raises(
        ValueError, match="supported_controls must be a sequence of strings"
    ):
        FieldCapability(path=freq, supported_controls="set_freq")

    with pytest.raises(
        ValueError, match="supported_controls must be a sequence of strings"
    ):
        FieldCapability(path=freq, supported_controls=cast(tuple[str, ...], (123,)))


def test_missing_and_unsupported_capabilities_are_explicitly_unavailable() -> None:
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    power = FieldPath.global_("tx_state", "power_on")
    profile = RadioAcquisitionProfile(
        provider="external_rigctld",
        capabilities=(
            FieldCapability(
                path=power,
                availability=FieldAvailability.UNSUPPORTED,
                diagnostic="Hamlib model does not expose power control",
            ),
        ),
    )

    missing = profile.capability_for(freq)
    unsupported = profile.capability_for(power)

    assert missing.availability is FieldAvailability.UNKNOWN
    assert missing.can_poll is False
    assert "missing capability metadata" in missing.diagnostic
    assert unsupported.availability is FieldAvailability.UNSUPPORTED
    assert unsupported.can_poll is False
    assert profile.pollable_paths() == ()


def test_loader_parses_x6200_like_tuning_policy_without_delivery_branches(
    tmp_path: Path,
) -> None:
    toml = """
    [radio]
    id = "x6200_like"
    model = "X6200-LIKE"
    civ_addr = 0xA4
    receiver_count = 1
    has_lan = false
    has_wifi = true

    [capabilities]
    features = ["audio", "meters"]

    [modes]
    list = ["USB"]

    [filters]
    list = ["FIL1"]

    [vfo]
    scheme = "ab"

    [[freq_ranges.ranges]]
    label = "HF"
    start_hz = 100000
    end_hz = 54000000

    [commands]
    get_freq = [0x03]
    set_freq = [0x05]
    get_mode = [0x04]
    set_mode = [0x06]
    get_selected_mode = [0x26, 0x00]
    set_selected_mode = [0x26, 0x00]

    [state_acquisition]
    provider = "xiegu_civ"
    default_cadence_seconds = 2.0
    default_freshness_ttl_seconds = 8.0
    default_reconciliation_priority = "poll"
    external_cat_pause = "pause_polling"

    [state_acquisition.capabilities]
    polling_only = [
        "receiver.main.active.freq_mode.freq_hz",
        "receiver.main.active.freq_mode.mode",
    ]
    command_response_observable = [
        "receiver.main.active.freq_mode.freq_hz",
        "receiver.main.active.freq_mode.mode",
    ]
    supported_controls = [
        "receiver.main.active.freq_mode.freq_hz",
        "receiver.main.active.freq_mode.mode",
    ]

    [state_acquisition.field_policies."receiver.main.active.freq_mode.mode"]
    cadence_seconds = 1.0
    freshness_ttl_seconds = 4.0
    reconciliation_priority = "command_response"
    external_cat_pause = "pause_polling"
    """

    profile = load_rig(_write_toml(tmp_path, toml)).to_profile()
    policy = profile.state_acquisition
    mode = FieldPath.active("main", "freq_mode", "mode")

    assert policy is not None
    assert policy.provider == "xiegu_civ"
    assert policy.capability_for(mode).command_response_observable is True
    assert policy.policy_for(mode).reconciliation_priority == "command_response"
    assert profile.set_mode_via_selected is True


def test_loader_parses_tx_only_field_policy_flag(tmp_path: Path) -> None:
    """MOR-1485: ``tx_only = true`` in a field_policies table parses through."""

    toml = _minimal_state_acquisition_toml(
        """
        [state_acquisition]
        provider = "icom_civ"
        default_cadence_seconds = 2.0
        default_freshness_ttl_seconds = 8.0

        [state_acquisition.capabilities]
        polling_only = ["global.meters.power"]

        [state_acquisition.field_policies."global.meters.power"]
        cadence_seconds = 1.0
        freshness_ttl_seconds = 2.0
        tx_only = true
        """
    )

    profile = load_rig(_write_toml(tmp_path, toml)).to_profile()
    policy = profile.state_acquisition
    power = FieldPath.global_("meters", "power")

    assert policy is not None
    assert policy.policy_for(power).tx_only is True
    # A path with no field_policies override must not silently inherit
    # tx_only=True from some other field's override.
    assert policy.default_policy.tx_only is False


def test_loader_parses_startup_optional_capability(tmp_path: Path) -> None:
    path_text = "scope_controls.global.display.mode"
    toml = _minimal_state_acquisition_toml(
        f"""
        [state_acquisition]
        provider = "icom_civ"

        [state_acquisition.capabilities]
        polling_only = ["{path_text}"]
        startup_optional = ["{path_text}"]
        """
    )

    profile = load_rig(_write_toml(tmp_path, toml)).to_profile()
    acquisition = profile.state_acquisition
    path = FieldPath.parse(path_text)

    assert acquisition is not None
    capability = acquisition.capability_for(path)
    assert capability.polling is True
    assert capability.startup_required is False


def test_loader_rejects_startup_optional_path_without_acquisition_route(
    tmp_path: Path,
) -> None:
    path_text = "scope_controls.global.display.mode"
    toml = _minimal_state_acquisition_toml(
        f"""
        [state_acquisition]
        provider = "icom_civ"

        [state_acquisition.capabilities]
        startup_optional = ["{path_text}"]
        """
    )

    with pytest.raises(RigLoadError, match="must also be declared acquisitive"):
        load_rig(_write_toml(tmp_path, toml))


def test_loader_rejects_polling_unsupported_fields(tmp_path: Path) -> None:
    toml = """
    [radio]
    id = "bad_policy"
    model = "BAD-POLICY"
    civ_addr = 0x94
    receiver_count = 1
    has_lan = true
    has_wifi = false

    [capabilities]
    features = ["audio"]

    [modes]
    list = ["USB"]

    [filters]
    list = ["FIL1"]

    [vfo]
    scheme = "ab"

    [state_acquisition.capabilities]
    polling_only = ["global.tx_state.power_on"]
    unsupported = ["global.tx_state.power_on"]
    """

    with pytest.raises(RigLoadError, match="global.tx_state.power_on"):
        load_rig(_write_toml(tmp_path, toml))


def test_loader_rejects_unknown_state_acquisition_keys(
    tmp_path: Path,
) -> None:
    cases: tuple[tuple[str, str], ...] = (
        (
            """
            [state_acquisition]
            provider = "profile"
            default_cadence_seconds = 1.0
            default_freshness_ttl_seconds = 3.0
            cadance_seconds = 99.0
            """,
            r"\[state_acquisition\].*unknown key.*cadance_seconds",
        ),
        (
            """
            [state_acquisition.capabilities]
            polling = ["receiver.main.active.freq_mode.freq_hz"]
            """,
            r"\[state_acquisition.capabilities\].*unknown key.*polling",
        ),
        (
            """
            [state_acquisition.field_policies."receiver.main.active.freq_mode.freq_hz"]
            cadance_seconds = 99.0
            """,
            r"\[state_acquisition.field_policies.receiver.main.active.freq_mode.freq_hz\].*unknown key.*cadance_seconds",
        ),
    )

    for index, (state_acquisition, message) in enumerate(cases):
        with pytest.raises(RigLoadError, match=message):
            load_rig(
                _write_toml(
                    tmp_path,
                    _minimal_state_acquisition_toml(state_acquisition),
                    name=f"unknown-{index}.toml",
                )
            )


def test_loader_rejects_coerced_state_acquisition_values(
    tmp_path: Path,
) -> None:
    cases: tuple[tuple[str, str], ...] = (
        (
            """
            [state_acquisition]
            adaptive_decay = "false"
            adaptive_decay_idle_multiplier = 2.0
            """,
            r"\[state_acquisition\].*adaptive_decay must be a bool",
        ),
        (
            """
            [state_acquisition]
            default_cadence_seconds = "1.0"
            """,
            r"\[state_acquisition\].*default_cadence_seconds must be a number",
        ),
        (
            """
            [state_acquisition.field_policies."receiver.main.active.freq_mode.freq_hz"]
            cadence_seconds = "1.0"
            """,
            r"\[state_acquisition.field_policies.receiver.main.active.freq_mode.freq_hz\].*cadence_seconds must be a number",
        ),
        (
            """
            [state_acquisition.field_policies."receiver.main.active.freq_mode.freq_hz"]
            reason = 1
            """,
            r"\[state_acquisition.field_policies.receiver.main.active.freq_mode.freq_hz\].*reason must be a string",
        ),
    )

    for index, (state_acquisition, message) in enumerate(cases):
        with pytest.raises(RigLoadError, match=message):
            load_rig(
                _write_toml(
                    tmp_path,
                    _minimal_state_acquisition_toml(state_acquisition),
                    name=f"coerced-{index}.toml",
                )
            )


def test_loader_accepts_a_string_reason_on_a_field_policy(tmp_path: Path) -> None:
    """MOR-2590: ``reason`` loads and leaves the resolved policy unchanged."""

    section = """
        [state_acquisition]
        provider = "icom_civ"

        [state_acquisition.capabilities]
        polling_only = ["global.meters.power"]

        [state_acquisition.field_policies."global.meters.power"]
        cadence_seconds = 1.0
        freshness_ttl_seconds = 2.0
        tx_only = true
        """
    power = FieldPath.global_("meters", "power")
    policies = []
    for index, extra in enumerate(("", 'reason = "why this override exists"')):
        toml = _minimal_state_acquisition_toml(section + "        " + extra + "\n")
        profile = load_rig(
            _write_toml(tmp_path, toml, name=f"reason-{index}.toml")
        ).to_profile()
        assert profile.state_acquisition is not None
        policies.append(profile.state_acquisition.policy_for(power))

    assert policies[1] == policies[0]
    assert policies[1].cadence_seconds == 1.0


def test_known_profiles_load_with_state_acquisition_compatibility() -> None:
    profiles = {rig.model: rig.to_profile() for rig in discover_rigs(RIGS_DIR).values()}

    for expected in ("IC-7300", "IC-7610", "FTX-1", "X6200"):
        assert expected in profiles
        assert profiles[expected].state_acquisition is not None

    x6200 = get_radio_profile("X6200")
    mode = FieldPath.active("main", "freq_mode", "mode")
    assert x6200.state_acquisition is not None
    assert x6200.state_acquisition.policy_for(mode).reconciliation_priority == (
        "command_response"
    )


def test_command_response_observable_fields_are_reachable_by_prime_or_poll() -> None:
    """R36b gates the web listener on every declared field observed once.

    A ``command_response_observable`` field with a non-polling capability
    (``polling=False``) is primed only by
    ``AcquisitionScheduler.prime_unobserved``, which iterates
    ``field_policies`` (see that method's docstring). Every such field must
    be in ``polling_only`` (``capability.polling``) or ``field_policies``,
    except the named exemptions above.
    """

    failures: list[str] = []
    for model, rig in discover_rigs(RIGS_DIR).items():
        profile = rig.to_profile()
        acquisition = profile.state_acquisition
        if acquisition is None:
            continue
        exempt = _UNPRIMABLE_COMMAND_RESPONSE_EXEMPTIONS.get(model, frozenset())
        for capability in acquisition.capabilities:
            if not capability.command_response_observable:
                continue
            if capability.polling:
                continue
            if capability.path in acquisition.field_policies:
                continue
            if capability.path in exempt:
                continue
            failures.append(f"{model}: {capability.path}")

    assert not failures, (
        "command_response_observable field(s) with no polling_only or "
        "field_policies coverage (never primable) and not in "
        f"_UNPRIMABLE_COMMAND_RESPONSE_EXEMPTIONS: {sorted(failures)}"
    )


def test_known_profiles_stream_like_meters_use_fast_non_decaying_policies() -> None:
    for model in ("IC-7300", "IC-7610", "FTX-1", "X6200"):
        profile = get_radio_profile(model)
        acquisition = profile.state_acquisition
        assert acquisition is not None
        assert acquisition.default_policy.meter_coalescing is not None

        stream_like = tuple(
            capability
            for capability in acquisition.capabilities
            if capability.stream_like
        )
        assert stream_like

        for capability in stream_like:
            policy = acquisition.policy_for(capability.path)
            assert policy.cadence_seconds is not None
            assert policy.cadence_seconds <= _STREAM_METER_MAX_CADENCE_SECONDS
            assert policy.freshness_ttl_seconds is not None
            # MOR-334 (s_meter stuck-low): a streaming meter's freshness TTL must
            # EXCEED its own cadence so the field stays FRESH between live
            # arrivals (otherwise it decays to stale between every sample and
            # floors to S0 on the LCD layout). It must also stay fast-expiring
            # relative to slow controls so a genuinely stopped stream is detected
            # promptly. Bound it well below the slow-control TTLs (>= 8.0s) while
            # comfortably above the streaming cadence.
            assert policy.cadence_seconds < policy.freshness_ttl_seconds
            assert policy.freshness_ttl_seconds <= 2.0
            assert policy.adaptive_decay.enabled is False
            assert policy.meter_coalescing is not None
            assert (
                policy.meter_coalescing.window_seconds
                == acquisition.default_policy.meter_coalescing.window_seconds
            )


def _cadence_class(
    path: FieldPath,
    capability: FieldCapability,
) -> tuple[str, float] | None:
    """Name the cadence class a path belongs to, or ``None`` if unclassified.

    The membership comes from the production registry (MOR-2574 step 1):
    ``LIVE_FIELD_NAMES``, ``PANEL_ADJUSTABLE_FIELD_NAMES`` and
    ``ON_DEMAND_FIELD_NAMES`` in ``rigplane.core.state_pipeline_contracts``.
    """

    if capability.stream_like:
        return ("stream meter", _STREAM_METER_MAX_CADENCE_SECONDS)
    if path.scope is FieldScope.SCOPE_CONTROLS:
        # The spectrum-scope display settings share several names with radio
        # state (``mode``, ``span``, ``speed``) and are not what any class
        # below is about. No ruling covers them; they stay unclassified.
        return None
    if path.name in LIVE_FIELD_NAMES:
        return ("live", _LIVE_MAX_CADENCE_SECONDS)
    if path.name in PANEL_ADJUSTABLE_FIELD_NAMES:
        return ("panel-adjustable", _OPERATOR_SET_MAX_CADENCE_SECONDS)
    if path.name in ON_DEMAND_FIELD_NAMES:
        return ("on-demand", _OPERATOR_SET_MAX_CADENCE_SECONDS)
    return None


def test_field_policies_obey_their_cadence_class_not_their_rig() -> None:
    """One bound per class, applied to every path with its own field_policies entry.

    Owner ruling (2026-09-07): a field's cadence follows what the field is,
    not which radio it sits on. Each class constant above is the longest the
    web may lag a front-panel change for the fields in it; a profile may poll
    faster, and going slower needs a measured budget for that link.

    This gate only checks a path that carries its own ``field_policies``
    entry, because it walks ``field_policies.items()``. A pollable path
    with no entry of its own resolves to its acquisition class's policy
    since MOR-2574 step 2 — bounded by
    ``test_unowned_pollable_paths_resolve_to_their_class_policy`` below —
    so it can no longer sit on an out-of-class inherited default. A profile
    that declares no ``field_policies`` at all makes no per-field cadence
    claim — every path resolves by class — so it is skipped; ``checked ==
    {...}`` below pins which profiles were walked, not that every classified
    path on each one carries its own entry. A classified path whose
    capability is not pollable is the on-demand shape instead: nothing
    re-reads it on a cadence, so it must carry no expiry.
    """

    checked: set[str] = set()
    failures: list[str] = []
    for model, rig in sorted(discover_rigs(RIGS_DIR).items()):
        acquisition = rig.to_profile().state_acquisition
        if acquisition is None or not acquisition.field_policies:
            continue
        checked.add(model)
        for path, policy in sorted(
            acquisition.field_policies.items(), key=lambda item: str(item[0])
        ):
            capability = acquisition.capability_for(path)
            classified = _cadence_class(path, capability)
            if classified is None:
                continue
            class_name, bound = classified
            if not capability.can_poll:
                if policy.freshness_ttl_seconds is not None:
                    failures.append(
                        f"{model}: {path} ({class_name}) is not pollable yet "
                        f"expires after {policy.freshness_ttl_seconds}s"
                    )
                continue
            cadence = policy.cadence_seconds
            if cadence is None or cadence > bound:
                failures.append(
                    f"{model}: {path} ({class_name}) cadence={cadence}s "
                    f"exceeds the class bound of {bound}s"
                )

    assert not failures, f"field_policies entries outside their class: {failures}"
    assert checked == {
        "FT-991A",
        "FTX-1",
        "G7250",
        "IC-705",
        "IC-7110",
        "IC-7300",
        "IC-7300MK2",
        "IC-7610",
        "IC-905",
        "IC-9700",
        "X6200",
    }


def test_all_profiles_decay_ceiling_never_exceeds_freshness_limit() -> None:
    """MOR-2540: adaptive decay must never slow a field past its freshness window.

    For every pollable path on a CI-V acquisition profile, with adaptive decay
    enabled and a declared TTL, the effective maximum cadence — the base
    cadence widened no further than
    :func:`~rigplane.core.acquisition_scheduler.adaptive_cadence_limit` — must
    stay at or below ``TTL / FRESHNESS_DECAY_LIMIT_RATIO``. At origin/main the
    scheduler caps decay at ``max_cadence_seconds`` (30 s by profile default)
    with no TTL awareness, so an idle ``freq_hz`` (TTL 2.0 s) decays to 30 s
    and this walk fails, naming each profile and path; with the scheduler rule
    in place every profile passes with no profile edits. Only the CI-V
    acquisition providers (``icom_civ`` / ``xiegu_civ``) route through
    ``AcquisitionScheduler.record_acquisition_result``, where the decay rule
    lives; the Yaesu CAT path does not.
    """

    failures: list[str] = []
    checked: set[str] = set()
    for model, rig in sorted(discover_rigs(RIGS_DIR).items()):
        acquisition = rig.to_profile().state_acquisition
        if acquisition is None:
            continue
        if not provider_uses_civ_acquisition(acquisition.provider):
            continue
        checked.add(model)
        for capability in sorted(acquisition.capabilities, key=lambda c: str(c.path)):
            if not capability.can_poll:
                continue
            policy = acquisition.policy_for(capability.path)
            if not policy.adaptive_decay.enabled:
                continue
            ttl = policy.freshness_ttl_seconds
            base = policy.cadence_seconds
            if ttl is None or base is None:
                continue
            limit = adaptive_cadence_limit(policy)
            effective_max = base if limit is None else max(base, limit)
            freshness_limit = ttl / FRESHNESS_DECAY_LIMIT_RATIO
            if effective_max > freshness_limit:
                failures.append(
                    f"{model}: {capability.path} (base {base}s, decay ceiling "
                    f"{limit}s) exceeds freshness limit {freshness_limit}s"
                )

    assert not failures, f"decay exceeds freshness window: {failures}"
    assert checked == {
        "G7250",
        "IC-705",
        "IC-7110",
        "IC-7300",
        "IC-7300MK2",
        "IC-7610",
        "IC-905",
        "IC-9700",
        "X6100",
        "X6200",
    }


# --- MOR-2574 step 1: shared acquisition classes ----------------------------


def test_every_capability_path_of_every_profile_has_a_registry_class() -> None:
    """Every capability path of every shipped profile is registry-covered.

    Walks the LOADED profiles (never a hand list): each declared capability
    path must resolve in ``DEFAULT_FIELD_REGISTRY`` and therefore carry a
    required ``acquisition_class``. A new profile path that escapes the
    registry fails here by name, before any scheduler step can rely on the
    class column.
    """

    failures: list[str] = []
    checked: set[str] = set()
    for model, rig in sorted(discover_rigs(RIGS_DIR).items()):
        acquisition = rig.to_profile().state_acquisition
        if acquisition is None:
            continue
        checked.add(model)
        for capability in sorted(acquisition.capabilities, key=lambda c: str(c.path)):
            try:
                spec = DEFAULT_FIELD_REGISTRY.require(capability.path)
            except KeyError:
                failures.append(f"{model}: {capability.path} is not registered")
                continue
            expected = acquisition_class_for_path(capability.path)
            if spec.acquisition_class is not expected:
                failures.append(
                    f"{model}: {capability.path} carries "
                    f"{spec.acquisition_class.value}, derived {expected.value}"
                )

    assert not failures, f"capability paths without a registry class: {failures}"
    assert checked == {
        "FT-991A",
        "FTX-1",
        "G7250",
        "IC-705",
        "IC-7110",
        "IC-7300",
        "IC-7300MK2",
        "IC-7610",
        "IC-905",
        "IC-9700",
        "X6100",
        "X6200",
    }


def test_registry_specs_carry_the_derived_acquisition_class() -> None:
    """The registry builders fill the class column via the derivation.

    Every ``FieldSpec`` in ``DEFAULT_FIELD_REGISTRY`` must carry exactly
    what ``acquisition_class_for_path`` derives for its path, so a spec
    hand-built with a mismatched class cannot slip in.
    """

    mismatches = [
        f"{spec.path}: {spec.acquisition_class.value}"
        f" != {acquisition_class_for_path(spec.path).value}"
        for spec in DEFAULT_FIELD_REGISTRY.fields
        if spec.acquisition_class is not acquisition_class_for_path(spec.path)
    ]
    assert not mismatches, mismatches


def test_tuner_status_polls_in_the_control_class() -> None:
    """The TUNE badge must clear within seconds of the tune ending.

    The end of a tune is radio-driven, so its visibility is the poll
    cadence. As a setting (10 s nominal, 30 s ceiling, held at the ceiling
    in TX) the badge cleared up to ~12 s late in RX on the IC-7300's
    stretched serial fit and up to 30 s late when the radio reported PTT
    during the tune. The control class (2 s nominal, 5 s ceiling, not
    held) bounds that lag.
    """

    assert (
        acquisition_class_for_path(
            FieldPath.global_("operator_controls", "tuner_status")
        )
        is AcquisitionClass.CONTROL
    )


def test_acquisition_class_table_is_the_owner_approved_literal() -> None:
    """The table is exactly the owner-approved 8-row table of MOR-2574.

    A literal second copy, on purpose (owner decisions of 2026-09-24 in
    MOR-2574): the owner-ruling tests must not take their limits from the
    production constants they guard, or raising a constant would stay
    green. Rows are (nominal, ceiling, polled_in, held_at_ceiling_in_tx);
    the literal order is the rank order, high -> low. MOR-2615 adds the
    second literal below: SETTING and MENU no longer expire by time while
    the link is healthy, so their TTL is None; every other class keeps
    ``max(2 x ceiling, ceiling + 0.7)``.
    """

    expected: dict[AcquisitionClass, tuple[float, float, AcquisitionPhase, bool]] = {
        AcquisitionClass.KEYING: (0.3, 0.5, AcquisitionPhase.BOTH, False),
        AcquisitionClass.TX_METER: (0.25, 1.0, AcquisitionPhase.TRANSMIT, False),
        AcquisitionClass.LIVE: (1.0, 1.0, AcquisitionPhase.BOTH, False),
        AcquisitionClass.METER: (0.3, 0.4, AcquisitionPhase.BOTH, False),
        AcquisitionClass.CONTROL: (2.0, 5.0, AcquisitionPhase.BOTH, False),
        AcquisitionClass.PANEL: (5.0, 10.0, AcquisitionPhase.BOTH, False),
        AcquisitionClass.SETTING: (10.0, 30.0, AcquisitionPhase.BOTH, True),
        AcquisitionClass.MENU: (30.0, 60.0, AcquisitionPhase.BOTH, True),
    }
    expected_no_expiry = frozenset({AcquisitionClass.SETTING, AcquisitionClass.MENU})

    assert tuple(ACQUISITION_CLASS_TABLE) == tuple(expected)
    # The enum docstring says definition order is the ranking, and the fit
    # walks the table's order reversed: pin the enum to the literal's key
    # order too, so a member swap or a new member with no row goes red.
    assert tuple(AcquisitionClass) == tuple(expected)
    for klass, (nominal, ceiling, polled_in, held) in expected.items():
        policy = ACQUISITION_CLASS_TABLE[klass]
        assert policy.nominal_cadence_seconds == nominal, klass
        assert policy.ceiling_cadence_seconds == ceiling, klass
        assert policy.polled_in is polled_in, klass
        assert policy.held_at_ceiling_in_tx is held, klass
        assert policy.expires_by_time is (klass not in expected_no_expiry), klass
        if klass in expected_no_expiry:
            assert policy.freshness_ttl_seconds is None, klass
        else:
            assert policy.freshness_ttl_seconds == max(2.0 * ceiling, ceiling + 0.7), (
                klass
            )


def test_fit_to_budget_stretches_the_lowest_class_first_within_ceilings() -> None:
    """Menu stretches to its ceiling before setting moves; live never moves.

    Demand: one live field (1.0 q/s), twenty settings (2.0 q/s) and ten
    menu reads (0.333 q/s) -- 3.333 q/s nominal against a 2.0 q/s limit
    (budget 4.0, margin 0.5). Menu alone cannot close the gap (0.167 q/s
    at its ceiling), so setting stretches next, to exactly the cadence
    that closes on the limit; live keeps its nominal cadence.
    """

    fit = fit_to_budget(
        {
            AcquisitionClass.LIVE: 1,
            AcquisitionClass.SETTING: 20,
            AcquisitionClass.MENU: 10,
        },
        budget_hz=4.0,
        margin=0.5,
        tx=False,
    )

    assert fit.fits is True
    assert fit.demand_hz == pytest.approx(2.0)
    ceilings = ACQUISITION_CLASS_TABLE[AcquisitionClass.MENU].ceiling_cadence_seconds
    assert fit.effective_cadence_seconds[AcquisitionClass.MENU] == ceilings
    assert fit.effective_cadence_seconds[AcquisitionClass.SETTING] == pytest.approx(
        24.0
    )
    assert fit.effective_cadence_seconds[AcquisitionClass.LIVE] == pytest.approx(1.0)


def test_fit_to_budget_reports_no_fit_when_ceilings_cannot_close_the_gap() -> None:
    """When even the ceilings overshoot, every stretched class sits at its ceiling."""

    fit = fit_to_budget(
        {AcquisitionClass.METER: 100},
        budget_hz=10.0,
        margin=1.0,
        tx=False,
    )

    assert fit.fits is False
    assert (
        fit.effective_cadence_seconds[AcquisitionClass.METER]
        == ACQUISITION_CLASS_TABLE[AcquisitionClass.METER].ceiling_cadence_seconds
    )
    assert fit.demand_hz == pytest.approx(100 / 0.4)


def test_fit_to_budget_applies_the_tx_window_rules() -> None:
    """TX-only classes are absent in receive; held classes start at their ceiling in TX.

    The slack case is the one that tells the two apart: ``{SETTING: 3,
    LIVE: 1}`` sits far under the 10 q/s budget in either window, so
    nothing stretches, and the setting cadence IS the start cadence —
    its nominal 10.0s in receive, its held ceiling 30.0s in TX. Dropping
    the held-at-ceiling-in-TX condition would leave 10.0s in both windows
    and fail the 30.0s assertion.
    """

    # Slack, receive: no stretch, settings at their nominal 10.0s.
    slack_receive = fit_to_budget(
        {AcquisitionClass.SETTING: 3, AcquisitionClass.LIVE: 1},
        budget_hz=10.0,
        margin=1.0,
        tx=False,
    )
    assert slack_receive.fits is True
    assert slack_receive.effective_cadence_seconds[AcquisitionClass.SETTING] == (
        pytest.approx(10.0)
    )
    # Slack, TX: no stretch, settings held at their 30.0s ceiling.
    slack_transmit = fit_to_budget(
        {AcquisitionClass.SETTING: 3, AcquisitionClass.LIVE: 1},
        budget_hz=10.0,
        margin=1.0,
        tx=True,
    )
    assert slack_transmit.fits is True
    assert slack_transmit.effective_cadence_seconds[AcquisitionClass.SETTING] == (
        pytest.approx(30.0)
    )
    assert slack_transmit.effective_cadence_seconds[AcquisitionClass.LIVE] == (
        pytest.approx(1.0)
    )

    # Over budget in receive: TX-only classes are absent entirely.
    receive = fit_to_budget(
        {AcquisitionClass.TX_METER: 4, AcquisitionClass.SETTING: 10},
        budget_hz=0.5,
        margin=0.75,
        tx=False,
    )
    assert AcquisitionClass.TX_METER not in receive.effective_cadence_seconds
    assert receive.fits is True
    # The ten settings must land on the 0.375 q/s limit exactly:
    # 10 fields / (10 / 0.375) = 0.375 q/s.
    assert receive.effective_cadence_seconds[AcquisitionClass.SETTING] == (
        pytest.approx(10.0 / 0.375)
    )
    assert receive.demand_hz == pytest.approx(0.375)

    # Over budget in TX: the setting class starts held at its ceiling and
    # is never stretched past it: the two live fields alone (2.0 q/s
    # nominal, 2.1 q/s with the held settings) cannot close on the 2.0 q/s
    # limit, and live has no headroom either -- no fit, settings stay at
    # 30.0.
    transmit = fit_to_budget(
        {AcquisitionClass.SETTING: 3, AcquisitionClass.LIVE: 2},
        budget_hz=2.0,
        margin=1.0,
        tx=True,
    )
    assert transmit.fits is False
    assert transmit.effective_cadence_seconds[AcquisitionClass.SETTING] == (
        pytest.approx(30.0)
    )
    assert transmit.effective_cadence_seconds[AcquisitionClass.LIVE] == (
        pytest.approx(1.0)
    )


def test_fit_to_budget_reproduces_the_design_ic7610_lan_receive_figure() -> None:
    """The design's IC-7610 LAN receive figure, re-derived for the 10 ms gap.

    Class counts are computed here from the LOADED IC-7610 profile. The
    MOR-2574 headline measurement folded the panel knobs into the setting
    class, before the owner's 2026-09-24 decision gave the 2026-09-07
    panel set its own 5 s class; this test reproduces that fold (56
    setting fields, with ``tuner_status`` in the control class).
    MOR-2595 budgets 1 / 10 ms = 100 q/s, so the 75 q/s limit no longer
    stretches anything: setting stays at its 10 s nominal.
    The MOR-4795 squelch-open read adds one setting to this historical
    class fold. Its explicit cadence is covered by test_acquisition_budget_fit.
    The MOR-4876 antenna read adds one more field to the same fold.
    """

    acquisition = get_radio_profile("IC-7610").state_acquisition
    assert acquisition is not None
    counts: Counter[AcquisitionClass] = Counter()
    for capability in acquisition.capabilities:
        policy = acquisition.policy_for(capability.path)
        if not capability.can_poll or policy.cadence_seconds is None:
            continue
        counts[DEFAULT_FIELD_REGISTRY.require(capability.path).acquisition_class] += 1

    folded = dict(counts)
    folded[AcquisitionClass.SETTING] = folded.get(
        AcquisitionClass.SETTING, 0
    ) + folded.pop(AcquisitionClass.PANEL, 0)
    # LAN CI-V gap: runtime/radio.py ICOM_CIV_MIN_INTERVAL_MS default 10 ms.
    # The 9 ms round-trip estimate is below the gap, so the budget is 1/gap.
    lan_budget_hz = 1.0 / 0.010
    fit = fit_to_budget(
        folded,
        budget_hz=lan_budget_hz,
        margin=0.75,
        tx=False,
    )

    assert fit.fits is True
    assert fit.effective_cadence_seconds[AcquisitionClass.SETTING] == (
        pytest.approx(10.0)
    )
    assert fit.demand_hz == pytest.approx(23.9)


# --- MOR-2574 step 2: the loader-era class fallback --------------------------


def test_unowned_pollable_paths_resolve_to_their_class_policy() -> None:
    """MOR-2574 step 2: no pollable path inherits the profile default.

    ``policy_for`` resolves, for every shipped profile: an explicit
    ``field_policies`` entry wins, exactly as declared; a pollable path
    with no entry of its own gets exactly its acquisition class's policy
    (the class the registry's ``FieldSpec.acquisition_class`` column
    carries for the path); every other path — no capability, or none that
    can poll — keeps ``default_policy``, the pre-step-2 behaviour. So the
    paths whose cadence, TTL or ``tx_only`` changed against the old
    ``field_policies.get(path, default_policy)`` resolution are exactly
    the unowned pollable ones, and no explicit entry moved. The per-profile
    old -> new idle query rates this prints are recorded in the MOR-2576
    pull request, not pinned here.
    """

    for model, rig in sorted(discover_rigs(RIGS_DIR).items()):
        acquisition = rig.to_profile().state_acquisition
        if acquisition is None:
            continue
        changed: list[FieldPath] = []
        unowned: list[FieldPath] = []
        idle_old = 0.0
        idle_new = 0.0
        for capability in sorted(acquisition.capabilities, key=lambda c: str(c.path)):
            path = capability.path
            effective = acquisition.policy_for(path)
            inherited = acquisition.field_policies.get(
                path,
                acquisition.default_policy,
            )
            if path in acquisition.field_policies:
                assert effective == acquisition.field_policies[path], (model, path)
                continue
            if not capability.can_poll:
                assert effective == acquisition.default_policy, (model, path)
                continue
            unowned.append(path)
            assert effective == acquisition_policy_for_class(
                acquisition_class_for_path(path)
            ), (model, path)
            if (
                effective.cadence_seconds,
                effective.freshness_ttl_seconds,
                effective.tx_only,
            ) != (
                inherited.cadence_seconds,
                inherited.freshness_ttl_seconds,
                inherited.tx_only,
            ):
                changed.append(path)
            if inherited.cadence_seconds is not None and not inherited.tx_only:
                idle_old += 1.0 / inherited.cadence_seconds
            if effective.cadence_seconds is not None and not effective.tx_only:
                idle_new += 1.0 / effective.cadence_seconds
        assert changed == unowned, (model, changed, unowned)
        print(f"{model}: idle {idle_old:.3f} -> {idle_new:.3f} q/s")


def test_civ_observation_stamp_is_the_policy_ttl_on_every_pollable_path() -> None:
    """MOR-2576: one TTL source — the CI-V observation stamp is the policy TTL.

    ``CivRuntime._observation`` stamps every CI-V observation through
    ``_civ_rx._observation_max_age``. Since MOR-2574 step 2 that resolves
    through ``policy_for`` for every path the profile declares or polls,
    so the stamp must equal the resolved policy TTL on every pollable
    CI-V path, and — where the path resolves from the acquisition class
    table — the class TTL must cover at least two cadence intervals: a
    poll landing between polls can never already read stale (the B1
    defect: nb/nr and vd went stale before their next poll at the class
    cadence while the stamp still came from the rig-blind fallback table).
    MOR-2615: SETTING and MENU classes stamp ``None`` instead — no expiry
    while the link is healthy — so class-resolved paths with a ``None``
    stamp skip the two-interval check. Explicit entries keep exactly
    their declared TTL: the pre-existing under-2x declared pairs
    (MOR-2574's own finding, 23 on IC-7610 and 4 on IC-7300) are the step
    4-5 profile cleanup, not this gate.
    """

    failures: list[str] = []
    checked: set[str] = set()
    for model, rig in sorted(discover_rigs(RIGS_DIR).items()):
        profile = rig.to_profile()
        acquisition = profile.state_acquisition
        if acquisition is None or not provider_uses_civ_acquisition(
            acquisition.provider
        ):
            continue
        checked.add(model)
        for capability in sorted(acquisition.capabilities, key=lambda c: str(c.path)):
            if not capability.can_poll:
                continue
            path = capability.path
            policy = acquisition.policy_for(path)
            stamped = _observation_max_age(profile, path)
            if stamped != policy.freshness_ttl_seconds:
                failures.append(
                    f"{model}: {path} stamps {stamped}s, policy_for says "
                    f"{policy.freshness_ttl_seconds}s"
                )
            if path in acquisition.field_policies:
                continue
            if stamped is None:
                # MOR-2615: a class-resolved SETTING/MENU path never expires
                # by time; only an explicit field_policies TTL would stamp
                # a finite value here, and those paths continued above.
                continue
            cadence = policy.cadence_seconds
            if cadence is None or stamped < 2 * cadence:
                failures.append(
                    f"{model}: {path} (class-resolved) stamps {stamped}s for a "
                    f"{cadence}s cadence: under two intervals"
                )

    assert not failures, f"CI-V observation stamps off-policy: {failures}"
    assert checked == {
        "G7250",
        "IC-705",
        "IC-7110",
        "IC-7300",
        "IC-7300MK2",
        "IC-7610",
        "IC-905",
        "IC-9700",
        "X6100",
        "X6200",
    }


def test_ic7300_panel_knob_fields_are_polled_at_the_panel_class_cadence() -> None:
    """The ten knobs the ruling named must be cadence-polled, not on-demand.

    Left non-polling they sit in ``command_response_observable`` only, which
    ``AcquisitionScheduler._poll_cadence_groups`` skips -- a front-panel
    change would never reach the web until a command happened to touch the
    field, which is the case the 5.0s bound exists to close.
    """

    acquisition = get_radio_profile("IC-7300").state_acquisition
    assert acquisition is not None

    for path in _IC7300_PANEL_KNOB_PATHS:
        capability = acquisition.capability_for(path)
        assert capability.can_poll is True, f"{path} is not cadence-polled"
        assert path not in acquisition.field_policies, path
        policy = acquisition.policy_for(path)
        assert policy == acquisition_policy_for_class(acquisition_class_for_path(path))
        assert policy.cadence_seconds <= _OPERATOR_SET_MAX_CADENCE_SECONDS, path


def test_ic7300_supply_meter_ttls_clear_twice_their_cadence() -> None:
    """MOR-2425: ``id`` keeps a TTL at least twice its cadence; ``vd`` does not expire.

    ``id`` carries an explicit ``field_policies`` TTL (2.0 s over a 1.0 s
    cadence) because it is a TX_WINDOW meter that must retire promptly on
    dekey. ``vd`` is a class-resolved SETTING with no entry of its own, so
    since MOR-2615 it stamps ``None`` — no expiry while the link is
    healthy — and skips the two-interval check (the shared CI-V stamp gate
    above covers the same exemption).
    """

    acquisition = get_radio_profile("IC-7300").state_acquisition
    assert acquisition is not None

    vd = FieldPath.global_("meters", "vd")
    assert vd not in acquisition.field_policies
    assert acquisition.capability_for(vd).can_poll is True
    assert acquisition.policy_for(vd).freshness_ttl_seconds is None

    path = FieldPath.global_("meters", "id")
    policy = acquisition.policy_for(path)
    assert acquisition.capability_for(path).can_poll is True, path
    assert policy.freshness_ttl_seconds is not None
    assert policy.freshness_ttl_seconds >= 2 * policy.cadence_seconds, path


def test_ic7300_on_demand_fields_keep_the_never_ttl() -> None:
    """The menu settings stay on-demand: no cadence read, so no expiry."""

    acquisition = get_radio_profile("IC-7300").state_acquisition
    assert acquisition is not None

    for path in _IC7300_ON_DEMAND_PATHS:
        assert acquisition.capability_for(path).can_poll is False, path
        assert acquisition.policy_for(path).freshness_ttl_seconds is None, path

    never_ttl = {
        path
        for path, policy in acquisition.field_policies.items()
        if policy.freshness_ttl_seconds is None
    }
    assert never_ttl == set(_IC7300_ON_DEMAND_PATHS)


def test_ftx1_profile_declares_slow_control_policies_for_polling_adapter() -> None:
    ftx1 = get_radio_profile("FTX-1")
    assert ftx1.state_acquisition is not None

    af_level = FieldPath.receiver("main", "operator_controls", "af_level")
    squelch = FieldPath.receiver("sub", "operator_controls", "squelch")
    ptt = FieldPath.global_("tx_state", "ptt")

    assert ftx1.state_acquisition.capability_for(af_level).can_poll is True
    assert ftx1.state_acquisition.capability_for(squelch).can_poll is True
    assert ftx1.state_acquisition.capability_for(ptt).can_poll is True
    assert ftx1.state_acquisition.policy_for(af_level).freshness_ttl_seconds == 2.0
    assert ftx1.state_acquisition.policy_for(af_level).cadence_seconds == 1.0


def test_ftx1_tx_meters_are_declared_tx_only() -> None:
    """MOR-2425/T80b: YaesuCatPoller._emit_fast_observations (poller.py) only
    emits ALC/power/SWR/comp via ``poll_tx_meters`` while PTT observes true;
    the profile must say so for the startup gate that treats ``tx_only`` as
    profile-authoritative.
    """
    ftx1 = get_radio_profile("FTX-1")
    assert ftx1.state_acquisition is not None

    for path in (
        FieldPath.global_("meters", "alc"),
        FieldPath.global_("meters", "power"),
        FieldPath.global_("meters", "swr"),
        FieldPath.global_("meters", "comp"),
    ):
        assert ftx1.state_acquisition.policy_for(path).tx_only is True


def test_ftx1_drain_meters_poll_in_receive_at_the_slow_control_cadence() -> None:
    """MOR-2425/T147: VDD/IDD are declared, pollable, and NOT ``tx_only``.

    A read-only bench probe on 2026-09-08 got an answer to all ten ``RM7;``
    and all ten ``RM8;`` reads with the FTX-1 receiving, so these two carry
    neither ``tx_only`` nor an ``available_when`` clause -- unlike the four
    transmit meters above. They are read by
    ``YaesuObservationAdapter.poll_slow_controls``, so their cadence is the
    slow-control tier's 1.0s, the same number
    ``YaesuCatPoller._SLOW_INTERVAL`` carries, with the TTL at twice that.
    """
    ftx1 = get_radio_profile("FTX-1")
    assert ftx1.state_acquisition is not None
    acquisition = ftx1.state_acquisition

    af_level = FieldPath.receiver("main", "operator_controls", "af_level")
    for path in (
        FieldPath.global_("meters", "vd"),
        FieldPath.global_("meters", "id"),
    ):
        capability = acquisition.capability_for(path)
        policy = acquisition.policy_for(path)
        assert capability.can_poll is True, path
        # Not the stream-meter class: that class is bound to a fast cadence by
        # test_known_profiles_stream_like_meters_use_fast_non_decaying_policies.
        assert capability.stream_like is False, path
        assert policy.tx_only is False, path
        assert policy.available_when == (), path
        assert policy.cadence_seconds == 1.0, path
        assert policy.freshness_ttl_seconds == 2.0, path
        assert (
            policy.cadence_seconds == acquisition.policy_for(af_level).cadence_seconds
        )


def test_ic7300_profile_enrolls_exact_supported_observation_rows() -> None:
    profile = get_radio_profile("IC-7300")
    acquisition = profile.state_acquisition
    assert acquisition is not None
    assert acquisition.provider == "icom_civ"

    expected_pollable = {
        FieldPath.receiver("main", "operator_toggles", "dcd"),
        FieldPath.active("main", "freq_mode", "freq_hz"),
        FieldPath.active("main", "freq_mode", "mode"),
        FieldPath.unselected("main", "freq_mode", "freq_hz"),
        FieldPath.unselected("main", "freq_mode", "mode"),
        FieldPath.receiver("main", "meters", "s_meter"),
        FieldPath.receiver("main", "operator_controls", "af_level"),
        FieldPath.receiver("main", "operator_controls", "rf_gain"),
        FieldPath.receiver("main", "operator_controls", "squelch"),
        FieldPath.receiver("main", "operator_controls", "att"),
        FieldPath.receiver("main", "operator_controls", "preamp"),
        FieldPath.receiver("main", "operator_controls", "agc"),
        FieldPath.receiver("main", "operator_toggles", "nb"),
        FieldPath.receiver("main", "operator_toggles", "nr"),
        FieldPath.receiver("main", "operator_toggles", "ipplus"),
        FieldPath.global_("operator_controls", "power_level"),
        FieldPath.global_("tx_state", "compressor_on"),
        FieldPath.global_("operator_controls", "compressor_level"),
        FieldPath.global_("tx_state", "ptt"),
        FieldPath.global_("operator_controls", "tuner_status"),
        FieldPath.global_("tx_state", "split"),
        # MOR-2425 (owner ruling, 2026-09-07): the ten panel knobs, moved off
        # command_response-only membership -- see _IC7300_PANEL_KNOB_PATHS and
        # test_ic7300_panel_knob_fields_are_polled_at_the_panel_class_cadence.
        *_IC7300_PANEL_KNOB_PATHS,
        # MOR-1452: documented-readable 0x14 sub-commands (mic/monitor/VOX/
        # anti-VOX gain, docs/validation/cat-audits/ic7300.md) added to the
        # slow poll tier so the TX-aux panel stops showing a permanent "?".
        FieldPath.global_("operator_controls", "mic_gain"),
        FieldPath.global_("operator_controls", "monitor_gain"),
        FieldPath.global_("operator_controls", "vox_gain"),
        FieldPath.global_("operator_controls", "anti_vox_gain"),
        # MOR-1485: TX/PA meters. Statically pollable (the capability layer
        # doesn't know about runtime TX/RX gating).
        FieldPath.global_("meters", "power"),
        FieldPath.global_("meters", "swr"),
        FieldPath.global_("meters", "alc"),
        FieldPath.global_("meters", "comp"),
        FieldPath.global_("meters", "vd"),
        FieldPath.global_("meters", "id"),
        FieldPath.scope_control("display", "receiver"),
        FieldPath.scope_control("display", "dual"),
        FieldPath.scope_control("display", "mode"),
        FieldPath.scope_control("display", "span"),
        FieldPath.scope_control("display", "edge"),
        FieldPath.scope_control("display", "hold"),
        FieldPath.scope_control("display", "ref_db"),
        FieldPath.scope_control("display", "speed"),
        FieldPath.scope_control("display", "during_tx"),
        FieldPath.scope_control("display", "center_type"),
        FieldPath.scope_control("display", "vbw_narrow"),
        FieldPath.scope_control("display", "fixed_edge"),
    }

    assert set(acquisition.pollable_paths()) == expected_pollable
    assert all(
        acquisition.capability_for(path).availability is FieldAvailability.SUPPORTED
        for path in expected_pollable
    )
    for path in (
        FieldPath.global_("operator_controls", "power_level"),
        FieldPath.global_("tx_state", "compressor_on"),
        FieldPath.global_("operator_controls", "compressor_level"),
    ):
        assert acquisition.capability_for(path).command_response_observable is True

    # MOR-2593: no field_policies entry of their own, so each takes its
    # acquisition-class policy. The serial budget is the scheduler's fit,
    # tested in tests/test_acquisition_budget_fit.py.
    for path in (
        FieldPath.global_("operator_controls", "mic_gain"),
        FieldPath.global_("operator_controls", "monitor_gain"),
        FieldPath.global_("operator_controls", "vox_gain"),
        FieldPath.global_("operator_controls", "anti_vox_gain"),
        FieldPath.active("main", "freq_mode", "freq_hz"),
        FieldPath.active("main", "freq_mode", "mode"),
        FieldPath.receiver("main", "operator_controls", "rf_gain"),
        FieldPath.receiver("main", "operator_controls", "squelch"),
        FieldPath.global_("operator_controls", "tuner_status"),
        FieldPath.global_("operator_controls", "power_level"),
        FieldPath.global_("tx_state", "compressor_on"),
        FieldPath.global_("operator_controls", "compressor_level"),
        FieldPath.receiver("main", "operator_controls", "att"),
        FieldPath.receiver("main", "operator_controls", "preamp"),
        FieldPath.receiver("main", "operator_toggles", "ipplus"),
        FieldPath.global_("meters", "vd"),
    ):
        assert path not in acquisition.field_policies, path
        assert acquisition.policy_for(path) == acquisition_policy_for_class(
            acquisition_class_for_path(path)
        ), path
    assert (
        acquisition.policy_for(
            FieldPath.active("main", "freq_mode", "freq_hz")
        ).freshness_ttl_seconds
        < acquisition.default_policy.freshness_ttl_seconds
    )

    # The TX/PA meters poll only while PTT reads true (MOR-1485; id since
    # MOR-2593).
    assert {
        path
        for path in acquisition.pollable_paths()
        if acquisition.policy_for(path).tx_only
    } == {
        FieldPath.global_("meters", name)
        for name in ("power", "swr", "alc", "comp", "id")
    }
    dcd = FieldPath.receiver("main", "operator_toggles", "dcd")
    assert {
        path for path in expected_pollable if acquisition.policy_for(path).rx_only
    } == {dcd}
    assert acquisition.policy_for(dcd).cadence_seconds == 0.4
    assert acquisition.policy_for(dcd).freshness_ttl_seconds == 1.2

    assert (
        acquisition.capability_for(
            FieldPath.receiver("sub", "operator_controls", "af_level")
        ).availability
        is FieldAvailability.UNKNOWN
    )
    assert profile.cmd29_routes == frozenset()


# Ingress mappings that live as hardcoded command/sub branches in
# ``_observations_from_frame`` rather than one of its lookup dicts: rit_freq/
# rit_on/rit_tx (cmd 0x21), agc_time_constant (cmd 0x1A sub 0x04),
# filter_width (cmd 0x1A sub 0x03, profile-dependent decode), cw_pitch/
# key_speed (cmd 0x14, non-linear decode helpers), vox_delay (cmd 0x1A
# sub 0x05, 2-byte ctl-mem prefix rather than a plain sub byte), filter_num
# (cmd 0x26, a selector-form query so its query sub is always None -- MOR-2425)
# and data_mode (cmd 0x1A sub 0x06, MOR-2425). Kept as an explicit set -- not
# derivable from a dict import -- because the production code itself is
# branch-shaped there, not table-shaped; extend this set if a future field
# adds another such branch.
_HARDCODED_OBSERVABLE_FIELDS = {
    ("global", "operator_controls", "rit_freq"),
    ("global", "tx_state", "rit_on"),
    ("global", "tx_state", "rit_tx"),
    ("receiver", "operator_controls", "agc_time_constant"),
    ("receiver", "freq_mode", "filter_width"),
    ("global", "operator_controls", "cw_pitch"),
    ("global", "operator_controls", "key_speed"),
    ("global", "operator_controls", "vox_delay"),
    ("receiver", "freq_mode", "filter_num"),
    ("receiver", "freq_mode", "data_mode"),
}

# Minimal, per-field synthetic response payload for the round-trip probe
# below. For vox_delay this is APPENDED after the 2-byte ctl-mem prefix the
# query itself supplies (see ``_round_trip_observes``); filter_num's query
# similarly carries a 1-byte cmd-0x26 selector prefix, so its payload is
# appended after that byte (mode=LSB, data_mode=0, filter_num=1, satisfying
# the >= 4 byte length the 0x26 branch requires to emit filter_num at all).
# For every other field the query carries no prefix, so the payload is the
# frame's entire ``data``. Values are chosen only to satisfy each branch's
# own length/shape checks (e.g. "at least 3 bytes", "at least 2 bytes") --
# the decoded VALUE is never asserted, only that a matching observation is
# produced at all.
_HARDCODED_SYNTHETIC_PAYLOAD: dict[str, bytes] = {
    "rit_freq": b"\x00\x00\x00",
    "rit_on": b"\x01",
    "rit_tx": b"\x01",
    "agc_time_constant": b"\x00",
    "filter_width": b"\x01",
    "cw_pitch": b"\x00\x00",
    "key_speed": b"\x00\x00",
    "vox_delay": b"\x00",
    "filter_num": b"\x00\x00\x01",
    "data_mode": b"\x00",
}


def _table_backed_ingress_spec(command: int, sub: int) -> tuple[str, str, str] | None:
    """Resolve the ingress table entry AT this exact (command, sub) key.

    Mirrors ``_civ_rx._observations_from_frame``'s own table selection --
    looked up by the SAME sub key the query uses, not scanned out of a union
    of every table's values. That distinction matters: a transposed ingress
    key (e.g. filter_shape accidentally keyed under 0x55 instead of the real
    0x56) still leaves the correct spec present *somewhere* in a
    ``set(table.values())`` union, so a plain membership check against that
    union cannot catch it. A keyed ``.get(sub)`` lookup can: it fails (or
    resolves to the WRONG spec) the moment the query's sub and the ingress
    table's key disagree.
    """

    from rigplane.runtime import _civ_rx

    if command == 0x14:
        return _civ_rx._OBSERVABLE_CMD14_FIELDS.get(sub)
    if command == 0x15:
        return _civ_rx._OBSERVABLE_CMD15_FIELDS.get(sub)
    if command == 0x16:
        bool_spec = _civ_rx._OBSERVABLE_CMD16_FIELDS.get(sub)
        if bool_spec is not None:
            return bool_spec
        value_entry = _civ_rx._OBSERVABLE_CMD16_VALUE_FIELDS.get(sub)
        return None if value_entry is None else value_entry[0]
    if command == 0x1B:
        return _civ_rx._OBSERVABLE_CMD1B_FIELDS.get(sub)
    return None


def _round_trip_observes(
    radio: Any,
    path: FieldPath,
    query: AcquisitionQueryCase,
) -> None:
    """Push a synthetic response for ``query`` through the REAL ingress
    decode and assert ``path`` comes out the other side.

    Unlike a static table/set lookup, this exercises the actual branch in
    ``_observations_from_frame`` end to end: it fails just as loudly whether
    the bug is a wrong sub byte, a wrong ctl-mem prefix (vox_delay), or a
    branch condition that silently doesn't match the exact bytes
    ``IcomCivAcquisitionExecutor.query_for_path`` sends -- there is no
    static structure left to reason about that a value-set membership check
    could paper over.
    """

    from rigplane.commands import CONTROLLER_ADDR
    from rigplane.types import CivFrame

    parts = civ_frame_parts(query)
    payload = _HARDCODED_SYNTHETIC_PAYLOAD[path.name]
    frame = CivFrame(
        to_addr=CONTROLLER_ADDR,
        from_addr=0x94,  # IC-7300's civ_addr (rigs/ic7300.toml)
        command=parts.command,
        sub=parts.sub,
        data=parts.data + payload,
        receiver=parts.receiver,
    )

    observations = radio._civ_runtime._observations_from_frame(frame)  # noqa: SLF001
    expected = (path.scope.value, path.family.value, path.name)
    matched = [
        observation
        for observation in observations
        if (
            observation.path.scope.value,
            observation.path.family.value,
            observation.path.name,
        )
        == expected
    ]
    assert matched, (
        f"{path}: synthetic response (command=0x{parts.command:02x}, "
        f"sub={parts.sub!r}, data={(parts.data + payload).hex()}) produced no "
        "matching observation -- "
        "either the ingress branch doesn't match what query_for_path actually "
        "sends, or a primed read for this path would never leave UNKNOWN"
    )


def test_ic7300_non_polling_field_policies_have_full_acquisition_chain() -> None:
    """MOR-1483/1491/1492/1493 (field-policy membership wave) guard.

    ``AcquisitionScheduler.prime_unobserved`` (MOR-1490) only has an effect on
    a ``field_policies`` path whose capability is NOT pollable -- that is
    exactly the shape a "poll membership" addition riding the priming
    mechanism takes (see the mechanism's own docstring). A path added there
    without a matching CI-V query mapping head-of-line-starves the burst cap
    forever (``no_civ_query_mapping``); a path added without an ingress
    observation mapping primes silently and never actually leaves ``UNKNOWN``.

    This iterates the *real*, currently-loaded IC-7300 profile's
    ``field_policies`` table generically -- filtered to non-polling entries,
    a structural property, not a hardcoded list of field names -- so any
    future membership addition of this shape is caught by this same test
    without editing it.

    MOR-1501 (#2430 note) hardened the ingress check itself: the previous
    version only asserted the query's (scope, family, name) triple appeared
    SOMEWHERE in the union of every ingress table's values, which cannot
    catch a query-sub / ingress-key mismatch (e.g. a transposed 0x56 -> 0x55)
    as long as the triple is still present at some OTHER key. Table-backed
    fields are now checked by keyed lookup at the query's own sub byte;
    branch-shaped fields (rit_freq/rit_on/rit_tx, agc_time_constant,
    filter_width, cw_pitch, key_speed, vox_delay) are checked with an actual
    round trip through ``_observations_from_frame`` using a synthetic
    response built from the query's own command/sub/prefix bytes -- a
    transposed sub or a wrong ctl-mem prefix both make the corresponding
    branch condition fail to match, producing zero observations and a red
    test either way.
    """

    from rigplane.radio import IcomRadio

    profile = get_radio_profile("IC-7300")
    acquisition = profile.state_acquisition
    assert acquisition is not None

    executor, _sent = recording_executor(profile)
    radio = IcomRadio(host="192.168.1.100", model="IC-7300")

    non_polling_paths = [
        path
        for path in acquisition.field_policies
        if not acquisition.capability_for(path).can_poll
    ]
    # This membership wave is the reason any non-polling field_policies entry
    # exists on IC-7300 at all -- guard against the set silently going empty
    # again (e.g. a future edit moves everything back into polling_only and
    # stops exercising prime_unobserved on this profile).
    assert non_polling_paths

    for path in non_polling_paths:
        capability = acquisition.capability_for(path)
        assert capability.command_response_observable or capability.unsolicited_push, (
            f"{path}: non-polling field_policies entry with no acquisition hook"
        )

        query = executor.query_for_path(path)
        assert query is not None, (
            f"{path}: no CI-V query mapping (no_civ_query_mapping) -- "
            "prime_unobserved would head-of-line-starve the burst cap on this"
        )

        key = (path.scope.value, path.family.value, path.name)
        if key in _HARDCODED_OBSERVABLE_FIELDS:
            _round_trip_observes(radio, path, query)
            continue

        parts = civ_frame_parts(query)
        sub = parts.sub
        assert isinstance(sub, int), (
            f"{path}: table-backed field must query with a plain int sub, "
            f"got {sub!r} -- extend _HARDCODED_OBSERVABLE_FIELDS if this is "
            "actually a new branch-shaped ingress mapping"
        )
        assert parts.data == b"", (
            f"{path}: table-backed field must not carry data, got {parts.data!r}"
        )
        resolved = _table_backed_ingress_spec(parts.command, sub)
        assert resolved == key, (
            f"{path}: query sends command=0x{parts.command:02x} sub=0x{sub:02x}, "
            f"but the ingress table at that exact key resolves to {resolved} "
            f"instead of {key} -- a primed read for this path would never "
            "leave UNKNOWN"
        )


def test_ftx1_acquisition_contract() -> None:
    ftx1 = get_radio_profile("FTX-1")
    acquisition = ftx1.state_acquisition
    assert acquisition is not None

    assert acquisition.provider == "yaesu_cat"
    # MOR-2111 tone half: +4 SUB tone fields (repeater_tone/tsql toggles,
    # tone_freq/tsql_freq controls) on top of the previous 69/64.
    # MOR-2969: +2 tone_squelch_type (MAIN, SUB), each with a field policy.
    # MOR-3677: +2 filter_width_radio_default (MAIN, SUB), each with a field
    # policy that mirrors the filter_width one.
    # MOR-4795: add MAIN's squelch-open observation and its fast RX policy.
    # MOR-5759 A2: +3 global.vfo tuning-state fields (one slow-lane read),
    # each with a 1.0s/2.0s field policy mirroring the drain-meter pair.
    # MOR-6307: +1 SUB preamp with its field policy.
    assert len(acquisition.capabilities) == 82
    assert len(acquisition.field_policies) == 77
    assert acquisition.default_policy.cadence_seconds == 2.0
    assert acquisition.default_policy.freshness_ttl_seconds == 8.0

    dcd = FieldPath.receiver("main", "operator_toggles", "dcd")
    assert acquisition.capability_for(dcd).can_poll
    # MOR-4795: the RI0 squelch-open read is receive-only; polling it during
    # TX wastes the CAT poll budget the LIVE audio path needs in receive.
    assert acquisition.policy_for(dcd).rx_only is True
    assert acquisition.policy_for(dcd).available_when == (
        AvailabilityClause(
            field=FieldPath.global_("slow_state", "active"),
            operator="equals",
            value="MAIN",
        ),
        AvailabilityClause(
            field=FieldPath.global_("tx_state", "dual_watch"),
            operator="equals",
            value=False,
        ),
    )

    sub_shift = FieldPath.receiver("sub", "operator_controls", "repeater_shift")
    assert acquisition.capability_for(sub_shift).can_poll is True
    assert acquisition.policy_for(sub_shift).cadence_seconds == 1.0
    assert acquisition.policy_for(sub_shift).freshness_ttl_seconds == 2.0

    sub_tone = FieldPath.receiver("sub", "operator_toggles", "repeater_tone")
    assert acquisition.capability_for(sub_tone).can_poll is True
    assert acquisition.policy_for(sub_tone).cadence_seconds == 1.0
    assert acquisition.policy_for(sub_tone).freshness_ttl_seconds == 2.0

    sub_type = FieldPath.receiver("sub", "operator_controls", "tone_squelch_type")
    assert acquisition.capability_for(sub_type).can_poll is True
    assert acquisition.policy_for(sub_type).cadence_seconds == 1.0
    assert acquisition.policy_for(sub_type).freshness_ttl_seconds == 2.0


def test_non_polling_field_policies_declare_no_freshness_expiry() -> None:
    """A field nothing re-reads on a cadence must not expire on its own.

    ``AcquisitionScheduler._poll_cadence_groups`` skips every capability
    whose ``can_poll`` is false, so no cadence read ever refreshes such a
    field. The profile spells "no expiry" as ``freshness_ttl_seconds = "never"``, which
    the loader resolves to ``None`` — the value
    ``StateStore.mark_stale_due`` skips instead of ageing.
    """

    failures: list[str] = []
    for model, rig in discover_rigs(RIGS_DIR).items():
        acquisition = rig.to_profile().state_acquisition
        if acquisition is None:
            continue
        for path, policy in sorted(
            acquisition.field_policies.items(), key=lambda item: str(item[0])
        ):
            if acquisition.capability_for(path).can_poll:
                continue
            if policy.freshness_ttl_seconds is None:
                continue
            failures.append(
                f"{model}: {path} freshness_ttl_seconds={policy.freshness_ttl_seconds}"
            )

    assert not failures, (
        "field_policies entry on a non-polling capability with a finite "
        f"freshness_ttl_seconds (nothing will ever refresh it): {failures}"
    )


def test_ic7300_on_demand_field_stays_fresh_while_polled_field_expires() -> None:
    """Only the cadence-polled field ages out; the on-demand one does not.

    Drives the profile-policy chain end to end over the IC-7300 profile's
    policies through ``ProviderObservationAdapter`` (the adapter the Yaesu
    CAT and rigctld-client backends build observations with); the IC-7300
    CI-V ingress is not under test here.
    ``ProviderObservationAdapter`` reads each path's ``max_age`` from its
    ``field_policies`` entry, ``StateStore`` keeps it on the entry, and
    ``StateFreshnessService.tick`` is what ages it. ``cw_pitch`` rides a
    ``polling=False`` capability, so no cadence read refreshes it;
    ``freq_hz`` is cadence-polled and must still expire, so the decay
    mechanism is not disabled wholesale.
    """

    profile = get_radio_profile("IC-7300")
    acquisition = profile.state_acquisition
    assert acquisition is not None
    on_demand = FieldPath.global_("operator_controls", "cw_pitch")
    polled = FieldPath.active("main", "freq_mode", "freq_hz")
    assert acquisition.capability_for(on_demand).can_poll is False
    assert acquisition.capability_for(polled).can_poll is True
    polled_ttl = acquisition.policy_for(polled).freshness_ttl_seconds
    assert polled_ttl is not None and polled_ttl < 60.0

    observed_at = 1_000.0
    adapter = ProviderObservationAdapter(
        profile=acquisition,
        source="poll_response",
        clock=lambda: observed_at,
    )
    store = StateStore()
    store.apply(adapter.observation(on_demand, 2_400))
    store.apply(adapter.observation(polled, 14_074_000))
    service = StateFreshnessService(store=store)

    delta = service.tick(now=observed_at + 60.0)

    stale_paths = {
        request.path
        for request in delta.reconciliation_requests
        if request.reason == "stale"
    }
    assert polled in stale_paths
    assert on_demand not in stale_paths
    freshness = {field.path: field.freshness for field in store.snapshot().fields}
    assert freshness[polled] is FreshnessState.STALE
    assert freshness[on_demand] is FreshnessState.FRESH


def test_loader_parses_never_as_absent_freshness_ttl(tmp_path: Path) -> None:
    """``"never"`` is the TOML spelling of a ``None`` seconds value.

    TOML has no null literal, and an omitted key inherits the profile
    default rather than clearing it, so a policy that must carry no expiry
    needs an explicit token.
    """

    toml = _minimal_state_acquisition_toml(
        """
        [state_acquisition]
        provider = "icom_civ"
        default_cadence_seconds = 2.0
        default_freshness_ttl_seconds = 8.0

        [state_acquisition.capabilities]
        polling_only = ["global.meters.power"]
        command_response_observable = ["global.tx_state.vox_on"]

        [state_acquisition.field_policies."global.tx_state.vox_on"]
        cadence_seconds = 25.0
        freshness_ttl_seconds = "never"
        reconciliation_priority = "command_response"
        """
    )

    acquisition = load_rig(_write_toml(tmp_path, toml)).to_profile().state_acquisition
    vox_on = FieldPath.global_("tx_state", "vox_on")

    assert acquisition is not None
    assert acquisition.policy_for(vox_on).freshness_ttl_seconds is None
    assert acquisition.policy_for(vox_on).cadence_seconds == 25.0
    # The numeric section default still loads onto default_policy; what
    # changed in MOR-2576 is that a pollable path no longer resolves to it.
    assert acquisition.default_policy.freshness_ttl_seconds == 8.0


def test_ic7300_on_demand_field_primes_with_its_cadence_as_max_age() -> None:
    """A no-expiry entry's ``cadence_seconds`` becomes the prime's max_age.

    ``AcquisitionScheduler.prime_unobserved`` falls back to
    ``policy.cadence_seconds`` for the prime read's ``max_age`` whenever
    ``freshness_ttl_seconds`` is ``None``, so ``cadence_seconds`` is
    load-bearing on these entries even though nothing polls them.
    """

    acquisition = get_radio_profile("IC-7300").state_acquisition
    assert acquisition is not None
    on_demand = FieldPath.global_("operator_controls", "cw_pitch")
    assert acquisition.policy_for(on_demand).freshness_ttl_seconds is None

    scheduler = AcquisitionScheduler(profile=acquisition)
    request_by_path: dict[FieldPath, Any] = {}
    for _ in range(len(acquisition.field_policies)):
        for request in scheduler.prime_unobserved(observed_paths=()):
            for path in request.paths:
                request_by_path[path] = request

    assert request_by_path[on_demand].max_age == (
        acquisition.policy_for(on_demand).cadence_seconds
    )


def _available_when_toml(value: str) -> str:
    return _minimal_state_acquisition_toml(
        f"""
        [state_acquisition]
        provider = "icom_civ"
        default_cadence_seconds = 2.0
        default_freshness_ttl_seconds = 8.0

        [state_acquisition.capabilities]
        polling_only = ["global.meters.power", "global.tx_state.vox_on"]

        [state_acquisition.field_policies."global.meters.power"]
        available_when = {value}
        """
    )


def test_loader_parses_every_available_when_operator(tmp_path: Path) -> None:
    """Each of the six clause operators reaches the parsed field policy."""

    toml = _available_when_toml(
        """[
            { field = "receiver.main.active.freq_mode.mode", in = ["USB", "LSB"] },
            { field = "receiver.main.active.freq_mode.mode", not_in = ["FM"] },
            { field = "receiver.main.active.freq_mode.freq_hz", min = 1800000 },
            { field = "receiver.main.active.freq_mode.freq_hz", max = 60000000 },
            { field = "global.tx_state.split", equals = false },
            { field = "global.tx_state.tx_target", same_receiver_as = "global.slow_state.active", only_while = "global.tx_state.split" },
        ]"""
    )

    acquisition = load_rig(_write_toml(tmp_path, toml)).to_profile().state_acquisition
    assert acquisition is not None
    mode = FieldPath.active("main", "freq_mode", "mode")
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    split = FieldPath.global_("tx_state", "split")

    assert acquisition.policy_for(
        FieldPath.global_("meters", "power")
    ).available_when == (
        AvailabilityClause(field=mode, operator="in", value=("USB", "LSB")),
        AvailabilityClause(field=mode, operator="not_in", value=("FM",)),
        AvailabilityClause(field=freq, operator="min", value=1800000.0),
        AvailabilityClause(field=freq, operator="max", value=60000000.0),
        AvailabilityClause(field=split, operator="equals", value=False),
        AvailabilityClause(
            field=FieldPath.global_("tx_state", "tx_target"),
            operator="same_receiver_as",
            value=FieldPath.global_("slow_state", "active"),
            only_while=split,
        ),
    )
    # A path with no override of its own does not inherit these clauses.
    assert (
        acquisition.policy_for(FieldPath.global_("tx_state", "vox_on")).available_when
        == ()
    )


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ('"main only"', "must be a list of clauses"),
        ('["main only"]', "must be a table"),
        ('[{ field = "global.tx_state.split" }]', "exactly one"),
        (
            '[{ field = "global.tx_state.split", equals = true, min = 1 }]',
            "exactly one",
        ),
        ('[{ field = "global.tx_state.split", nope = 1 }]', "unknown key"),
        ("[{ equals = true }]", "field"),
        ('[{ field = "global tx_state split", equals = true }]', "field"),
        ('[{ field = "global.tx_state.split", in = "USB" }]', "must be a list"),
        ('[{ field = "global.tx_state.split", not_in = "USB" }]', "must be a list"),
        ('[{ field = "global.tx_state.split", min = "1" }]', "must be a number"),
        ('[{ field = "global.tx_state.split", max = "1" }]', "must be a number"),
        (
            '[{ field = "global.tx_state.tx_target", same_receiver_as = "MAIN" }]',
            "same_receiver_as is not a field path",
        ),
        (
            '[{ field = "global.tx_state.split", equals = true, only_while = true }]',
            "only_while must be a field path string",
        ),
    ],
)
def test_loader_rejects_malformed_available_when(
    tmp_path: Path, value: str, message: str
) -> None:
    """Every malformed clause shape is a load error naming the policy path."""

    with pytest.raises(RigLoadError) as excinfo:
        load_rig(_write_toml(tmp_path, _available_when_toml(value)))

    text = str(excinfo.value)
    assert message in text
    assert "field_policies.global.meters.power" in text


def test_available_when_round_trips_through_to_dict() -> None:
    policy = AcquisitionPolicy(
        cadence_seconds=1.0,
        freshness_ttl_seconds=2.0,
        available_when=(
            AvailabilityClause(
                field=FieldPath.active("main", "freq_mode", "mode"),
                operator="not_in",
                value=("FM",),
            ),
            AvailabilityClause(
                field=FieldPath.global_("tx_state", "tx_target"),
                operator="same_receiver_as",
                value=FieldPath.global_("slow_state", "active"),
                only_while=FieldPath.global_("tx_state", "split"),
            ),
        ),
    )

    payload = json.loads(json.dumps(policy.to_dict()))
    assert payload["availableWhen"] == [
        {
            "field": "receiver.main.active.freq_mode.mode",
            "operator": "not_in",
            "value": ["FM"],
        },
        {
            "field": "global.tx_state.tx_target",
            "operator": "same_receiver_as",
            "value": "global.slow_state.active",
            "onlyWhile": "global.tx_state.split",
        },
    ]
    assert AcquisitionPolicy.from_dict(payload) == policy
    assert AcquisitionPolicy(cadence_seconds=1.0).available_when == ()


def _unavailable_reason_toml(reason: str, *, with_clauses: bool = True) -> str:
    clauses = (
        "available_when = "
        '[{ field = "receiver.main.active.freq_mode.freq_hz", max = 60000000 }]'
        if with_clauses
        else ""
    )
    return _minimal_state_acquisition_toml(
        f"""
        [state_acquisition]
        provider = "icom_civ"
        default_cadence_seconds = 2.0
        default_freshness_ttl_seconds = 8.0

        [state_acquisition.capabilities]
        polling_only = ["global.meters.power"]

        [state_acquisition.field_policies."global.meters.power"]
        {clauses}
        unavailable_reason = {reason}
        """
    )


def test_loader_parses_unavailable_reason(tmp_path: Path) -> None:
    """MOR-5710: the profile's own wording for an `available_when` gap."""

    toml = _unavailable_reason_toml('{ code = "aboveFrequency", limit_hz = 60000000 }')

    acquisition = load_rig(_write_toml(tmp_path, toml)).to_profile().state_acquisition
    assert acquisition is not None
    policy = acquisition.policy_for(FieldPath.global_("meters", "power"))
    assert policy.unavailable_reason == UnavailableReason(
        code="aboveFrequency", limit_hz=60000000
    )


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ('"aboveFrequency"', "must be a table"),
        ('{ code = "aboveFrequency", nope = 1 }', "unknown key"),
        ("{ limit_hz = 60000000 }", "code"),
        ('{ code = "no catalog key" }', "code"),
        ('{ code = "1aboveFrequency" }', "code"),
        ('{ code = "aboveFrequency", limit_hz = "60000000" }', "limit_hz"),
        ('{ code = "aboveFrequency", limit_hz = 0 }', "limit_hz"),
    ],
)
def test_loader_rejects_malformed_unavailable_reason(
    tmp_path: Path, value: str, message: str
) -> None:
    with pytest.raises(RigLoadError) as excinfo:
        load_rig(_write_toml(tmp_path, _unavailable_reason_toml(value)))

    text = str(excinfo.value)
    assert message in text
    assert "field_policies.global.meters.power" in text


def test_loader_rejects_unavailable_reason_without_available_when(
    tmp_path: Path,
) -> None:
    with pytest.raises(RigLoadError) as excinfo:
        load_rig(
            _write_toml(
                tmp_path,
                _unavailable_reason_toml(
                    '{ code = "aboveFrequency", limit_hz = 60000000 }',
                    with_clauses=False,
                ),
            )
        )

    assert "requires available_when" in str(excinfo.value)


def test_unavailable_reason_round_trips_through_to_dict() -> None:
    policy = AcquisitionPolicy(
        cadence_seconds=1.0,
        freshness_ttl_seconds=2.0,
        available_when=(
            AvailabilityClause(
                field=FieldPath.active("main", "freq_mode", "freq_hz"),
                operator="max",
                value=60000000.0,
            ),
        ),
        unavailable_reason=UnavailableReason(code="aboveFrequency", limit_hz=60000000),
    )

    payload = json.loads(json.dumps(policy.to_dict()))
    assert payload["unavailableReason"] == {
        "code": "aboveFrequency",
        "limitHz": 60000000,
    }
    assert AcquisitionPolicy.from_dict(payload) == policy
    assert AcquisitionPolicy(cadence_seconds=1.0).unavailable_reason is None


def test_acquisition_policy_preserves_positional_rx_only_argument() -> None:
    policy = AcquisitionPolicy(
        5.0, 15.0, "poll", AdaptiveDecayPolicy(), "pause_polling", None, False, (), True
    )

    assert policy.rx_only is True
    assert policy.unavailable_reason is None
    assert AcquisitionPolicy.from_dict(policy.to_dict()) == policy


def test_ftx1_att_declares_its_unavailable_reason() -> None:
    """MOR-5710: the FTX-1 profile's ATT policy carries the reason as DATA —
    no FTX-1 branch anywhere in the mechanism."""

    acquisition = get_radio_profile("FTX-1").state_acquisition
    assert acquisition is not None
    att = FieldPath.receiver("main", "operator_controls", "att")
    assert acquisition.policy_for(att).unavailable_reason == UnavailableReason(
        code="aboveFrequency", limit_hz=75000000
    )


def test_ftx1_att_availability_edge_is_75_mhz() -> None:
    """MOR-6253: bench 2026-12-23 — `RA0;` answers below 75 MHz, refused at it.

    The `max` clause is inclusive (`<=`): 74999999 Hz keeps the read, while
    75000000 Hz excludes it with the profile's `aboveFrequency` reason.
    """

    acquisition = get_radio_profile("FTX-1").state_acquisition
    assert acquisition is not None
    att = FieldPath.receiver("main", "operator_controls", "att")
    freq = FieldPath.active("main", "freq_mode", "freq_hz")
    active = FieldPath.global_("slow_state", "active")

    def _snapshot(freq_hz: int) -> StateSnapshot:
        store = StateStore()
        source = SourceMetadata(
            source="poll_response", provider="test", transport="fake"
        )
        for path, value in ((freq, freq_hz), (active, "MAIN")):
            store.apply(
                Observation(
                    path=path,
                    value=value,
                    source=source,
                    timestamp_monotonic=1.0,
                )
            )
        return store.snapshot()

    assert resolve_available_when(acquisition, _snapshot(74999999))[att] is True
    reasons: dict[FieldPath, UnavailableReason] = {}
    resolved = resolve_available_when(
        acquisition, _snapshot(75000000), unavailable_reasons=reasons
    )
    assert resolved[att] is False
    assert reasons[att] == UnavailableReason(code="aboveFrequency", limit_hz=75000000)


def test_no_other_shipped_profile_declares_an_unavailable_reason() -> None:
    """Every other radio profile is untouched by the new optional data."""

    declared: set[tuple[str, str]] = set()
    for model, rig in discover_rigs(RIGS_DIR).items():
        acquisition = rig.to_profile().state_acquisition
        if acquisition is None:
            continue
        for path, policy in acquisition.field_policies.items():
            if policy.unavailable_reason is not None:
                declared.add((model, str(path)))

    assert declared == {
        ("FTX-1", "receiver.main.operator_controls.att"),
        ("FTX-1", "global.tx_state.rit_tx"),
    }


def test_ftx1_declares_when_manual_notch_and_attenuator_exist() -> None:
    """The two FTX-1 paths a 2026-09-08 bench probe found conditional."""

    acquisition = get_radio_profile("FTX-1").state_acquisition
    assert acquisition is not None

    notch = FieldPath.receiver("main", "operator_controls", "manual_notch_freq")
    assert acquisition.policy_for(notch).available_when == (
        AvailabilityClause(
            field=FieldPath.active("main", "freq_mode", "mode"),
            operator="not_in",
            value=("FM", "FM-N", "DATA-FM", "DATA-FM-N"),
        ),
    )

    att = FieldPath.receiver("main", "operator_controls", "att")
    assert acquisition.policy_for(att).available_when == (
        AvailabilityClause(
            field=FieldPath.active("main", "freq_mode", "freq_hz"),
            operator="max",
            value=74999999.0,
        ),
        # MOR-2581 (stand 2026-09-24): `RA0;` was refused exactly while SUB
        # was the active receiver, so the read exists only with MAIN active.
        AvailabilityClause(
            field=FieldPath.global_("slow_state", "active"),
            operator="equals",
            value="MAIN",
        ),
    )


def test_ic705_declares_fm_absent_reads() -> None:
    """The four IC-705 reads the FM NAK probe found conditional (MOR-3630)."""

    acquisition = get_radio_profile("IC-705").state_acquisition
    assert acquisition is not None

    clause = AvailabilityClause(
        field=FieldPath.active("main", "freq_mode", "mode"),
        operator="not_in",
        value=("FM",),
    )
    for leaf in ("pbt_inner", "pbt_outer", "manual_notch_width", "filter_shape"):
        path = FieldPath.receiver("main", "operator_controls", leaf)
        assert acquisition.policy_for(path).available_when == (clause,), path


def test_available_when_is_declared_only_for_documented_fields() -> None:
    """Loading every shipped profile turns up exactly these declarations."""

    declared: set[tuple[str, str]] = set()
    for model, rig in discover_rigs(RIGS_DIR).items():
        acquisition = rig.to_profile().state_acquisition
        if acquisition is None:
            continue
        for path, policy in acquisition.field_policies.items():
            if policy.available_when:
                declared.add((model, str(path)))

    assert declared == {
        ("FTX-1", "global.meters.alc"),
        ("FTX-1", "global.meters.comp"),
        ("FTX-1", "global.meters.power"),
        ("FTX-1", "global.meters.swr"),
        # MOR-6307: in split the selected side may not be the one transmitting.
        ("FTX-1", "global.tx_state.rit_tx"),
        ("FTX-1", "receiver.main.active.freq_mode.filter_width"),
        # MOR-3677: a probe reading, not a guess: the radio-default flag is
        # published by the very SH read the width above comes from, so it
        # carries the width's own narrow clause. Bench frames: `MD0C; SH0000;
        # NA00;` in DATA-U and `MD03; SH0000;` in CW-U (SH answers code 000
        # with narrow off). A stale true must not outlive a discarded width.
        ("FTX-1", "receiver.main.active.freq_mode.filter_width_radio_default"),
        ("FTX-1", "receiver.main.operator_controls.att"),
        ("FTX-1", "receiver.main.operator_controls.manual_notch_freq"),
        # MOR-4795 bench route: RI0 supplies MAIN's status in single receive.
        ("FTX-1", "receiver.main.operator_toggles.dcd"),
        # FTX-1 OM 2506E p.9 excludes RF gain in analog FM modes.
        ("FTX-1", "receiver.main.operator_controls.rf_gain"),
        ("FTX-1", "receiver.sub.operator_controls.rf_gain"),
        # MOR-4875: BC00 left BC0 reporting ON in FM and toggled in USB.
        ("FTX-1", "receiver.main.operator_toggles.auto_notch"),
        # Each BP toggle shares the FM restriction of its receiver's
        # existing notch-position policy.
        ("FTX-1", "receiver.main.operator_toggles.manual_notch"),
        ("FTX-1", "receiver.sub.active.freq_mode.filter_width"),
        ("FTX-1", "receiver.sub.active.freq_mode.filter_width_radio_default"),
        ("FTX-1", "receiver.sub.operator_controls.manual_notch_freq"),
        ("FTX-1", "receiver.sub.operator_toggles.auto_notch"),
        ("FTX-1", "receiver.sub.operator_toggles.manual_notch"),
        # FT-991A: the four TX meters take the FTX-1 tx_only PTT gate as
        # profile policy. No probe ran on one (fidelity-C sim profile, no
        # hardware capture yet), but the gate is structural, not probed:
        # the shared YaesuCatPoller TX-meter lane is the only source of
        # these paths and only runs under a truthy PTT observation, and
        # the RM codes (ALC 4, COMP 3, PO 5, SWR 6) all come from the same
        # manual table (PDF p.16). Scaling stays UNVERIFIED like the rest.
        ("FT-991A", "global.meters.alc"),
        ("FT-991A", "global.meters.comp"),
        ("FT-991A", "global.meters.power"),
        ("FT-991A", "global.meters.swr"),
        # MOR-4454: SWR takes the same gate once the profile polls it.
        ("G7250", "global.meters.swr"),
        ("IC-705", "global.meters.alc"),
        ("IC-705", "global.meters.comp"),
        ("IC-705", "global.meters.power"),
        ("IC-705", "global.meters.swr"),
        # MOR-3630: a probe reading, not a guess: the 14 07/14 08 PBT reads,
        # the 16 57 notch-width read and the 16 56 filter-shape read answered
        # NAK in FM on the bench (tests/fixtures/ic705/README.md), so each is
        # gated on MAIN's mode reading anything but FM.
        ("IC-705", "receiver.main.operator_controls.pbt_inner"),
        ("IC-705", "receiver.main.operator_controls.pbt_outer"),
        ("IC-705", "receiver.main.operator_controls.manual_notch_width"),
        ("IC-705", "receiver.main.operator_controls.filter_shape"),
        # IC-7110: the four 0x15 TX meters (Po/SWR/ALC/COMP) take the
        # IC-9700/IC-705 tx_only PTT gate as profile policy; documented
        # tier, no probe was run on one.
        ("IC-7110", "global.meters.alc"),
        ("IC-7110", "global.meters.comp"),
        ("IC-7110", "global.meters.power"),
        ("IC-7110", "global.meters.swr"),
        ("IC-7300", "global.meters.alc"),
        ("IC-7300", "global.meters.comp"),
        # MOR-2593: not a probe: id gets the gate the other four IC-7300 TX
        # meters carry, as MOR-2590 gave the IC-7610's id.
        ("IC-7300", "global.meters.id"),
        ("IC-7300", "global.meters.power"),
        ("IC-7300", "global.meters.swr"),
        # IC-7300MK2 carries the IC-7300 TX-meter gate on all five meters
        # (Po/SWR/ALC/COMP/Id, tx_only PTT clause), carried as profile policy
        # pending MK2 hardware validation.
        ("IC-7300MK2", "global.meters.alc"),
        ("IC-7300MK2", "global.meters.comp"),
        ("IC-7300MK2", "global.meters.id"),
        ("IC-7300MK2", "global.meters.power"),
        ("IC-7300MK2", "global.meters.swr"),
        ("IC-7610", "global.meters.alc"),
        ("IC-7610", "global.meters.comp"),
        # MOR-2590: a coordinator decision, not a probe: id gets the gate
        # the other four IC-7610 TX meters carry.
        ("IC-7610", "global.meters.id"),
        ("IC-7610", "global.meters.power"),
        ("IC-7610", "global.meters.swr"),
        # MOR-2748: a probe reading, not a guess: the 16 56 filter-shape read
        # answered NG in RTTY on the bench (MOR-2733), and the Basic Manual
        # scopes the IF filter shape to SSB/CW. Gated by each receiver's own
        # mode.
        ("IC-7610", "receiver.main.operator_controls.filter_shape"),
        ("IC-7610", "receiver.sub.operator_controls.filter_shape"),
        # IC-905: the four 0x15 TX meters take the IC-9700/IC-705 tx_only PTT
        # gate as profile policy; documented tier, no probe was run on one.
        ("IC-905", "global.meters.alc"),
        ("IC-905", "global.meters.comp"),
        ("IC-905", "global.meters.power"),
        ("IC-905", "global.meters.swr"),
        ("IC-9700", "global.meters.alc"),
        ("IC-9700", "global.meters.comp"),
        ("IC-9700", "global.meters.power"),
        ("IC-9700", "global.meters.swr"),
    }


def test_ftx1_declares_the_transmit_meters_absent_outside_transmit() -> None:
    """The four tx_only meters exist only while the canonical PTT reads true."""

    acquisition = get_radio_profile("FTX-1").state_acquisition
    assert acquisition is not None

    ptt = FieldPath.global_("tx_state", "ptt")
    clause = AvailabilityClause(field=ptt, operator="equals", value=True)
    tx_meters = (
        FieldPath.global_("meters", "alc"),
        FieldPath.global_("meters", "power"),
        FieldPath.global_("meters", "swr"),
        FieldPath.global_("meters", "comp"),
    )
    for path in tx_meters:
        policy = acquisition.policy_for(path)
        assert policy.available_when == (clause,), path
        assert policy.tx_only is True, path

    # The condition source is itself polled, or nothing would ever resolve it.
    assert acquisition.capability_for(ptt).can_poll
    assert acquisition.policy_for(ptt).available_when == ()


def test_ic7300_declares_the_transmit_meters_absent_outside_transmit() -> None:
    """The four tx_only meters exist only while the canonical PTT reads true."""

    acquisition = get_radio_profile("IC-7300").state_acquisition
    assert acquisition is not None

    ptt = FieldPath.global_("tx_state", "ptt")
    clause = AvailabilityClause(field=ptt, operator="equals", value=True)
    tx_meters = (
        FieldPath.global_("meters", "alc"),
        FieldPath.global_("meters", "power"),
        FieldPath.global_("meters", "swr"),
        FieldPath.global_("meters", "comp"),
    )
    for path in tx_meters:
        policy = acquisition.policy_for(path)
        assert policy.available_when == (clause,), path
        assert policy.tx_only is True, path

    # The condition source is itself polled, or nothing would ever resolve it.
    assert acquisition.capability_for(ptt).can_poll
    assert acquisition.policy_for(ptt).available_when == ()


#: The four 0x15 TX-only meter paths MOR-2540 gates on the canonical PTT.
_TX_ONLY_METER_PATHS = (
    FieldPath.global_("meters", "alc"),
    FieldPath.global_("meters", "comp"),
    FieldPath.global_("meters", "power"),
    FieldPath.global_("meters", "swr"),
)

#: (model, path) pairs deliberately left ungated. X6200 declares swr/alc
#: ``unknown`` and comp not at all, so power is its only declared transmit
#: meter, and it declares no pollable or observable
#: ``global.tx_state.ptt`` capability, so ``tx_only`` would fail closed
#: (``acquisition_scheduler.derive_tx_active`` returns False for an
#: unobserved PTT) and the power meter would never poll again.
_TX_METER_GATE_EXEMPTIONS = {
    ("X6200", "global.meters.power"),
    ("G7250", "global.meters.power"),
}


def test_every_declared_transmit_meter_is_gated_on_ptt() -> None:
    """MOR-2540: every profile that declares a Po/SWR/ALC/COMP meter gates it.

    The gate is the IC-7300/FTX-1 shape the IC-7610 was missing: ``tx_only =
    true`` so AcquisitionScheduler skips the cadence group while PTT reads
    false, plus the ``available_when`` ptt clause so StateFreshnessService.tick
    discards the last TX values on dekey. The exempted pairs above are pinned
    ungated, with the reason, so a future profile cannot silently join them.
    """

    ptt = FieldPath.global_("tx_state", "ptt")
    clause = AvailabilityClause(field=ptt, operator="equals", value=True)
    gated: set[tuple[str, str]] = set()
    ungated: set[tuple[str, str]] = set()
    for model, rig in sorted(discover_rigs(RIGS_DIR).items()):
        acquisition = rig.to_profile().state_acquisition
        if acquisition is None:
            continue
        for path in _TX_ONLY_METER_PATHS:
            capability = acquisition.capability_for(path)
            if not (capability.can_poll or path in acquisition.field_policies):
                continue
            if capability.can_poll and path not in acquisition.field_policies:
                # No declaration to gate: the acquisition class owns the
                # path (MOR-2574 step 2), and the tx_meter class carries
                # the tx_only half without the available_when clause.
                policy = acquisition.policy_for(path)
                assert policy.tx_only is True, (model, path)
                assert policy.available_when == (), (model, path)
                continue
            policy = acquisition.policy_for(path)
            if policy.tx_only and policy.available_when == (clause,):
                gated.add((model, str(path)))
                # The condition source is itself polled, or nothing would
                # ever resolve it.
                assert acquisition.capability_for(ptt).can_poll, (model, path)
                assert acquisition.policy_for(ptt).available_when == (), (
                    model,
                    path,
                )
            else:
                # An exemption is a deliberate non-gate: neither half of the
                # shape may be present.
                assert policy.tx_only is False, (model, path)
                assert policy.available_when == (), (model, path)
                ungated.add((model, str(path)))

    assert ungated == _TX_METER_GATE_EXEMPTIONS
    # The MOR-2540 regression subject must be in the gated set.
    for name in ("power", "swr", "alc", "comp"):
        assert ("IC-7610", f"global.meters.{name}") in gated


def test_ftx1_gates_nothing_on_dual_receive() -> None:
    """Bench 2026-09-18 (MOR-2511): every SUB-side read answers SUB's own
    value in single receive, so no SUB path is gated on dual receive."""

    acquisition = get_radio_profile("FTX-1").state_acquisition
    assert acquisition is not None

    # filter_width is absent from this list since MOR-2803: it carries the
    # per-receiver NARROW clause, which is not a dual-receive gate (MAIN's
    # twin carries it too, pinned in tests/test_mor2803_narrow_width.py).
    sub_paths = (
        FieldPath.active("sub", "freq_mode", "freq_hz"),
        FieldPath.active("sub", "freq_mode", "mode"),
        FieldPath.receiver("sub", "meters", "s_meter"),
        FieldPath.receiver("sub", "operator_controls", "af_level"),
        FieldPath.receiver("sub", "operator_controls", "squelch"),
        FieldPath.receiver("sub", "operator_controls", "repeater_shift"),
    )
    for path in sub_paths:
        assert acquisition.policy_for(path).available_when == (), path

    # FTX-1 OM 2506E p.9 excludes RF gain in analog FM. The SUB policy
    # depends only on SUB mode, including in single receive.
    sub_rf_gain = FieldPath.receiver("sub", "operator_controls", "rf_gain")
    assert acquisition.policy_for(sub_rf_gain).available_when == (
        AvailabilityClause(
            field=FieldPath.active("sub", "freq_mode", "mode"),
            operator="not_in",
            value=("FM", "FM-N", "DATA-FM", "DATA-FM-N"),
        ),
    )

    # dual_watch is still polled: the web state publishes it for display
    # (tests/test_web_server_coverage.py asserts the ``dualWatch`` key).
    dual_watch = FieldPath.global_("tx_state", "dual_watch")
    assert acquisition.capability_for(dual_watch).can_poll
    assert acquisition.policy_for(dual_watch).available_when == ()


# ── MOR-2540: TX-target source coverage ─────────────────────────────────────

_TX_TARGET_PATH = FieldPath.global_("tx_state", "tx_target")

#: Profiles with a TX or tuner capability and NO TX-target source, each with
#: the recorded reason. Membership is a deliberate decision, not an
#: oversight: the guard below fails for any TX/tuner profile that is neither
#: sourced nor listed here.
_TX_TARGET_UNSUPPORTED: dict[str, str] = {
    "IC-9700": (
        "taken out of MOR-2540 round 2: its band-selection and split "
        "semantics are unverified and no IC-9700 is on the bench, so no "
        "receiver-labelling rule is declared for it; MOR-2567 covers its "
        "other data problems"
    ),
    "TX-500": (
        "kenwood_cat profile with no backend (backends/factory.py has no "
        "TX-500 route); no TX-target read is wired for the Lab599 CAT set"
    ),
    "X6100": (
        "backends/factory.py refuses the model (only the rigctld client "
        "reaches the radio); the Xiegu CI-V dialect declares no "
        "transmit-frequency read"
    ),
    "X6200": (
        "Xiegu-dialect CI-V profile: no transmit-frequency read is declared, "
        "and the RadioPoller derivation requires vfo_readback "
        '"selected_unselected", which this profile does not carry'
    ),
    "G7250": (
        "Xiegu-dialect CI-V profile (MOR-4352): same shape as the X6200 — "
        "no transmit-frequency read is declared and vfo_readback is not "
        '"selected_unselected"'
    ),
}


def _declared_tx_target_source(profile: Any) -> str | None:
    """Name the mechanism that produces ``global.tx_state.tx_target``, if any."""

    if profile.vfo_readback == "selected_unselected" and not profile.supports_command(
        "get_tx_target"
    ):
        return "RadioPoller selected/unselected derivation (MOR-1496)"
    acquisition = profile.state_acquisition
    if acquisition is None:
        return None
    if not acquisition.capability_for(_TX_TARGET_PATH).can_poll:
        return None
    if provider_uses_civ_acquisition(acquisition.provider):
        from rigplane.runtime._state_queries import (
            acquisition_query_resolver_for_profile,
        )

        if acquisition_query_resolver_for_profile(profile)(_TX_TARGET_PATH) is None:
            return None
        return "CI-V get_tx_target read"
    return f"{acquisition.provider} native read"


def test_ic7610_declares_a_polled_1c03_tx_target() -> None:
    """MOR-2540: the IC-7610 polls the radio's own transmit-frequency read
    (CI-V 1C 03) instead of deriving the target from MAIN, and declares the
    data rule that labels the transceiver-wide reply by split."""

    from rigplane.runtime._state_queries import acquisition_query_resolver_for_profile

    profile = get_radio_profile("IC-7610")
    acquisition = profile.state_acquisition
    assert acquisition is not None
    capability = acquisition.capability_for(_TX_TARGET_PATH)
    assert capability.can_poll is True
    policy = acquisition.policy_for(_TX_TARGET_PATH)
    assert policy.cadence_seconds == 1.0
    assert policy.freshness_ttl_seconds == 4.0
    assert policy.freshness_ttl_seconds >= 2 * policy.cadence_seconds
    assert policy.adaptive_decay.enabled is False
    assert profile.command_map is not None
    assert profile.command_map.get("get_tx_target") == (0x1C, 0x03)
    assert profile.tx_receiver_rule == "main_unless_split"
    query = acquisition_query_resolver_for_profile(profile)(_TX_TARGET_PATH)
    assert query is not None
    assert (query.command, query.sub, query.data, query.receiver) == (
        0x1C,
        0x03,
        b"",
        None,
    )


def test_every_tx_capable_profile_declares_a_tx_target_source() -> None:
    """MOR-2540: a profile with a TX or tuner capability must say where its
    TX target comes from — a native read or the MOR-1496 derivation — or be
    listed in ``_TX_TARGET_UNSUPPORTED`` with the reason.

    Fails for a repeat of the IC-7610 gap: a main_sub profile whose
    derivation silently never runs (``vfo_readback`` defaults to ``"none"``)
    and whose profile declares no native read either, leaving TUNE and the
    web TX authority fail-closed for the radio's whole lifetime.
    """

    sourced: dict[str, str] = {}
    unsupported_seen: dict[str, str] = {}
    for model, rig in sorted(discover_rigs(RIGS_DIR).items()):
        profile = rig.to_profile()
        features = set(profile.capabilities)
        if "tx" not in features and "tuner" not in features:
            continue
        source = _declared_tx_target_source(profile)
        if source is not None:
            sourced[model] = source
            assert model not in _TX_TARGET_UNSUPPORTED, (
                f"{model}: has a TX-target source ({source}) yet is still "
                "listed in _TX_TARGET_UNSUPPORTED — remove the stale entry"
            )
            continue
        reason = _TX_TARGET_UNSUPPORTED.get(model)
        assert reason is not None, (
            f"{model}: TX/tuner capability but no TX-target source and no "
            "recorded reason — declare a source (a native transmit-frequency "
            "read, or the selected_unselected derivation) or add the model "
            "to _TX_TARGET_UNSUPPORTED with the reason"
        )
        unsupported_seen[model] = reason

    assert unsupported_seen == _TX_TARGET_UNSUPPORTED
    # The MOR-2540 regression subject is sourced by the radio's own read;
    # IC-9700 stays unsupported (see its entry above).
    assert sourced.get("IC-7610") == "CI-V get_tx_target read"
    assert sourced.get("IC-7110") == "CI-V get_tx_target read"


# ── MOR-2590 / MOR-2593 (MOR-2574 steps 4-5): overrides state their reason ───


@pytest.mark.parametrize("filename", ["ic7610.toml", "ic7300.toml"])
def test_every_field_policy_override_states_its_reason(filename: str) -> None:
    """Every ``field_policies`` entry left on the profile says why it exists.

    The overrides are the loaded profile's ``field_policies``; the loader
    checks that a ``reason`` is a string and keeps no copy, so the text is
    read from the same file.
    """

    path = RIGS_DIR / filename
    acquisition = load_rig(path).to_profile().state_acquisition
    assert acquisition is not None
    with path.open("rb") as handle:
        entries = tomllib.load(handle)["state_acquisition"]["field_policies"]
    reasons = {
        FieldPath.parse(text): entry.get("reason") for text, entry in entries.items()
    }
    assert set(reasons) == set(acquisition.field_policies)

    missing = sorted(
        str(override)
        for override in acquisition.field_policies
        if not (isinstance(reasons[override], str) and reasons[override].strip())
    )
    assert acquisition.field_policies
    assert not missing, f"{filename} overrides without a reason: {missing}"


@pytest.mark.parametrize("model", ["IC-7610", "IC-7300"])
def test_id_meter_is_gated_on_ptt_like_the_other_tx_meters(model: str) -> None:
    """MOR-2590/MOR-2593: id polls only in TX and is discarded on dekey, through
    the same PTT ``available_when`` clause the Po/SWR/ALC/COMP entries carry."""

    acquisition = get_radio_profile(model).state_acquisition
    assert acquisition is not None
    ptt = FieldPath.global_("tx_state", "ptt")
    clause = AvailabilityClause(field=ptt, operator="equals", value=True)
    id_policy = acquisition.field_policies[FieldPath.global_("meters", "id")]
    power_policy = acquisition.field_policies[FieldPath.global_("meters", "power")]

    assert id_policy.tx_only is True
    assert id_policy.available_when == (clause,)
    assert power_policy.available_when == (clause,)


# --- MOR-2615: SETTING and MENU do not expire while the link is healthy ---


def test_setting_field_stays_fresh_past_its_old_ttl_while_control_expires() -> None:
    """MOR-2615: a SETTING observation never ages out; a CONTROL one still does.

    Both fields are observed once through ``ProviderObservationAdapter``
    (the stamp path the backends share). 120 s later — twice the SETTING
    class's old 60 s TTL — the CONTROL field (TTL 10 s) has gone STALE
    while the SETTING field is still FRESH with ``max_age=None``. The
    CONTROL expiry proves the decay mechanism itself still runs.
    """

    observed_at = 1_000.0
    adapter = ProviderObservationAdapter(
        profile=RadioAcquisitionProfile(
            provider="test_provider",
            capabilities=(
                FieldCapability(
                    path=FieldPath.global_("operator_controls", "mic_gain"),
                    polling=True,
                ),
                FieldCapability(
                    path=FieldPath.global_("operator_controls", "power_level"),
                    polling=True,
                ),
            ),
        ),
        source="poll_response",
        clock=lambda: observed_at,
    )
    setting = FieldPath.global_("operator_controls", "mic_gain")
    control = FieldPath.global_("operator_controls", "power_level")
    assert acquisition_class_for_path(setting) is AcquisitionClass.SETTING
    assert acquisition_class_for_path(control) is AcquisitionClass.CONTROL

    store = StateStore()
    setting_observation = adapter.observation(setting, 50)
    control_observation = adapter.observation(control, 80)
    assert setting_observation.max_age is None
    assert control_observation.max_age == pytest.approx(10.0)
    store.apply(setting_observation)
    store.apply(control_observation)
    service = StateFreshnessService(store=store)

    delta = service.tick(now=observed_at + 120.0)

    stale_paths = {
        request.path
        for request in delta.reconciliation_requests
        if request.reason == "stale"
    }
    assert control in stale_paths
    assert setting not in stale_paths
    freshness = {field.path: field.freshness for field in store.snapshot().fields}
    assert freshness[control] is FreshnessState.STALE
    assert freshness[setting] is FreshnessState.FRESH
    assert store.snapshot().field(setting).max_age is None


def test_provider_generation_advance_removes_the_setting_field() -> None:
    """MOR-2615: the TTL-less SETTING field dies only with the provider epoch.

    ``begin_provider_generation`` clears the store, so a link loss, session
    change, or operator disconnect removes the field instead of leaving it
    FRESH forever.
    """

    observed_at = 2_000.0
    adapter = ProviderObservationAdapter(
        profile=RadioAcquisitionProfile(
            provider="test_provider",
            capabilities=(
                FieldCapability(
                    path=FieldPath.global_("operator_controls", "mic_gain"),
                    polling=True,
                ),
            ),
        ),
        source="poll_response",
        clock=lambda: observed_at,
    )
    setting = FieldPath.global_("operator_controls", "mic_gain")

    store = StateStore()
    store.apply(adapter.observation(setting, 50))
    assert store.snapshot().field(setting).freshness is FreshnessState.FRESH

    store.begin_provider_generation()

    with pytest.raises(KeyError):
        store.snapshot().field(setting)


# --- MOR-2599: the non-selected receiver polls one class slower --------------


def test_demotion_map_is_the_owner_approved_next_slower_class() -> None:
    """MOR-2599: "one class slower" is the next LONGER nominal cadence.

    Rank order would demote METER onto the slower-but-higher-ranked LIVE
    (0.3 s -> 1.0 s is still slower, but the owner-approved map sends both
    LIVE and METER to CONTROL); this pins the table the ticket lists.
    """

    expected = {
        AcquisitionClass.LIVE: AcquisitionClass.CONTROL,
        AcquisitionClass.METER: AcquisitionClass.CONTROL,
        AcquisitionClass.CONTROL: AcquisitionClass.PANEL,
        AcquisitionClass.PANEL: AcquisitionClass.SETTING,
        AcquisitionClass.SETTING: AcquisitionClass.MENU,
        AcquisitionClass.MENU: AcquisitionClass.MENU,
    }
    for source, target in expected.items():
        assert demoted_acquisition_class(source) is target
        assert (
            ACQUISITION_CLASS_TABLE[target].nominal_cadence_seconds
            >= ACQUISITION_CLASS_TABLE[source].nominal_cadence_seconds
        )
    # KEYING and TX_METER are not receiver-scoped: they never demote.
    assert demoted_acquisition_class(AcquisitionClass.KEYING) is AcquisitionClass.KEYING
    assert (
        demoted_acquisition_class(AcquisitionClass.TX_METER)
        is AcquisitionClass.TX_METER
    )
