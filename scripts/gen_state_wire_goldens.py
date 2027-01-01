#!/usr/bin/env python3
"""Regenerate the golden wire payloads the frontend client chain is tested on.

For every profile in ``rigs/*.toml``, a ``WebServer`` built with no radio and
``WebConfig(radio_model=<model>)`` produces:

- ``capabilities``: the body of ``GET /api/v1/capabilities``;
- ``allUnobserved``: ``WebServer.build_state_update_envelope(force_full=True)``
  over an empty StateStore;
- ``allObserved``: the same call after every field path the profile's
  ``[state_acquisition]`` declares has been observed once. A profile with no
  ``[state_acquisition]`` block declares nothing, so it has no ``allObserved``.
- ``micGainRefused``, ``micGainRecovered`` and ``micGainCapabilities``
  (FTX-1): capabilities and full envelopes from one CW-to-USB CAT session
  that refuses ``MG;`` in CW and answers in USB. ``refusedMicGainFieldStatus``
  is the refusal envelope's public field-status row.
- ``attAboveLimit`` / ``attRecovered`` (FTX-1): MAIN at 76 MHz, then
  70 MHz with an ATT readback (either side of the 75 MHz edge), served by ``WebServer._serve_state``
  and carried in the matching full WS envelopes.
- ``polledSquelch*`` (MOR-3630): for every Icom CI-V profile that polls the
  receiver ``squelch`` level, the capabilities body and the ``full`` envelope
  the web server builds around a real ``IcomRadio`` after one polled CI-V
  0x14 0x03 squelch-level reply (``Raised``: 128, ``Zero``: 0) or none at all
  ("Unanswered"). ``polledSquelchDeltaRaised``/``polledSquelchDeltaZero`` are
  the live ``delta`` envelopes the same server builds when a reply moves the
  level after a full baseline built from the opposite one.
  ``polledSquelchLeafStreamRaised`` (MOR-4206) is what a control client that
  asked for leaf deltas receives when the level rises from 0: the baseline
  ``register_control_event_queue(..., leaf_deltas=True)`` returns, then the
  ``deltaVersion: 2`` frame the next broadcast queues for it. The radio
  ingests the reply through its own CI-V state-cache path, so the SQL tag's
  wire inputs (the ``squelch`` value, its ``fieldStatus`` row, the
  ``squelch`` capability tag only a radio-backed server publishes) come
  from the producers, not from this script.

``_EXCLUDED_MODELS`` profiles contribute a ``capabilities`` entry only: their
state payloads are left out to keep the committed file small.

- ``connectedLan`` / ``connectedLanCapabilities`` (MOR-5172, G7250): the
  capabilities body and the ``full`` envelope a LAN-connected server builds
  around a real ``IcomRadio`` after the radio's own CI-V receive path
  ingests the selected-receiver, selected frequency/mode, DATA and LAN width
  replies (only the hardware is faked, at the frame boundary). The
  no-radio capabilities body publishes no tags, so the
  ``filter_width_readback`` and ``scope`` tags and the observed width exist
  only here. The frontend companion
  ``semantic-scope-projection.component.test.ts`` replays both documents
  through the real ws-client and scope wiring. MOR-4565: the shipped G7250
  has ``unlabeled`` registers over LAN (no A/B identity, and the capabilities body says the
  link does not report a VFO change made on the radio), so the
  ``connectedLanAbsolute*`` entries are produced on the synthetic absolute
  profile of MOR-5291 (``tests/_g7250_absolute_profile.py``) and keep
  documenting that shape for the frontend's absolute path.
- ``slottedAbBands`` / ``slottedAbBandsCapabilities`` (MOR-4711, IC-705): the
  capabilities body and the ``full`` envelope a radio-backed server builds
  after the compatibility poller projection
  (``sync_state_store_from_radio_state``) observes a slotted A/B pair on two
  different bands (A 7.074 MHz / 40m, B 14.219 MHz / 20m, active A) with a
  3000 Hz receiver filter width. The no-radio ``allObserved`` case cannot
  carry this: the profile declares no slot leaves, and the no-radio
  capabilities body lacks the ``filter_width`` tag. The frontend companion
  ``VfoSurface.slotted-band-wire.isolated.test.ts`` replays the envelope
  through the real ws-client/store/adapter into the panel tray.

Observed values are fixed per field type, not calibrated readings. A declared
str or object field this script has no value for raises instead of getting a
placeholder. ``updatedAt``, every ``lastObservedMonotonic``,
``radioHealth.sinceMs``, ``connection.liveness.lastFrameAgeMs``,
``webrtc.available`` and the audio-jitter environment
variables are pinned, so a run does not vary with the clock, with aiortc being
installed, or with those variables.

Usage:
    python scripts/gen_state_wire_goldens.py           # write the golden
    python scripts/gen_state_wire_goldens.py --check   # exit 1 if it is stale
    python scripts/gen_state_wire_goldens.py --stdout  # print it only
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import os
import sys
from pathlib import Path
from typing import Any, cast
from unittest import mock

import pytest

# Repo layout: scripts/ -> repo root; the package lives under src/.
_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "src"))

from rigplane.backends.yaesu_cat import radio as _yaesu_radio_module  # noqa: E402
from rigplane.backends.yaesu_cat.observations import YaesuObservationAdapter  # noqa: E402
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio  # noqa: E402
from rigplane.backends.yaesu_cat.transport import (  # noqa: E402
    CatCommandRejected,
    CatTimeoutError,
)
from rigplane.commands._codec import bcd_encode_value  # noqa: E402
from rigplane.commands._frame import (  # noqa: E402
    CONTROLLER_ADDR,
    build_civ_frame,
    parse_civ_frame,
)
from rigplane.core._bounded_queue import BoundedQueue  # noqa: E402
from rigplane.core.radio_state import RadioState, VfoSlotState  # noqa: E402
from rigplane.core.state_pipeline_contracts import (  # noqa: E402
    DEFAULT_FIELD_REGISTRY,
    FieldFamily,
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.types import ToneSquelchType, bcd_encode  # noqa: E402
from rigplane.profiles import RadioProfile, get_radio_profile  # noqa: E402
from rigplane.profiles.rig_loader import discover_rigs  # noqa: E402
from rigplane.radio import IcomRadio  # noqa: E402
from rigplane.runtime import _civ_rx  # noqa: E402
from rigplane.runtime._state_queries import (  # noqa: E402
    build_state_queries,
    wire_parts_for_query,
)
from rigplane.web.runtime_helpers import declared_field_paths  # noqa: E402
from rigplane.web import server as _server_module  # noqa: E402
from rigplane.web.server import WebConfig, WebServer  # noqa: E402
from rigplane.testing.timing import VirtualClock  # noqa: E402

GOLDEN_PATH = (
    _REPO_ROOT
    / "frontend"
    / "src"
    / "lib"
    / "transport"
    / "__tests__"
    / "fixtures"
    / "state-wire-goldens.json"
)

_PINNED_UPDATED_AT = "2026-01-01T00:00:00+00:00"
_PINNED_MONOTONIC = 1000.0
_RECEIVE_CLOCK = VirtualClock(start=_PINNED_MONOTONIC)
_PINNED_SINCE_MS = 0
# The web server's own monotonic clock during a render. A delta carries
# ``radioHealth`` only when its whole-millisecond age changed since the
# baseline build (``_pin_volatile`` pins ``sinceMs`` only after that change
# detection), so on the real clock two builds inside one millisecond left it
# out and slower ones put it in. On this clock nothing moves unless a builder
# advances it: the two delta builders step it between their two builds.
_SERVER_CLOCK = VirtualClock(start=_PINNED_MONOTONIC)
_SERVER_CLOCK_STEP_S = 1.0
# MOR-3630/MOR-3845: radio-backed envelopes carry the live
# ``connection.liveness`` block whose frame age is wall-clock dependent.
_PINNED_LAST_FRAME_AGE_MS = 0
# Read by ``get_audio_rx_jitter_floor_ms`` / ``get_audio_rx_jitter_ceiling_ms``.
_JITTER_ENV_VARS = (
    "ICOM_AUDIO_RX_JITTER_FLOOR_MS",
    "ICOM_AUDIO_RX_JITTER_CEILING_MS",
)

# State payloads for these models stay out of the golden to keep the committed
# file small; their capabilities entries are still written.
_EXCLUDED_MODELS = frozenset({"IC-7300MK2", "X6100"})

# RFC 5737 documentation address: the radios below are never connected.
_UNCONNECTED_RADIO_HOST = "192.0.2.1"
# The squelch levels a polled CI-V 0x14 0x03 reply carries (0..255).
_SQUELCH_RAISED = 128
_SQUELCH_ZERO = 0
_POLLED_SQUELCH_CASES = (
    ("polledSquelchRaised", _SQUELCH_RAISED),
    ("polledSquelchZero", _SQUELCH_ZERO),
    ("polledSquelchUnanswered", None),
)
# (case, squelch level of the full baseline, squelch level of the reply that
# moves it): the live delta a connected client receives on the transition.
_POLLED_SQUELCH_DELTAS = (
    ("polledSquelchDeltaRaised", _SQUELCH_ZERO, _SQUELCH_RAISED),
    ("polledSquelchDeltaZero", _SQUELCH_RAISED, _SQUELCH_ZERO),
)
_SQUELCH_PATH = FieldPath.receiver("main", "operator_controls", "squelch")

_INT_BY_NAME = {"filter_width": 2400, "receiver": 0, "memory_channel": 1}
# The golden width carries a Hz value, so the radio-default flag is False.
_BOOL_BY_NAME = {"ptt": False, "filter_width_radio_default": False}


def _golden_value(path: FieldPath, value_type: str, profile: RadioProfile) -> object:
    """The observed value for one declared field path.

    ``active`` is MAIN, the TX target is MAIN and the scope receiver is 0,
    which the client's receiver-topology check accepts for a single-receiver
    profile.
    """
    if value_type == "bool":
        return _BOOL_BY_NAME.get(path.name, True)
    if value_type == "float":
        # ``ServerStatePublic`` types the global meter leaves as int.
        return 1 if path.family is FieldFamily.METERS else 0.5
    if value_type == "int":
        if path.name == "freq_hz":
            return profile.freq_ranges[0].bands[0].default
        return _INT_BY_NAME.get(path.name, 1)
    band = profile.freq_ranges[0].bands[0]
    if value_type == "str":
        by_name = {
            "active": "MAIN",
            "mode": profile.modes[0],
            "tone_squelch_type": ToneSquelchType.OFF.value,
            # MOR-5759 A2: the golden tuning state is memory mode on channel 1
            # (``_INT_BY_NAME``) with a tag. ``last_commanded_source`` /
            # ``last_recalled_channel`` (declared on the Icom profiles, whose
            # CI-V 07/08 are select-only) mirror what an ACKed recall would
            # leave behind.
            "tuning_source": "memory",
            "memory_channel_name": "TEST RPT",
            "last_commanded_source": "memory",
        }
    elif value_type == "object":
        by_name = {
            "tx_target": {
                "status": "known",
                "receiver": "MAIN",
                "slot": None,
                "frequencyHz": None,
            },
            "fixed_edge": {
                "range_index": 1,
                "edge": 1,
                "start_hz": band.start,
                "end_hz": band.end,
            },
        }
    else:
        raise ValueError(f"{path}: unknown value type {value_type!r}")
    if path.name not in by_name:
        raise ValueError(
            f"{path}: no golden value for {value_type} field {path.name!r}"
        )
    return by_name[path.name]


def _observe_declared(server: WebServer, profile: RadioProfile) -> None:
    acquisition = profile.state_acquisition
    if acquisition is None:
        raise ValueError(f"{profile.id} declares no state_acquisition")
    source = SourceMetadata(source="poll_response", provider=acquisition.provider)
    for path in sorted(declared_field_paths(acquisition), key=str):
        spec = DEFAULT_FIELD_REGISTRY.require(path)
        server.command_state_store.apply_current(
            Observation(
                path=path,
                value=_golden_value(path, spec.value_type, profile),
                source=source,
                timestamp_monotonic=_PINNED_MONOTONIC,
            )
        )


def _pin_volatile(payload: dict[str, Any], *, pin_observations: bool = True) -> None:
    """Pin the clock-derived fields of a public-state body or a delta's changes.

    A delta carries only the top-level keys that changed, so each pin applies
    only to a key the payload actually has.
    """
    if "updatedAt" in payload:
        payload["updatedAt"] = _PINNED_UPDATED_AT
    # The server derives the health age from the monotonic clock on every
    # build, so pin it or the golden varies with machine speed.
    radio_health = payload.get("radioHealth")
    if radio_health is not None and "sinceMs" in radio_health:
        radio_health["sinceMs"] = _PINNED_SINCE_MS
    # NOTE: the MOR-3845 ``connection.liveness.lastFrameAgeMs`` is pinned at
    # the source (``_pinned_liveness`` freezes ``connection_liveness_payload``
    # for the whole render), because pinning it here would be too late: the
    # delta change-detection already ran on the unpinned ages.
    if pin_observations:
        for status in payload.get("fieldStatus", {}).values():
            if "lastObservedMonotonic" in status:
                status["lastObservedMonotonic"] = _PINNED_MONOTONIC


def _full_envelope(
    server: WebServer, *, pin_observations: bool = True
) -> dict[str, Any]:
    envelope = server.build_state_update_envelope(force_full=True)
    _pin_volatile(envelope["data"], pin_observations=pin_observations)
    return cast("dict[str, Any]", envelope)


def _delta_envelope(server: WebServer) -> dict[str, Any]:
    """The next envelope after a full one: a ``delta`` of what changed."""
    envelope = server.build_state_update_envelope()
    if envelope["type"] != "delta":
        raise RuntimeError(f"expected a delta envelope, got {envelope['type']!r}")
    _pin_volatile(envelope["changed"])
    return cast("dict[str, Any]", envelope)


def _pin_leaf_volatile(envelope: dict[str, Any]) -> None:
    """Pin the clock-derived values a leaf delta's ``set`` operations carry."""
    pinned = []
    for path, value in envelope["set"]:
        holder: dict[str, Any] = {}
        node = holder
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = value
        _pin_volatile(holder)
        node = holder
        for key in path[:-1]:
            node = node[key]
        pinned.append([path, node[path[-1]]])
    envelope["set"] = pinned


