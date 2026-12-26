"""Shared state query list for populating RadioState.

Each query keeps its CI-V command, semantic sub-command, payload data, and
optional cmd29 receiver route distinct.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import replace

from rigplane.commands._frame import (
    CONTROLLER_ADDR,
    build_civ_frame,
    decode_wire_tuple,
    parse_civ_frame,
)
from rigplane.commands.scope import (
    SCOPE_RECEIVER_SELECTOR_SUBS,
    SCOPE_SELECTOR_MAIN,
    get_scope_fixed_edge,
)
from rigplane.core.acquisition_scheduler import (
    AcquisitionQuery,
    AcquisitionQueryResolver,
    CivCmd29Support,
    civ_route_for_query,
    resolve_available_when,
)
from rigplane.core.civ import CivRequestKey, read_identity_from_frame
from rigplane.core.radio_transport import RadioTransport
from rigplane.core.state_acquisition_policy import RadioAcquisitionProfile
from rigplane.core.state_pipeline_contracts import FieldFamily, FieldPath, VfoSlot
from rigplane.core.state_store import FreshnessState, StateSnapshot
from rigplane.profiles import RadioProfile

from .callable_support import (
    _absolute_vfo_frequency_readback,
    _vfo_readback_for_transport,
)

_RECEIVER_IDS = {"0": 0, "main": 0, "1": 1, "sub": 1}
_RECEIVER_TOGGLE_GETTERS = {
    "dcd": "get_s_meter_sql_status",
    "digisel": "get_digisel",
    "ipplus": "get_ip_plus",
    "nb": "get_nb",
    "nr": "get_nr",
    "auto_notch": "get_auto_notch",
    "manual_notch": "get_manual_notch",
    "twin_peak_filter": "get_twin_peak_filter",
    "repeater_tone": "get_repeater_tone",
    "repeater_tsql": "get_repeater_tsql",
}
# Profiles that declare get_tone_squelch_type (IC-705, 0x16 0x5D) express
# OFF/TONE/TSQL as one exclusive selector. The two on/off reads do not.
_TONE_SQUELCH_TYPE_GETTERS = {
    "repeater_tone": "get_tone_squelch_type",
    "repeater_tsql": "get_tone_squelch_type",
}
_RECEIVER_CONTROL_GETTERS = {
    "af_level": "get_af_level",
    "rf_gain": "get_rf_gain",
    "squelch": "get_squelch",
    "apf_type_level": "get_apf_type_level",
    "nr_level": "get_nr_level",
    "pbt_inner": "get_pbt_inner",
    "pbt_outer": "get_pbt_outer",
    "notch_filter": "get_notch_filter",
    "nb_level": "get_nb_level",
    "digisel_shift": "get_digisel_shift",
    "att": "get_attenuator",
    "preamp": "get_preamp",
    "agc": "get_agc",
    "audio_peak_filter": "get_audio_peak_filter",
    "filter_shape": "get_filter_shape",
    "manual_notch_width": "get_manual_notch_width",
    "agc_time_constant": "get_agc_time_constant",
    "tone_freq": "get_tone_freq",
    "tsql_freq": "get_tsql_freq",
    "repeater_shift": "get_repeater_shift",
    "repeater_offset_hz": "get_freq_offset",
    "tone_squelch_type": "get_tone_squelch_type",
}
_GLOBAL_METER_GETTERS = {
    "power": "get_power_meter",
    "swr": "get_swr",
    "alc": "get_alc",
    "comp": "get_comp_meter",
    "vd": "get_vd_meter",
    "id": "get_id_meter",
}
_GLOBAL_TX_STATE_GETTERS = {
    "ptt": "get_transceiver_status",
    "rit_on": "get_rit_status",
    "rit_tx": "get_rit_tx_status",
    "compressor_on": "get_compressor",
    "monitor_on": "get_monitor",
    "vox_on": "get_vox",
    "split": "get_split",
    "dual_watch": "get_dual_watch",
    # MOR-2540: the radio's own "read transmit frequency" read (CI-V 1C 03).
    # Only profiles that declare ``get_tx_target`` in [commands] resolve a
    # query (from_getter returns None otherwise), so derivation radios
    # (vfo_readback == "selected_unselected", e.g. IC-7300) are unaffected:
    # they never declare the tx_target capability that would reach this row.
    "tx_target": "get_tx_target",
}
_GLOBAL_CONTROL_GETTERS = {
    "rit_freq": "get_rit_frequency",
    "vox_delay": "get_vox_delay",
    "tuner_status": "get_tuner_status",
    # MOR-4876: the bare 0x12 read (no sub, no data — hamlib icom_get_ant
    # sends exactly this). Never send 12 00 / 12 01 as a read: that selects
    # the antenna. The reply decodes in _civ_rx (sub → tx_antenna, data →
    # per-connector RX-ANT).
    "tx_antenna": "get_antenna",
    "break_in": "get_break_in",
    "power_level": "get_rf_power",
    "mic_gain": "get_mic_gain",
    "cw_pitch": "get_cw_pitch",
    "key_speed": "get_key_speed",
    "compressor_level": "get_compressor_level",
    "break_in_delay": "get_break_in_delay",
    "drive_gain": "get_drive_gain",
    "monitor_gain": "get_monitor_gain",
    "vox_gain": "get_vox_gain",
    "anti_vox_gain": "get_anti_vox_gain",
}
_SCOPE_CONTROL_GETTERS = {
    "receiver": "get_scope_main_sub",
    "dual": "get_scope_single_dual",
    "mode": "get_scope_mode",
    "span": "get_scope_span",
    "edge": "get_scope_edge",
    "hold": "get_scope_hold",
    "ref_db": "get_scope_ref",
    "speed": "get_scope_speed",
    "during_tx": "get_scope_during_tx",
    "center_type": "get_scope_center_type",
    "vbw_narrow": "get_scope_vbw",
    "fixed_edge": "get_scope_fixed_edge",
    "rbw": "get_scope_rbw",
}


def scope_fixed_edge_slot(
    profile: RadioProfile, snapshot: StateSnapshot
) -> tuple[int, int] | None:
    """Resolve the addressed fixed-edge slot from observed position and profile ranges."""
    try:
        edge_field = snapshot.field(FieldPath.scope_control("display", "edge"))
    except KeyError:
        return None
    edge = edge_field.value
    if (
        edge_field.freshness not in (FreshnessState.FRESH, FreshnessState.STALE)
        or isinstance(edge, bool)
        or not isinstance(edge, int)
        or not 1 <= edge <= 4
    ):
        return None
    receiver_value = 0
    if profile.receiver_count > 1:
        try:
            receiver_field = snapshot.field(
                FieldPath.scope_control("display", "receiver")
            )
        except KeyError:
            return None
        receiver_value = receiver_field.value
        if (
            receiver_field.freshness not in (FreshnessState.FRESH, FreshnessState.STALE)
            or isinstance(receiver_value, bool)
            or receiver_value not in (0, 1)
        ):
            return None
    # CI-V produces relative ACTIVE observations under numeric receiver ids;
    # providers may expose the equivalent unslotted MAIN/SUB spelling.
    active = FieldPath.active(str(receiver_value), "freq_mode", "freq_hz")
    plain = FieldPath.receiver(str(receiver_value), "freq_mode", "freq_hz")
    freq_field = None
    for path in (active, active.receiver_alias(), plain, plain.receiver_alias()):
        if path is None:
            continue
        try:
            freq_field = snapshot.field(path)
            break
        except KeyError:
            continue
    if freq_field is None:
        return None
    freq_hz = freq_field.value
    if (
        freq_field.freshness not in (FreshnessState.FRESH, FreshnessState.STALE)
        or isinstance(freq_hz, bool)
        or not isinstance(freq_hz, int)
        or freq_hz <= 0
    ):
        return None
    ranges = profile.scope_fixed_edge_ranges
    range_index = next(
        (item.range_index for item in ranges if item.start_hz <= freq_hz < item.end_hz),
        None,
    )
    if range_index is None:
        # Boundaries belong to the range that STARTS there; the only
        # covered point the strict form misses is the final range's end.
        if not ranges or freq_hz != ranges[-1].end_hz:
            return None
        range_index = ranges[-1].range_index
    return range_index, edge


def acquisition_query_from_wire_tuple(
    wire: tuple[int, ...],
    *,
    receiver: int | None = None,
) -> AcquisitionQuery:
    """Decode a command-map wire tuple into a lossless acquisition query."""

    command, sub, data = decode_wire_tuple(wire)
    return AcquisitionQuery(command, sub=sub, data=data, receiver=receiver)


def wire_parts_for_query(
    query: AcquisitionQuery,
    scope_receiver: int,
) -> tuple[int, int | None, bytes]:
    """Compute the wire ``(command, sub, data)`` for one acquisition query.

    cmd29-wraps a receiver-routed query, and substitutes *scope_receiver*
    into byte 0 of a 0x27 selector-form read (``query.sub`` in
    ``SCOPE_RECEIVER_SELECTOR_SUBS`` and ``query.data`` non-empty).
    """
    if query.receiver is not None:
        inner = bytes([query.receiver, query.command])
        if query.sub is not None:
            inner += bytes([query.sub])
        return 0x29, None, inner + query.data
    if (
        query.command == 0x27
        and query.sub in SCOPE_RECEIVER_SELECTOR_SUBS
        and query.data
    ):
        return query.command, query.sub, bytes([scope_receiver]) + query.data[1:]
    return query.command, query.sub, query.data


def read_identity_for_query(
    query: AcquisitionQuery,
    scope_receiver: int,
    supports_cmd29: CivCmd29Support,
) -> CivRequestKey | None:
    """The read identity a query goes out under (MOR-4058).

    Routed exactly as the acquisition executor routes it
    (:func:`civ_route_for_query`), so a refused read names only the declared
    path whose own read it was; ``None`` when the query cannot be sent.
    """

    routed = civ_route_for_query(query, supports_cmd29)
    if routed is None:
        return None
    command, sub, data = wire_parts_for_query(routed, scope_receiver)
    frame = build_civ_frame(0x00, CONTROLLER_ADDR, command, sub=sub, data=data)
    return read_identity_from_frame(parse_civ_frame(frame))


def _reads_unselected_vfo(
    profile: RadioProfile, transport: RadioTransport | None
) -> bool:
    """Whether this link's 0x25/0x26 selector 01 names the unselected VFO.

    The decoder's own rule (``_civ_rx._observations_from_frame``): a
    ``selected_unselected`` link on a single-receiver ``ab`` profile, or a
    profile whose split TX lives on the unselected VFO inside MAIN. An
    ``absolute`` link has no such role (MOR-5463), and neither has a
    ``none`` one (MOR-4565: on the G7250 over LAN, selector 01 answers the
    VFO that was not selected when the session connected, a VFO no leaf
    of the state names).
    """
    if profile.split_tx_target == "main_unselected":
        return True
    return (
        profile.receiver_count == 1
        and _vfo_readback_for_transport(profile, transport) == "selected_unselected"
    )


def acquisition_query_resolver_for_profile(
    profile: RadioProfile,
    *,
    fixed_edge_slot: Callable[[], tuple[int, int] | None] | None = None,
    transport: RadioTransport | None = None,
) -> AcquisitionQueryResolver:
    """Bind getters; senders supply the live fixed-edge slot.

    Without a supplier the fixed-edge frame is only an identity template
    for refusal mapping and startup diagnostics.
    """

    command_map = profile.command_map

    def from_getter(
        getter: str | None,
        *,
        receiver: int | None = None,
    ) -> AcquisitionQuery | None:
        if getter is None or command_map is None or not command_map.has(getter):
            return None
        return acquisition_query_from_wire_tuple(
            command_map.get(getter),
            receiver=receiver,
        )

    def resolve_freq_mode(path: FieldPath, receiver: int) -> AcquisitionQuery | None:
        slot = None if path.slot is None else path.slot.value
        # MOR-5463: on an absolute link the unselected role does not exist —
        # 0x25/0x26 selectors there address A/B, so an unselected read must
        # never go out (its answer would be a slot's, or the selected
        # VFO's, data under the wrong name). MOR-4565: the same on a `none`
        # link, where selector 01 names a VFO the state has no leaf for.
        if (
            slot == "unselected"
            and (
                _absolute_vfo_frequency_readback(profile, transport)
                or not _reads_unselected_vfo(profile, transport)
            )
        ):
            return None
        if (
            _absolute_vfo_frequency_readback(profile, transport)
            and path.name == "freq_hz"
        ):
            if slot in {"active", None}:
                return from_getter("get_freq")
            if slot in {"A", "B"}:
                return from_getter(
                    "get_selected_freq" if slot == "A" else "get_unselected_freq"
                )
        # On an absolute link the 0x26 selectors are not the selected/
        # unselected pair (LIVE G7250 LAN 2026-12-07: 26 01 answers the
        # selected VFO), so the selected mode is read with 04.
        if (
            _absolute_vfo_frequency_readback(profile, transport)
            and path.name in {"mode", "filter_num"}
            and slot in {"active", None}
        ):
            return from_getter("get_mode")
        if slot in {"A", "B"} or (slot == "unselected" and receiver != 0):
            return None
        selected = receiver == 0 and slot != "unselected"
        if path.name == "freq_hz":
            getter = "get_selected_freq" if selected else "get_unselected_freq"
        elif path.name in {"mode", "filter_num"}:
            getter = "get_selected_mode" if selected else "get_unselected_mode"
        elif path.name == "filter_width":
            return from_getter(
                "get_filter_width" if slot != "unselected" else None,
                receiver=receiver,
            )
        elif path.name == "data_mode":
            return from_getter(
                "get_data_mode" if slot != "unselected" else None,
                receiver=receiver,
            )
        else:
            getter = None
        return from_getter(getter)

    def resolve(path: FieldPath) -> AcquisitionQuery | None:
        scope = path.scope.value
        family = path.family.value
        if scope == "receiver":
            receiver = _RECEIVER_IDS.get(path.receiver_id or "")
            if receiver is None or not profile.supports_receiver(receiver):
                return None
            if family == "freq_mode":
                return resolve_freq_mode(path, receiver)
            if family == "meters":
                getter = "get_s_meter" if path.name == "s_meter" else None
            elif family == "operator_toggles":
                if (
                    path.name in _TONE_SQUELCH_TYPE_GETTERS
                    and command_map is not None
                    and command_map.has("get_tone_squelch_type")
                ):
                    getter = _TONE_SQUELCH_TYPE_GETTERS[path.name]
                else:
                    getter = _RECEIVER_TOGGLE_GETTERS.get(path.name)
            elif family == "operator_controls":
                getter = _RECEIVER_CONTROL_GETTERS.get(path.name)
            else:
                getter = None
            return from_getter(getter, receiver=receiver)
        if scope == "scope_controls":
            getter = _SCOPE_CONTROL_GETTERS.get(path.name)
            query = from_getter(getter)
            if query is None:
                return None
            if getter == "get_scope_fixed_edge":
                slot = fixed_edge_slot() if fixed_edge_slot is not None else (1, 1)
                if slot is None:
                    return None
                frame = parse_civ_frame(
                    get_scope_fixed_edge(
                        0x00,
                        from_addr=0x00,
                        cmd_map=command_map,
                        range_index=slot[0],
                        edge=slot[1],
                    )
                )
                return AcquisitionQuery(
                    frame.command,
                    sub=frame.sub,
                    data=frame.data,
                )
            if query.command == 0x27 and query.sub in SCOPE_RECEIVER_SELECTOR_SUBS:
                return AcquisitionQuery(
                    query.command,
                    sub=query.sub,
                    data=bytes([SCOPE_SELECTOR_MAIN]) + query.data,
                )
            return query
        if scope != "global":
            return None
        if family == "meters":
            getter = _GLOBAL_METER_GETTERS.get(path.name)
        elif family == "slow_state":
            getter = "get_main_sub_band" if path.name == "active" else None
        elif family == "tx_state":
            getter = _GLOBAL_TX_STATE_GETTERS.get(path.name)
        elif family == "operator_controls":
            getter = _GLOBAL_CONTROL_GETTERS.get(path.name)
        else:
            getter = None
        return from_getter(getter)

    return resolve


def _unaddressable_vfo_role_paths(
    profile: RadioProfile,
    acquisition: RadioAcquisitionProfile,
    transport: RadioTransport,
) -> frozenset[FieldPath]:
    """Declared VFO-role leaves the transport's 0x25/0x26 meaning cannot read.

    The same rule as :func:`acquisition_query_resolver_for_profile`: an
    absolute link has no unselected role, a selected/unselected link has
    no A/B slot read, and a ``none`` link (MOR-4565) has neither.
    """
    if _absolute_vfo_frequency_readback(profile, transport):
        unaddressable = frozenset({VfoSlot.UNSELECTED})
    elif _reads_unselected_vfo(profile, transport):
        unaddressable = frozenset({VfoSlot.A, VfoSlot.B})
    else:
        unaddressable = frozenset({VfoSlot.A, VfoSlot.B, VfoSlot.UNSELECTED})
    return frozenset(
        path
        for path in acquisition.pollable_paths()
        if path.family is FieldFamily.FREQ_MODE and path.slot in unaddressable
    )


def acquisition_profile_for_transport(
    profile: RadioProfile, transport: RadioTransport | None
) -> RadioAcquisitionProfile | None:
    """The profile's acquisition declaration for one connection (MOR-5463).

    A profile whose ``[vfo].readback_by_transport`` gives 0x25/0x26 a
    different meaning per link declares the VFO-role leaves of every link
    (A/B slots for an absolute link, the unselected pair for a
    selected/unselected one). On a given transport the leaves it cannot
    read but another transport of the radio can are not declared, so the
    scheduler neither polls them nor waits for them at startup. A leaf no
    transport can read stays declared and keeps failing loudly, and an
    unknown or remote transport keeps the whole declaration.
    """
    acquisition = profile.state_acquisition
    if acquisition is None or transport not in (
        RadioTransport.SERIAL,
        RadioTransport.LAN,
    ):
        return acquisition
    others = [
        other
        for other in (RadioTransport.SERIAL, RadioTransport.LAN)
        if other is not transport
        and (other is not RadioTransport.LAN or profile.has_lan)
    ]
    unaddressable = _unaddressable_vfo_role_paths(profile, acquisition, transport)
    addressable_elsewhere = frozenset(
        path
        for other in others
        for path in unaddressable
        if path not in _unaddressable_vfo_role_paths(profile, acquisition, other)
    )
    return acquisition.without_paths(addressable_elsewhere)


def build_state_queries(
    profile: RadioProfile,
    *,
    snapshot: StateSnapshot | None = None,
    transport: RadioTransport | None = None,
) -> list[AcquisitionQuery]:
    """Build the profile-declared list of CI-V state queries.

    Parameters
    ----------
    profile:
        Radio profile (model, cmd29 support, receiver count).
    snapshot:
        The caller's current state (MOR-3630). A path whose declared
        ``available_when`` clauses the snapshot contradicts (e.g. the
        IC-705 PBT read while MAIN reads FM) contributes no query, the
        same eligibility the scheduler applies to polling, priming and
        dispatch; a clause source the snapshot has not observed keeps the
        path (unknown counts as available). Without a snapshot every
        pollable path contributes.

    Returns
    -------
    list[AcquisitionQuery]
        Ordered list of lossless acquisition queries.
    """
    acquisition = profile.state_acquisition
    if acquisition is None:
        return []

    availability = (
        {} if snapshot is None else resolve_available_when(acquisition, snapshot)
    )
    # MOR-4387: the fixed-edge read addresses the slot of the scope
    # receiver's current band and the observed edge; without a snapshot that
    # slot is unknowable, so the sweep emits no 0x27 0x1E at all — never the
    # 01/01 default that published an unrelated slot's bounds.
    slot = scope_fixed_edge_slot(profile, snapshot) if snapshot is not None else None
    return _civ_queries(
        profile,
        (
            path
            for path in acquisition.pollable_paths()
            if availability.get(path) is not False
        ),
        fixed_edge_slot=lambda: slot,
        transport=transport,
    )


def availability_source_queries(
    profile: RadioProfile, *, transport: RadioTransport | None = None
) -> list[AcquisitionQuery]:
    """Build the reads of the fields that ``available_when`` clauses read.

    MOR-3630: :func:`build_state_queries` filters on the caller's snapshot, so
    a caller that is about to filter on possibly stale state (the initial or
    reconciliation sweep) reads these first and filters on what they return.
    Same resolver and cmd29 handling as the sweep itself; empty for a profile
    with no conditional path.
    """

    acquisition = profile.state_acquisition
    if acquisition is None:
        return []
    return _civ_queries(
        profile,
        dict.fromkeys(
            source
            for policy in acquisition.field_policies.values()
            for clause in policy.available_when
            for source in clause.sources
        ),
        transport=transport,
    )


def _civ_queries(
    profile: RadioProfile,
    paths: Iterable[FieldPath],
    *,
    fixed_edge_slot: Callable[[], tuple[int, int] | None] | None = None,
    transport: RadioTransport | None = None,
) -> list[AcquisitionQuery]:
    """Resolve ``paths`` to wire queries: de-duplicated, cmd29-checked, ordered."""

    resolve = acquisition_query_resolver_for_profile(
        profile, fixed_edge_slot=fixed_edge_slot, transport=transport
    )
    queries: list[AcquisitionQuery] = []
    seen: set[AcquisitionQuery] = set()
    for path in paths:
        query = resolve(path)
        if query is None:
            continue
        if query.receiver is not None and not profile.supports_cmd29(
            query.command, query.sub
        ):
            if query.receiver != 0:
                continue
            query = replace(query, receiver=None)
        if query in seen:
            continue
        seen.add(query)
        queries.append(query)
    return queries


_TX_TARGET_PATH = FieldPath.global_("tx_state", "tx_target")

# Fallback for the derived tx_target field's own freshness TTL when a
# profile has no [state_acquisition] block at all (MOR-1496 review R3, F1
# follow-up). Renamed from ``_TX_TARGET_MIN_MAX_AGE`` (MOR-1501, #2422
# review) — despite the "MIN" naming this is a straight substitute, not a
# ``max()``-clamped floor: when a profile has no acquisition policy at all
# there is no computed TTL to clamp against, so ``tx_target_max_age`` swaps
# this value in outright. ``4 * fast_interval`` alone is not a defensible
# TX-gate horizon: on a LAN profile (25ms fast interval) that floors to
# 0.1s, which the verifier measured causing 6.6 stale-transitions/s on an
# idle IC-705 (no [state_acquisition] block). Matches the concrete 3.0s
# ``freshness_ttl_seconds`` IC-7300's own ``[state_acquisition]`` block
# already uses for this same field via ``policy_for`` — not the unrelated
# generic ``AcquisitionPolicy`` dataclass default (15.0s, calibrated for
# slower-changing fields, not a TX gate).
_TX_TARGET_FALLBACK_MAX_AGE: float = 3.0


def tx_target_max_age(profile: RadioProfile) -> float:
    """TTL for the derived ``global.tx_state.tx_target`` field (MOR-2223).

    Without a finite max_age, ``StateStore.mark_stale_due`` skips the field
    forever (it only ages entries with ``max_age`` set — see its own
    docstring), so a stale input would silently freeze ``tx_target`` at its
    last FRESH value instead of degrading — a fail-open on a TX gate.
    Single source for both ``RadioPoller._tx_target_max_age`` (the poller's
    own republish check) and ``CivRuntime._observation`` (the value the
    field is actually stamped with when a CI-V response derives it): the two
    used to compute this independently, and only one of the two fell back to
    a finite value when the profile had no ``[state_acquisition]`` block.

    Reuses the profile's declared TTL for this path — ``policy_for`` falls
    back to ``default_policy`` for any path with no declared capability
    (3.0s on IC-7300) — falling back to ``_TX_TARGET_FALLBACK_MAX_AGE`` when
    the profile has no ``state_acquisition`` block, or when the resolved
    policy leaves ``freshness_ttl_seconds`` unset.
    """
    acquisition = profile.state_acquisition
    if acquisition is None:
        return _TX_TARGET_FALLBACK_MAX_AGE
    ttl = acquisition.policy_for(_TX_TARGET_PATH).freshness_ttl_seconds
    return ttl if ttl is not None else _TX_TARGET_FALLBACK_MAX_AGE