def _capabilities(server: WebServer) -> dict[str, Any]:
    return asyncio.run(_capture_capabilities(server))


async def _capture_capabilities(server: WebServer) -> dict[str, Any]:
    listener = await asyncio.start_server(server._accept_client, "127.0.0.1", 0)
    try:
        host, port = listener.sockets[0].getsockname()[:2]
        reader, writer = await asyncio.open_connection(host, port)
        try:
            writer.write(
                b"GET /api/v1/capabilities HTTP/1.1\r\n"
                b"Host: localhost\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            # A bound for a stuck run only: the first request imports the
            # optional WebRTC stack, which a loaded CI host can draw out
            # past a few seconds (MOR-5212).
            response = await asyncio.wait_for(reader.read(), timeout=25.0)
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        listener.close()
        await listener.wait_closed()
    head, _, body = response.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0]
    if status_line != b"HTTP/1.1 200 OK":
        raise RuntimeError(f"capabilities request failed: {status_line!r}")
    capabilities = cast("dict[str, Any]", json.loads(body))
    capabilities["webrtc"]["available"] = False
    return capabilities


@functools.cache
def polled_squelch_models() -> tuple[str, ...]:
    """The golden models whose profile polls the main receiver ``squelch`` level.

    Icom CI-V profiles only: the polled reply is a CI-V frame. The
    capabilities-only ``_EXCLUDED_MODELS`` contribute no state payloads.
    """
    models = []
    for model in sorted(discover_rigs(_REPO_ROOT / "rigs")):
        acquisition = get_radio_profile(model).state_acquisition
        if (
            model not in _EXCLUDED_MODELS
            and acquisition is not None
            and acquisition.provider == "icom_civ"
            and _SQUELCH_PATH in acquisition.pollable_paths()
        ):
            models.append(model)
    return tuple(models)


def _polled_squelch_reply(profile: RadioProfile, level: int) -> bytes:
    """The radio's answer to the profile's own polled main-receiver 0x14 0x03.

    The wire form (plain, or cmd29-wrapped on dual-receiver Icoms) comes from
    the profile's built state queries, the same ones the scheduler sends.
    """
    query = next(
        query
        for query in build_state_queries(profile)
        if query.command == 0x14 and query.sub == 0x03 and query.receiver in (None, 0)
    )
    command, sub, data = wire_parts_for_query(query, 0)
    return build_civ_frame(
        CONTROLLER_ADDR,
        profile.civ_addr,
        command,
        sub=sub,
        data=data + bcd_encode_value(level, byte_count=2),
    )


def _ingest_polled_reply(radio: IcomRadio, model: str, level: int) -> None:
    reply = _polled_squelch_reply(get_radio_profile(model), level)
    # Whether a reply re-stamps the liveness-inferred power_on depends on the
    # receive clock (``_civ_rx.py: CivRuntime._inferred_power_on_due``), so
    # replies arrive on this clock, one second apart, however fast this runs.
    _RECEIVE_CLOCK.advance(1.0)
    with pytest.MonkeyPatch.context() as patch:
        _RECEIVE_CLOCK.scope_to(patch, _civ_rx)
        radio._update_state_cache_from_frame(parse_civ_frame(reply))


def _polled_squelch_radio(model: str, level: int | None) -> IcomRadio:
    """A real, never-connected radio after one polled reply (or none)."""
    radio = IcomRadio(_UNCONNECTED_RADIO_HOST, model=model)
    if level is not None:
        _ingest_polled_reply(radio, model, level)
    return radio


def _polled_squelch_server(model: str, level: int | None) -> WebServer:
    """A web server around that radio."""
    return WebServer(_polled_squelch_radio(model, level), WebConfig(radio_model=model))


def _polled_squelch_delta(
    model: str, baseline_level: int, reply_level: int
) -> dict[str, Any]:
    """The live delta after a polled reply moves the squelch level from the baseline."""
    radio = _polled_squelch_radio(model, baseline_level)
    server = WebServer(radio, WebConfig(radio_model=model))
    server.build_state_update_envelope(force_full=True)
    _ingest_polled_reply(radio, model, reply_level)
    _SERVER_CLOCK.advance(_SERVER_CLOCK_STEP_S)  # the health age moves between builds
    return _delta_envelope(server)


def _polled_squelch_leaf_stream(
    model: str, baseline_level: int, reply_level: int
) -> list[dict[str, Any]]:
    """A leaf-delta client's baseline, then the frame queued on the flip."""
    radio = _polled_squelch_radio(model, baseline_level)
    server = WebServer(radio, WebConfig(radio_model=model))
    queue: BoundedQueue[dict[str, Any]] = BoundedQueue(maxsize=4)
    baseline = cast(
        "dict[str, Any]",
        server.register_control_event_queue(queue, leaf_deltas=True),
    )
    _ingest_polled_reply(radio, model, reply_level)
    _SERVER_CLOCK.advance(_SERVER_CLOCK_STEP_S)  # the health age moves between builds
    server._broadcast_state_update(force=True)
    events = [queue.get_nowait() for _ in range(queue.qsize())]
    if [event["type"] for event in events] != ["state_update"]:
        raise RuntimeError(f"expected one queued state update, got {events!r}")
    delta = cast("dict[str, Any]", events[0]["data"])
    if delta.get("deltaVersion") != 2:
        raise RuntimeError(f"expected a leaf delta, got {delta!r}")
    _pin_volatile(baseline["data"])
    _pin_leaf_volatile(delta)
    return [baseline, delta]


def _build_polled_squelch_goldens(model: str) -> dict[str, Any]:
    golden: dict[str, Any] = {
        case: _full_envelope(_polled_squelch_server(model, level))
        for case, level in _POLLED_SQUELCH_CASES
    }
    for case, baseline_level, reply_level in _POLLED_SQUELCH_DELTAS:
        golden[case] = _polled_squelch_delta(model, baseline_level, reply_level)
    golden["polledSquelchLeafStreamRaised"] = _polled_squelch_leaf_stream(
        model, _SQUELCH_ZERO, _SQUELCH_RAISED
    )
    golden["polledSquelchCapabilities"] = _capabilities(
        _polled_squelch_server(model, None)
    )
    return golden


# MOR-4711: the capture scenario — a slotted A/B pair whose two slots sit on
# different bands, with an observed receiver filter width. The no-radio
# ``allObserved`` case cannot carry it: the profile declares no slot leaves,
# so only the compatibility poller projection
# (``WebServer.sync_state_store_from_radio_state``) observes them, and the
# radio-backed server publishes the ``filter_width`` capability tag the
# no-radio capabilities body lacks. The projection skips a field whose value
# equals the RadioState default, and ``active_slot`` defaults to "A": the
# scenario selects B first and then A, so the final observed "A" is the same
# observation a live select-back produces.
_SLOTTED_AB_MODEL = "IC-705"
_SLOTTED_AB_A_HZ = 7_074_000  # 40m
_SLOTTED_AB_B_HZ = 14_219_000  # 20m
_SLOTTED_AB_WIDTH_HZ = 3000


def _build_slotted_ab_bands_goldens(model: str) -> dict[str, Any]:
    radio = IcomRadio(_UNCONNECTED_RADIO_HOST, model=model)
    server = WebServer(radio, WebConfig(radio_model=model))
    state = RadioState()
    state.active = "MAIN"
    receiver = state.main
    receiver.vfo_a = VfoSlotState(freq_hz=_SLOTTED_AB_A_HZ, mode="USB")
    receiver.vfo_b = VfoSlotState(freq_hz=_SLOTTED_AB_B_HZ, mode="USB")
    receiver.filter_width = _SLOTTED_AB_WIDTH_HZ
    receiver.active_slot = "B"
    server.sync_state_store_from_radio_state(state)
    receiver.active_slot = "A"
    server.sync_state_store_from_radio_state(state)
    return {
        "slottedAbBands": _full_envelope(server),
        "slottedAbBandsCapabilities": _capabilities(server),
    }


# MOR-5172: the connected G7250 over LAN. The no-radio ``allObserved``
# case cannot carry this: with no radio attached the server publishes no
# capability tags at all, so the loader-derived ``filter_width_readback``
# tag, the LAN ``scope`` tag and every observed width/frequency/mode/filter
# fact below exist only when a real ``IcomRadio`` backs the server. The
# radio is never connected — the hardware is faked at the CI-V frame
# boundary with the shared frame builders, and each frame lands through
# the radio's real CI-V receive path (``_update_state_cache_from_frame``,
# the same handler the polled-squelch cases use), so the store
# observations, the capabilities body (``GET /api/v1/capabilities``) and the
# full envelope (``build_state_update_envelope``) are the server's own.
# After the MOR-5291 revert, the selected frequency and mode come from
# 0x03 and 0x04. The fixture uses 1 825 000 Hz and USB FIL2; the
# 0x1A 0x03 LAN width is a binary index (MOR-5172), with index 28
# resolving to 2400 Hz in the SSB table.
_CONNECTED_G7250_FREQ_HZ = 1_825_000
_CONNECTED_G7250_WIDTH_INDEX = 28  # LAN binary index -> 2400 Hz (SSB)


def _build_connected_g7250_scenario(
    slot_frequencies: tuple[int | None, int | None] | None,
    confirmed_slot: str | None = None,
    *,
    profile: RadioProfile | None = None,
) -> dict[str, Any]:
    """One connected G7250 session, optionally with the 0x25 00/01 A/B replies
    (a None slot never answered) and an acknowledged selected slot.

    ``profile`` replaces the shipped G7250 profile: the absolute A/B cases
    pass ``_absolute_g7250_profile()`` (MOR-4565)."""
    radio = IcomRadio(_UNCONNECTED_RADIO_HOST, model="G7250", profile=profile)
    server = WebServer(radio, WebConfig(radio_model="G7250"))

    def ingest(command: int, sub: int | None, data: bytes) -> None:
        frame = parse_civ_frame(
            build_civ_frame(
                CONTROLLER_ADDR, radio._radio_addr, command, sub=sub, data=data
            )
        )
        radio._update_state_cache_from_frame(frame)

    # The 0x07 0xD2 selected-receiver answer the connect flow asks for
    # (MAIN selected), then the selected-VFO frequency/mode reads, the DATA
    # read and the LAN width read — the exact replies a connected G7250 gives its
    # poller, in poll order.
    clock = VirtualClock(start=_PINNED_MONOTONIC)
    with pytest.MonkeyPatch.context() as patch:
        clock.scope_to(patch, _civ_rx)
        clock.scope_to(patch, _server_module)
        ingest(0x07, None, bytes([0xD2, 0]))
        ingest(0x03, None, bcd_encode(_CONNECTED_G7250_FREQ_HZ))
        if slot_frequencies is not None:
            for selector, frequency in enumerate(slot_frequencies):
                if frequency is not None:
                    ingest(0x25, None, bytes([selector]) + bcd_encode(frequency))
        if confirmed_slot is not None:
            # MOR-5388: the radio's FB to `07 00/01`, published by the runtime's
            # own selected-slot path.
            radio._publish_absolute_slot(
                confirmed_slot,
                frame=parse_civ_frame(
                    build_civ_frame(CONTROLLER_ADDR, radio._radio_addr, 0xFB)
                ),
            )
        ingest(0x04, None, bytes([1, 2]))  # USB, FIL2
        ingest(0x1A, 0x06, bytes([0, 0]))  # DATA off (LIVE reply 2026-12-24)
        ingest(0x1A, 0x03, bytes([_CONNECTED_G7250_WIDTH_INDEX]))
        connected = _full_envelope(server, pin_observations=False)
        # The next width poll arrives one second after the baseline.
        clock.advance(_SERVER_CLOCK_STEP_S)
        ingest(0x1A, 0x03, bytes([_CONNECTED_G7250_WIDTH_INDEX]))
        polled = _full_envelope(server, pin_observations=False)
    return {
        "capabilities": _capabilities(server),
        "connected": connected,
        "polled": polled,
    }


# MOR-5291: absolute 0x25 A/B frequencies beside 0x03, with no select-VFO ACK.
# "Distinct" puts B on the 0x03 frequency, the unique match that used to be read
# as "B is selected"; "equal" puts both slots on it.
_G7250_SLOT_CASES: dict[str, tuple[int | None, int | None]] = {
    "Distinct": (7_100_000, _CONNECTED_G7250_FREQ_HZ),
    "Equal": (_CONNECTED_G7250_FREQ_HZ, _CONNECTED_G7250_FREQ_HZ),
    # MOR-5382: only one slot has answered so far.
    "OnlyA": (7_100_000, None),
    "OnlyB": (None, 7_100_000),
}

# MOR-5388: an acknowledged selected slot beside the same replies. The marker
# belongs on the confirmed slot only while 0x03 shows that slot's frequency:
# "ConfirmedMismatch" confirms A while 0x03 shows B's frequency.
_G7250_CONFIRMED_CASES: dict[str, tuple[tuple[int | None, int | None], str]] = {
    "ConfirmedA": ((_CONNECTED_G7250_FREQ_HZ, 7_100_000), "A"),
    "ConfirmedB": ((7_100_000, _CONNECTED_G7250_FREQ_HZ), "B"),
    "ConfirmedEqualB": ((_CONNECTED_G7250_FREQ_HZ, _CONNECTED_G7250_FREQ_HZ), "B"),
    "ConfirmedMismatch": ((7_100_000, _CONNECTED_G7250_FREQ_HZ), "A"),
    # The acknowledgement arrives before any 0x25 answer, then one slot answers.
    "ConfirmedNoSlots": ((None, None), "A"),
    "ConfirmedOnlyA": ((_CONNECTED_G7250_FREQ_HZ, None), "A"),
}


def _absolute_g7250_profile() -> RadioProfile:
    """The G7250 as the absolute A/B link of MOR-5291, from the tests' helper.

    MOR-4565: no shipped transport of the G7250 reads VFO A/B any more, so
    the ``connectedLanAbsolute*`` cases run on this synthetic profile."""
    test_paths = [str(_REPO_ROOT / "tests"), str(_REPO_ROOT)]
    with mock.patch.object(sys, "path", [*test_paths, *sys.path]):
        from _g7250_absolute_profile import absolute_g7250

    return absolute_g7250()


def _build_connected_g7250_goldens() -> dict[str, Any]:
    steady = _build_connected_g7250_scenario(None)
    golden: dict[str, Any] = {
        "connectedLanCapabilities": steady["capabilities"],
        "connectedLan": steady["connected"],
        "connectedLanPolled": steady["polled"],
    }
    absolute = _absolute_g7250_profile()
    for name, slots in _G7250_SLOT_CASES.items():
        case = _build_connected_g7250_scenario(slots, profile=absolute)
        golden[f"connectedLanAbsolute{name}"] = case["connected"]
        golden[f"connectedLanAbsolute{name}Polled"] = case["polled"]
    for name, (slots, confirmed) in _G7250_CONFIRMED_CASES.items():
        case = _build_connected_g7250_scenario(slots, confirmed, profile=absolute)
        golden[f"connectedLanAbsolute{name}"] = case["connected"]
        golden[f"connectedLanAbsolute{name}Polled"] = case["polled"]
    return golden


async def _build_mic_gain_goldens(config: WebConfig) -> dict[str, Any]:
    # Reuse the startup test's radio replies at the CAT transport boundary.
    test_paths = [str(_REPO_ROOT / "tests"), str(_REPO_ROOT)]
    with mock.patch.object(sys, "path", [*test_paths, *sys.path]):
        from test_startup_state_gate import (
            _Ftx1ModeDependentMicGain,
            _ftx1_table_refused_tx,
        )

    fake = _Ftx1ModeDependentMicGain(
        mode_code="3", recorded_answers=_ftx1_table_refused_tx()
    )
    fake.hold("TX", "0")

    async def query(command: str, **_kwargs: Any) -> str:
        reply = fake._reply_for(command.removesuffix(";"))
        if reply == "?;":
            raise CatCommandRejected(f"Radio rejected {command!r}", command=command)
        if reply is None:
            raise CatTimeoutError(f"No answer to {command!r}", command=command)
        return reply.removesuffix(";")

    radio = YaesuCatRadio(device="/dev/null", profile="ftx1")
    server = WebServer(radio, config)
    clock = VirtualClock(start=_PINNED_MONOTONIC)
    adapter = YaesuObservationAdapter.from_radio(radio, clock=clock)
    with pytest.MonkeyPatch.context() as patch:
        clock.scope_to(patch, _yaesu_radio_module)
        patch.setattr(radio._transport, "_connected", True)
        patch.setattr(radio._transport, "query", query)
        observations = await adapter.poll_medium() + await adapter.poll_tx_controls()
        for observation in observations:
            server.command_state_store.apply_current(observation)
        refused = _full_envelope(server)
        capabilities = await _capture_capabilities(server)

        fake.change_mode_from_front_panel("2")
        clock.advance(1.0)
        observations = await adapter.poll_medium() + await adapter.poll_tx_controls()
        for observation in observations:
            server.command_state_store.apply_current(observation)
        recovered = _full_envelope(server)

        # MOR-5710: share HTTP-handler responses with the frontend ATT replay.
        source = SourceMetadata(source="poll_response", provider="yaesu_cat")
        store = server.command_state_store
        store.apply_current(
            Observation(
                path=FieldPath.global_("slow_state", "active"),
                value="MAIN",
                source=source,
                timestamp_monotonic=clock.now,
            )
        )
        freq = FieldPath.active("main", "freq_mode", "freq_hz")
        store.apply_current(
            Observation(
                path=freq,
                value=76_000_000,
                source=source,
                timestamp_monotonic=clock.now,
                max_age=2.0,
            )
        )
        att_above_limit = await _capture_http_state_envelope(server)

        store.apply_current(
            Observation(
                path=freq,
                value=70_000_000,
                source=source,
                timestamp_monotonic=clock.now,
                max_age=2.0,
            )
        )
        store.apply_current(
            Observation(
                path=FieldPath.receiver("main", "operator_controls", "att"),
                value=int(await radio.read_attenuator(0)),
                source=source,
                timestamp_monotonic=clock.now,
                max_age=2.0,
            )
        )
        att_recovered = await _capture_http_state_envelope(server)

    return {
        "micGainCapabilities": capabilities,
        "micGainRefused": refused,
        "micGainRecovered": recovered,
        "refusedMicGainFieldStatus": refused["data"]["fieldStatus"]["micGain"],
        "attAboveLimit": att_above_limit,
        "attRecovered": att_recovered,
    }


async def _capture_http_state_envelope(server: WebServer) -> dict[str, Any]:
    listener = await asyncio.start_server(server._accept_client, "127.0.0.1", 0)
    try:
        host, port = listener.sockets[0].getsockname()[:2]
        reader, writer = await asyncio.open_connection(host, port)
        try:
            writer.write(
                b"GET /api/v1/state HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            raw = await asyncio.wait_for(reader.read(), timeout=5.0)
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        listener.close()
        await listener.wait_closed()
    head, _, body = raw.partition(b"\r\n\r\n")
    if head.split(b"\r\n", 1)[0] != b"HTTP/1.1 200 OK":
        raise RuntimeError(f"state request failed: {head!r}")
    response = json.loads(body)
    _pin_volatile(response)
    envelope = _full_envelope(server)
    if envelope["data"] != response:
        raise RuntimeError("HTTP state differs from the WS full-state body")
    envelope["data"] = response
    return envelope


def _build_profile_goldens(model: str) -> dict[str, Any]:
    profile = get_radio_profile(model)
    config = WebConfig(radio_model=model)
    empty = WebServer(None, config)
    if model in _EXCLUDED_MODELS:
        return {"capabilities": _capabilities(empty)}
    golden: dict[str, Any] = {
        "allUnobserved": _full_envelope(empty),
        "capabilities": _capabilities(empty),
    }
    if profile.state_acquisition is not None:
        observed = WebServer(None, config)
        _observe_declared(observed, profile)
        golden["allObserved"] = _full_envelope(observed)
    if model in polled_squelch_models():
        golden.update(_build_polled_squelch_goldens(model))
    if model == _SLOTTED_AB_MODEL:
        golden.update(_build_slotted_ab_bands_goldens(model))
    if model == "G7250":
        golden.update(_build_connected_g7250_goldens())
    if model == "FTX-1":
        golden.update(asyncio.run(_build_mic_gain_goldens(config)))
    return golden


def _pinned_liveness() -> Any:
    """Freeze the MOR-3845 liveness frame age for one golden render.

    ``connection_liveness_payload`` measures ``lastFrameAgeMs`` at response
    time, so two envelope builds of the same radio-backed server see different
    ages: the value drifts run to run, and the delta change-detection
    spuriously carries ``connection`` when a millisecond boundary falls
    between the baseline and the delta build. Freezing the age at the source
    keeps radio-backed full envelopes byte-stable and deltas limited to the
    squelch change. Pinned after the fact (``_pin_volatile``) would be too late
    for the deltas.
    """
    original = _server_module.connection_liveness_payload

    @functools.wraps(original)
    def wrapper(radio: Any, **kwargs: Any) -> Any:
        payload = original(radio, **kwargs)
        if isinstance(payload, dict) and payload.get("lastFrameAgeMs") is not None:
            payload = dict(payload)
            payload["lastFrameAgeMs"] = _PINNED_LAST_FRAME_AGE_MS
        return payload

    return mock.patch.object(_server_module, "connection_liveness_payload", wrapper)


def _build_goldens() -> dict[str, dict[str, Any]]:
    models = sorted(discover_rigs(_REPO_ROOT / "rigs"))
    with (
        mock.patch.dict(os.environ),
        _pinned_liveness(),
        pytest.MonkeyPatch.context() as patch,
    ):
        _SERVER_CLOCK.scope_to(patch, _server_module)
        for name in _JITTER_ENV_VARS:
            os.environ.pop(name, None)
        return {model: _build_profile_goldens(model) for model in models}


def _line(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def render_goldens() -> str:
    """Canonical JSON: sorted keys, one payload per line."""
    goldens = _build_goldens()
    blocks = []
    for model in sorted(goldens):
        entry = goldens[model]
        lines = ",\n".join(
            f"  {_line(key)}: {_line(entry[key])}" for key in sorted(entry)
        )
        blocks.append(f" {_line(model)}: {{\n{lines}\n }}")
    return "{\n" + ",\n".join(blocks) + "\n}\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail on drift")
    parser.add_argument("--stdout", action="store_true", help="print golden only")
    args = parser.parse_args()

    rendered = render_goldens()
    if args.stdout:
        sys.stdout.write(rendered)
        return 0

    existing = GOLDEN_PATH.read_text(encoding="utf-8") if GOLDEN_PATH.exists() else None

    if args.check:
        if existing != rendered:
            sys.stderr.write(
                f"ERROR: {GOLDEN_PATH.relative_to(_REPO_ROOT)} is stale.\n"
                "Run `uv run python scripts/gen_state_wire_goldens.py` "
                "and commit the result.\n"
            )
            return 1
        sys.stdout.write("State wire goldens are up to date.\n")
        return 0

    GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN_PATH.write_text(rendered, encoding="utf-8")
    sys.stdout.write(f"Wrote {GOLDEN_PATH}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
