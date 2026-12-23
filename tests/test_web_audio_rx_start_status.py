from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import pytest
from test_web_audio_session_rx import _SessionLanRadio, _make_ws
from test_web_auth_compare_digest import _MemoryWriter
from test_usb_pairing_windows import _w1_session

from rigplane.audio._usb_pairing import (
    AudioCandidate,
    AudioCandidateList,
    PairOk,
    PairRefused,
    RefusalReason,
    WindowsAudioTopologyError,
)
from rigplane.audio._usb_raw_windows import RawWindows
from rigplane.audio._usb_holder import UNKNOWN_HOLDER, HolderInfo
from rigplane.audio.backend import (
    AudioBusyFacts,
    AudioDeviceBusyError,
    AudioLibraryMissingError,
    AudioOsError,
)
from rigplane.audio.usb_driver import (
    AudioCaptureOpenTimeoutError,
    AudioDeviceAmbiguousError,
    AudioDeviceSelectionError,
    AudioFormatUnsupportedError,
    AudioTopologyUnavailableError,
    AudioStartFailureDetailReason,
    UsbAudioDevice,
    UsbAudioDriver,
    audio_candidate_name_class,
    audio_start_failure_details,
    audio_start_failure_holder,
    audio_start_failure_reason,
    classify_audio_start_failure,
    _find_by_override,
    select_usb_audio_devices,
)
from rigplane.testing.timing import VirtualClock
from rigplane.web.server import WebConfig, WebServer


class RefusingRadio(_SessionLanRadio):
    def __init__(self, *, fails=True):
        super().__init__()
        self.fails = fails
        self.entered = asyncio.Event()
        self.gate = None

    async def start_rx(self, callback, *, jitter_depth=None):
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.fails:
            raise OSError("private device /private/example could not open")
        await super().start_rx(callback, jitter_depth=jitter_depth)


@pytest.fixture
async def station():
    radio = RefusingRadio()
    server = WebServer(radio, WebConfig(radio_model="IC-7610"))
    yield server, radio, server._audio_broadcaster
    await server._audio_broadcaster._stop_relay()


async def info(server):
    writer = _MemoryWriter()
    await server._handle_http(writer, "GET", "/api/v1/info", {})
    assert writer.buffer.startswith(b"HTTP/1.1 200 ")
    return json.loads(writer.buffer.split(b"\r\n\r\n", 1)[1])["audioReceive"]


# An unclassified refusal names no internal reason, and no list of devices
# was taken for it (MOR-5389).
UNCLASSIFIED = {"reason": "unclassified", "candidates": None}
FAILED = {
    "schemaVersion": 1,
    "failure": {
        "stage": "rx_start",
        "code": "core_rx_start_failed",
        "reason": "other",
        "detail": UNCLASSIFIED,
    },
}
CLEAR = {"schemaVersion": 1, "failure": None}


@pytest.mark.parametrize("with_ws", [True, False])
async def test_actual_browser_start_refusal_is_retained_after_client_close(
    station, with_ws
):
    server, radio, broadcaster = station
    assert await info(server) == CLEAR
    ws = _make_ws() if with_ws else None
    queue = await broadcaster.subscribe(ws=ws)
    assert radio.entered.is_set()
    assert radio.audio_session.rx_demand == 0
    assert await info(server) == FAILED
    if ws is not None:
        ws.send_text.assert_awaited_once()
    await broadcaster.unsubscribe(queue)
    assert await info(server) == FAILED
    radio.fails = False
    await broadcaster.ensure_relay()
    assert radio.audio_session.rx_demand == 1
    assert await info(server) == CLEAR


async def test_tap_start_refusal_is_visible_without_any_ws(station):
    server, _, broadcaster = station
    await broadcaster.ensure_relay()
    assert not broadcaster._client_ws
    assert await info(server) == FAILED


async def test_provider_retirement_clears_fact_then_new_refusal_sets_it(station):
    server, _, broadcaster = station
    await broadcaster.ensure_relay()
    assert await info(server) == FAILED
    server._on_provider_generation(9)
    assert await info(server) == CLEAR
    await broadcaster.ensure_relay()
    assert await info(server) == FAILED


async def test_source_replacement_does_not_expose_retired_failure(station):
    server, _, broadcaster = station
    await broadcaster.ensure_relay()
    assert await info(server) == FAILED
    replacement = RefusingRadio(fails=False)
    broadcaster._radio = replacement
    server._radio = replacement
    assert await info(server) == CLEAR
    await broadcaster.ensure_relay()
    assert await info(server) == CLEAR


@pytest.mark.timeout(30)
@pytest.mark.parametrize("old_fails", [True, False])
async def test_late_retired_attempt_cannot_overwrite_current_source_fact(
    station, old_fails, virtual_clock: VirtualClock
):
    server, old, broadcaster = station
    old.fails = old_fails
    old.gate = asyncio.Event()
    pending = asyncio.create_task(broadcaster.ensure_relay())
    # The attempt runs on this same loop: settle it on virtual time so it
    # reaches the test-controlled gate, instead of waiting out a wall-clock
    # bound for the loop to deliver it.
    await virtual_clock.elapse(0)
    assert old.entered.is_set()
    try:
        server._on_provider_generation(10)
        current = RefusingRadio(fails=not old_fails)
        broadcaster._radio = current
        server._radio = current
        await broadcaster._start_relay()
        expected = CLEAR if old_fails else FAILED
        assert await info(server) == expected
        current_subscription = broadcaster._subscription
    finally:
        old.gate.set()
        await pending
    assert await info(server) == expected
    assert broadcaster._subscription is current_subscription
    assert old.audio_session.rx_demand == 0


@pytest.mark.timeout(30)
@pytest.mark.parametrize("old_fails", [True, False])
async def test_provider_retirement_rejects_late_rx_result_with_same_radio(
    station, old_fails, virtual_clock: VirtualClock
):
    server, radio, broadcaster = station
    radio.fails = old_fails
    radio.gate = asyncio.Event()
    source = radio.audio_session
    pending = asyncio.create_task(broadcaster.ensure_relay())
    try:
        # Same-loop attempt: settle it on virtual time to the
        # test-controlled gate instead of a wall-clock bound.
        await virtual_clock.elapse(0)
        assert radio.entered.is_set()
        server._on_provider_generation(12)
        assert broadcaster._radio is radio
        assert radio.audio_session is source
        assert await info(server) == CLEAR
    finally:
        radio.gate.set()
        await pending
    assert await info(server) == CLEAR
    assert broadcaster._subscription is None
    assert source.rx_demand == 0
    radio.gate = None
    radio.fails = True
    await broadcaster.ensure_relay()
    assert await info(server) == FAILED


def _chained(outer, inner):
    outer.__cause__ = inner
    return outer


def _rx_start_failures():
    """One failure per publishable category: the exception, and the
    ``detail`` it must publish (MOR-5389).

    A selection refusal always carries an offer — here an empty one, a list
    that was taken and found nothing. The other classes carry none: the OS is
    not asked after ``open_timeout``, and this radio offers no listing for
    the rest, so theirs stays unknown (``None``).
    """
    private = "private device /private/example could not open"
    return {
        "usb_topology_names": (
            _chained(
                AudioDeviceSelectionError(private),
                WindowsAudioTopologyError(
                    PairRefused("endpoint_names", "usb_topology_names", (), (private,))
                ),
            ),
            {"reason": "endpoint_names", "candidates": []},
        ),
        "usb_topology_unavailable": (
            AudioTopologyUnavailableError(private),
            {"reason": "unavailable", "candidates": []},
        ),
        "usb_topology_unavailable-graph": (
            _chained(
                AudioDeviceSelectionError(private),
                WindowsAudioTopologyError(
                    PairRefused("no_codec", "usb_topology_unavailable", (), (private,))
                ),
            ),
            {"reason": "no_codec", "candidates": []},
        ),
        "usb_ambiguous": (
            AudioDeviceAmbiguousError(private),
            {"reason": "override_ambiguous", "candidates": None},
        ),
        "usb_ambiguous-graph": (
            _chained(
                AudioDeviceSelectionError(private),
                WindowsAudioTopologyError(
                    PairRefused("contested", "usb_ambiguous", (), (private,))
                ),
            ),
            {"reason": "contested", "candidates": []},
        ),
        "open_timeout": (
            AudioCaptureOpenTimeoutError(private),
            {"reason": "open_timeout", "candidates": None},
        ),
        "device_in_use": (
            AudioDeviceBusyError(private, device_index=7),
            {"reason": "device_in_use", "candidates": None},
        ),
        "device_access_denied": (
            OSError(-2147024891, "Permission denied"),
            {"reason": "device_access_denied", "candidates": None},
        ),
        "format": (
            AudioFormatUnsupportedError(private),
            {"reason": "format", "candidates": None},
        ),
        "other": (AudioDeviceSelectionError(private), UNCLASSIFIED),
        "other-os": (OSError(private), UNCLASSIFIED),
    }


@pytest.mark.parametrize(
    "case",
    [
        "usb_topology_names",
        "usb_topology_unavailable",
        "usb_topology_unavailable-graph",
        "usb_ambiguous",
        "usb_ambiguous-graph",
        "open_timeout",
        "device_in_use",
        "device_access_denied",
        "format",
        "other",
        "other-os",
    ],
)
async def test_refusal_reports_its_redacted_reason_category(station, case):
    server, radio, broadcaster = station
    error, detail = _rx_start_failures()[case]

    async def refuse(callback, *, jitter_depth=None):
        raise error

    radio.start_rx = refuse
    await broadcaster.ensure_relay()
    status = await info(server)
    assert status == {
        "schemaVersion": 1,
        "failure": {
            "stage": "rx_start",
            "code": "core_rx_start_failed",
            "reason": case.split("-")[0],
            "detail": detail,
        },
    }
    assert "private" not in json.dumps(status)


class _BusyRadio(RefusingRadio):
    def __init__(self, holder):
        super().__init__()
        self.holder = holder

    async def start_rx(self, callback, *, jitter_depth=None):
        from rigplane.audio.backend import AudioDeviceBusyError

        raise AudioDeviceBusyError(
            "private device /private/example is in use",
            device_index=19,
            holder=self.holder,
        )


async def _busy_station(holder):
    radio = _BusyRadio(holder)
    server = WebServer(radio, WebConfig(radio_model="IC-7610"))
    return server, radio, server._audio_broadcaster


@pytest.mark.parametrize(
    "holder,expected",
    [("wsjtx.exe", {"holder": "wsjtx.exe"}), (None, {})],
)
async def test_in_use_refusal_names_the_holder_in_frame_and_status(holder, expected):
    server, _radio, broadcaster = await _busy_station(holder)
    try:
        ws = _make_ws()
        await broadcaster.subscribe(ws=ws)
        frame = json.loads(ws.send_text.await_args[0][0])
        assert frame == {
            "type": "error",
            "message": "audio_start: RX audio failed to start: device_in_use",
            "reason": "device_in_use",
            **expected,
        }
        assert await info(server) == {
            "schemaVersion": 1,
            "failure": {
                "stage": "rx_start",
                "code": "core_rx_start_failed",
                "reason": "device_in_use",
                **expected,
                "detail": {"reason": "device_in_use", "candidates": None},
            },
        }
        assert "private" not in json.dumps(frame)
    finally:
        await broadcaster._stop_relay()


async def test_held_card_refusal_carries_the_detail_reason_and_no_name():
    """MOR-6256: a start refused by the held card sends the client
    ``reason: "device_in_use"`` with ``detailReason: "card_held_not_listed"``,
    no ``holder`` and no device or program name in the frame; a plain busy
    error sends a frame without ``detailReason``. Fails on main (the frame
    carried no ``detailReason``)."""

    class _HeldCardRadio(RefusingRadio):
        async def start_rx(self, callback, *, jitter_depth=None):
            raise AudioDeviceBusyError(
                "The radio's sound card is in use and was not listed.",
                detail_reason="card_held_not_listed",
                missing_direction="rx",
            )

    radio = _HeldCardRadio()
    server = WebServer(radio, WebConfig(radio_model="IC-7610"))
    broadcaster = server._audio_broadcaster
    try:
        ws = _make_ws()
        await broadcaster.subscribe(ws=ws)
        assert json.loads(ws.send_text.await_args[0][0]) == {
            "type": "error",
            "message": "audio_start: RX audio failed to start: device_in_use",
            "reason": "device_in_use",
            "detailReason": "card_held_not_listed",
        }
    finally:
        await broadcaster._stop_relay()

    server, _radio, broadcaster = await _busy_station(None)
    try:
        ws = _make_ws()
        await broadcaster.subscribe(ws=ws)
        assert json.loads(ws.send_text.await_args[0][0]) == {
            "type": "error",
            "message": "audio_start: RX audio failed to start: device_in_use",
            "reason": "device_in_use",
        }
    finally:
        await broadcaster._stop_relay()


# ---------------------------------------------------------------------------
# MOR-5389: the detail names the internal reason, and lists what the OS offers
# ---------------------------------------------------------------------------

PRIVATE = "private device /private/example could not open"
# What the radio lists, built from the producer's own record. The stable id,
# the device name and the owner's name in it must never reach the wire.
_LISTED = (
    AudioCandidate(
        r"MME|SWD\MMDEVAPI\{0.0.1.00000000}.{2036B7C1-9B2A-4C58-8D51-1A2B3C4D5E6F}",
        "Microphone (Alex's USB Audio CODEC )",
        "capture",
        "MME",
        1,
        True,
    ),
    AudioCandidate(
        "Core Audio|name:Alex's MacBook Pro Speakers",
        "Alex's MacBook Pro Speakers",
        "render",
        "Core Audio",
        2,
        False,
    ),
)
_SUMMARIES = [
    {
        "direction": "capture",
        "hostApi": "MME",
        "nearRadio": True,
        "nameClass": "usb_audio_codec",
    },
    {
        "direction": "render",
        "hostApi": "Core Audio",
        "nearRadio": False,
        "nameClass": "other",
    },
]
_NOT_ON_THE_WIRE = ("private", "MMDEVAPI", "2036B7C1", "Alex", "MacBook")


class _ListingRadio(RefusingRadio):
    """Refuses RX with ``failure``; ``audio_candidates`` answers ``listed``.

    An ``asyncio.Event`` gates the answer, an exception is raised by it.
    """

    def __init__(self, failure: BaseException, listed: object) -> None:
        super().__init__()
        self.failure = failure
        self.listed = listed
        self.listings = 0

    async def start_rx(self, callback, *, jitter_depth=None):
        raise self.failure

    def audio_candidates(self):
        self.listings += 1
        return self._listed()

    async def _listed(self):
        if isinstance(self.listed, asyncio.Event):
            await self.listed.wait()
            return AudioCandidateList("usb_topology", ())
        if isinstance(self.listed, BaseException):
            raise self.listed
        return self.listed


async def _listing_station(radio):
    server = WebServer(radio, WebConfig(radio_model="IC-7610"))
    return server, server._audio_broadcaster


@pytest.mark.timeout(30)
async def test_open_failure_lists_what_the_os_offers_without_naming_devices():
    """``device_in_use`` carried no offer, so telemetry read ``0 candidates``.

    Fails on the old code: ``detail`` did not exist. The offer field stays
    what it was for a failure that offered nothing: absent.
    """
    radio = _ListingRadio(
        AudioDeviceBusyError(PRIVATE, device_index=7, holder="wsjtx.exe"),
        AudioCandidateList("usb_topology", _LISTED),
    )
    server, broadcaster = await _listing_station(radio)
    try:
        ws = _make_ws()
        await broadcaster.subscribe(ws=ws)
        status = await info(server)
        assert status == {
            "schemaVersion": 1,
            "failure": {
                "stage": "rx_start",
                "code": "core_rx_start_failed",
                "reason": "device_in_use",
                "holder": "wsjtx.exe",
                "detail": {"reason": "device_in_use", "candidates": _SUMMARIES},
            },
        }
        assert radio.listings == 1
        published = json.dumps(status)
        for identifying in _NOT_ON_THE_WIRE:
            assert identifying not in published
        # The client frame is unchanged: the category and the holder only.
        assert json.loads(ws.send_text.await_args[0][0]) == {
            "type": "error",
            "message": "audio_start: RX audio failed to start: device_in_use",
            "reason": "device_in_use",
            "holder": "wsjtx.exe",
        }
        # The wire record conforms to the public state schema.
        from rigplane.web.state_schema import AudioReceivePublic

        parsed = AudioReceivePublic.model_validate(status).failure
        assert parsed is not None and parsed.detail is not None
        assert parsed.detail.candidates is not None
        assert [
            summary.model_dump() for summary in parsed.detail.candidates
        ] == _SUMMARIES
    finally:
        await broadcaster._stop_relay()


@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    "failure,reason",
    [
        (AudioLibraryMissingError(), "audio_library_missing"),
        (AudioCaptureOpenTimeoutError(PRIVATE), "open_timeout"),
    ],
    ids=["no-audio-library", "open-ran-out-of-time"],
)
async def test_the_os_is_not_listed_after_a_failure_that_cannot_list(failure, reason):
    """No list is taken, so ``candidates`` stays ``null``: unknown, not empty."""
    radio = _ListingRadio(failure, AssertionError("the OS must not be listed"))
    server, broadcaster = await _listing_station(radio)
    try:
        await broadcaster.ensure_relay()
        detail = (await info(server))["failure"]["detail"]
        assert detail == {"reason": reason, "candidates": None}
        assert radio.listings == 0
    finally:
        await broadcaster._stop_relay()


@pytest.mark.timeout(30)
async def test_failed_listing_leaves_the_candidates_unknown_and_the_failure_reported():
    radio = _ListingRadio(AudioFormatUnsupportedError(PRIVATE), RuntimeError(PRIVATE))
    server, broadcaster = await _listing_station(radio)
    ws = _make_ws()
    try:
        await broadcaster.subscribe(ws=ws)
        status = await info(server)
        assert status["failure"]["detail"] == {"reason": "format", "candidates": None}
        assert status["failure"]["reason"] == "format"
        assert "private" not in json.dumps(status)
        assert json.loads(ws.send_text.await_args[0][0]) == {
            "type": "error",
            "message": "audio_start: RX audio failed to start: format",
            "reason": "format",
        }
    finally:
        await broadcaster._stop_relay()


@pytest.mark.timeout(30)
async def test_an_empty_listing_is_published_as_no_candidate():
    """``[]`` is a list that was taken and is empty — not ``null``."""
    radio = _ListingRadio(OSError(PRIVATE), AudioCandidateList("name_heuristic", ()))
    server, broadcaster = await _listing_station(radio)
    try:
        await broadcaster.ensure_relay()
        failure = (await info(server))["failure"]
        assert failure == {
            "stage": "rx_start",
            "code": "core_rx_start_failed",
            "reason": "other",
            "detail": UNCLASSIFIED | {"candidates": []},
        }
    finally:
        await broadcaster._stop_relay()


@pytest.mark.timeout(30)
async def test_retired_attempt_records_nothing_after_its_listing(
    virtual_clock: VirtualClock,
):
    """The radio may be retired while the OS is asked to list its devices."""
    gate = asyncio.Event()
    radio = _ListingRadio(OSError(PRIVATE), gate)
    server = WebServer(radio, WebConfig(radio_model="IC-7610"))
    broadcaster = server._audio_broadcaster
    pending = asyncio.create_task(broadcaster.ensure_relay())
    try:
        await virtual_clock.elapse(0)
        assert radio.listings == 1
        server._on_provider_generation(9)
    finally:
        gate.set()
        await pending
    try:
        assert await info(server) == CLEAR
    finally:
        await broadcaster._stop_relay()


# How ``pair()`` groups its refusals into categories (pinned per rule by the
# pairing tests); the detail passes the rule's own reason through.
_CATEGORY_OF = {
    "serial_ambiguous": "usb_ambiguous",
    "codec_ambiguous": "usb_ambiguous",
    "contested": "usb_ambiguous",
    "endpoint_names": "usb_topology_names",
}


@pytest.mark.timeout(30)
@pytest.mark.parametrize("refusal", get_args(RefusalReason))
async def test_pairing_refusal_names_its_rule_in_the_detail(station, refusal):
    """Every reason the shared pairing rule can give is a published reason."""
    server, radio, broadcaster = station
    assert refusal in get_args(AudioStartFailureDetailReason)
    category = _CATEGORY_OF.get(refusal, "usb_topology_unavailable")
    offered = (
        AudioCandidate(
            "MME|name:USB Audio CODEC", "USB Audio CODEC", "capture", "MME", 1, True
        ),
    )
    error = _chained(
        AudioDeviceSelectionError(PRIVATE),
        WindowsAudioTopologyError(
            PairRefused(refusal, category, offered, ("serial:USB\\VID_10C4\\PRIVATE",))
        ),
    )

    async def refuse(callback, *, jitter_depth=None):
        raise error

    radio.start_rx = refuse
    await broadcaster.ensure_relay()
    failure = (await info(server))["failure"]
    assert failure == {
        "stage": "rx_start",
        "code": "core_rx_start_failed",
        "reason": category,
        # The offer is what it was (MOR-4119): the full picker records.
        "candidates": [
            {
                "stableId": "MME|name:USB Audio CODEC",
                "displayName": "USB Audio CODEC",
                "direction": "capture",
                "hostApi": "MME",
                "portAudioIndex": 1,
                "nearRadio": True,
            }
        ],
        "detail": {"reason": refusal, "candidates": [_SUMMARIES[0]]},
    }
    assert "private" not in json.dumps(failure).lower()


def test_published_detail_reasons_are_the_pairing_rule_reasons_plus_the_rest():
    """The rule's refusal set is defined once, in ``RefusalReason``.

    ``typing.get_args`` of the detail type holds every ``typing.get_args`` of
    the rule's own, so a refusal added to the rule is published without a
    second edit. Fails on the old code, which wrote the rule's ten reasons
    out again in the detail type: a refusal added to the rule alone never
    reached the published set.
    """
    published = get_args(AudioStartFailureDetailReason)
    assert set(get_args(RefusalReason)) <= set(published)
    assert len(published) == len(set(published))
    # Because the detail is built from the rule's type, not copied from it:
    # its definition names ``RefusalReason`` and writes out none of its
    # values. A composed ``Literal`` equals the flat one at run time, so
    # only the source shows which one this is.
    source = Path(__file__).parents[1] / "src" / "rigplane" / "audio" / "usb_driver.py"
    (definition,) = [
        node
        for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.Assign)
        and [getattr(target, "id", None) for target in node.targets]
        == ["AudioStartFailureDetailReason"]
    ]
    members = definition.value.slice.elts
    assert "RefusalReason" in {
        member.id for member in members if isinstance(member, ast.Name)
    }
    written_out = {
        member.value for member in members if isinstance(member, ast.Constant)
    }
    assert not written_out & set(get_args(RefusalReason))


def _device(index=1, *, outputs=1) -> UsbAudioDevice:
    return UsbAudioDevice(
        index=index,
        name="USB Audio CODEC",
        input_channels=1,
        output_channels=outputs,
    )


@pytest.mark.parametrize(
    "refuse,category,detail_reason",
    [
        (
            lambda: select_usb_audio_devices([], rx_device=None, tx_device=None),
            "other",
            "no_rx_device",
        ),
        (
            lambda: select_usb_audio_devices([_device(outputs=0)]),
            "other",
            "no_tx_device",
        ),
        (
            lambda: _find_by_override([_device()], override="absent", direction="rx"),
            "other",
            "override_not_found",
        ),
        (
            lambda: _find_by_override([_device()], override="  ", direction="rx"),
            "other",
            "override_not_found",
        ),
        (
            lambda: _find_by_override(
                [_device(), _device(2)], override="USB", direction="rx"
            ),
            "usb_ambiguous",
            "override_ambiguous",
        ),
    ],
    ids=["no-rx", "no-tx", "override-unknown", "override-empty", "override-ambiguous"],
)
def test_selection_refusal_outside_the_pairing_rule_names_why(
    refuse, category, detail_reason
):
    """``other`` hid these; each raise site now names its reason.

    Fails on the old code: the detail did not exist and each of these was a
    bare ``other``.
    """
    with pytest.raises(AudioDeviceSelectionError) as raised:
        refuse()
    detail = classify_audio_start_failure(raised.value)
    assert (detail.reason, detail.detail_reason) == (category, detail_reason)
    assert detail.offered is None and detail.listed is None and detail.holder is None


def test_topology_that_does_not_match_the_enumeration_names_it(monkeypatch):
    """The one refusal raised after the pairing rule said yes."""
    from rigplane.audio import _usb_pairing

    driver = SimpleNamespace(
        _backend=None,
        _config=SimpleNamespace(rx_device=None, tx_device=None, capture_mode="shared"),
        _usb_identity=None,
    )
    monkeypatch.setattr(
        _usb_pairing,
        "pair",
        lambda *args, **kwargs: PairOk(41, 42, "rx", "tx", "codec", "MME", ()),
    )
    records = RawWindows.from_json_dict(_w1_session()["raw"]["windows"])
    selection = UsbAudioDriver._select_topology_devices(driver, [], records, "COM3")
    # MOR-6241: each direction carries the refusal; receive raises its own.
    with pytest.raises(AudioDeviceSelectionError) as raised:
        selection.device("rx")
    detail = classify_audio_start_failure(raised.value)
    assert (detail.reason, detail.detail_reason) == ("other", "topology_mismatch")
    assert detail.missing_direction == "rx"


def test_untyped_selection_error_stays_unclassified_and_a_typed_one_wins():
    detail = classify_audio_start_failure(AudioDeviceSelectionError(PRIVATE))
    assert (detail.reason, detail.detail_reason) == ("other", "unclassified")
    # A typed refusal deeper in the chain keeps its own category.
    detail = classify_audio_start_failure(
        _chained(
            AudioDeviceSelectionError(PRIVATE), AudioFormatUnsupportedError(PRIVATE)
        )
    )
    assert (detail.reason, detail.detail_reason) == ("format", "format")


@pytest.mark.parametrize(
    "exc,category,holder",
    [
        (
            AudioDeviceBusyError(PRIVATE, device_index=3, holder="wsjtx.exe"),
            "device_in_use",
            "wsjtx.exe",
        ),
        (AudioDeviceBusyError(PRIVATE, device_index=3), "device_in_use", None),
        (AudioTopologyUnavailableError(PRIVATE), "usb_topology_unavailable", None),
    ],
)
def test_the_older_readers_still_answer_the_same(exc, category, holder):
    """The category, offer and holder readers are unchanged (MOR-4030, MOR-4119)."""
    assert audio_start_failure_reason(exc) == category
    assert audio_start_failure_details(exc) == (category, ())
    assert audio_start_failure_holder(exc) == holder


@pytest.mark.parametrize(
    "name,name_class",
    [
        ("USB Audio CODEC", "usb_audio_codec"),
        ("Microphone (USB Audio CODEC )", "usb_audio_codec"),
        ("2- USB Audio CODEC", "usb_audio_codec"),
        ("USB Audio Device", "usb_audio"),
        ("Yaesu Virtual Audio", "yaesu"),
        ("IC-7300", "other"),
        ("Alex's MacBook Pro Speakers", "other"),
        ("", "other"),
    ],
)
def test_candidate_name_class_is_a_closed_vocabulary(name, name_class):
    assert audio_candidate_name_class(name) == name_class


def test_detail_records_match_the_wire_schema():
    """The pydantic-free SDK records stay equal to the wire schema, the new
    nested records included (the MOR-4279 drift rule)."""
    import typing

    from rigplane.web import api_contract, state_schema

    pairs = (
        (
            api_contract.AudioReceiveFailureRecord,
            state_schema.AudioReceiveFailurePublic,
        ),
        (
            api_contract.AudioStartFailureDetailRecord,
            state_schema.AudioStartFailureDetailPublic,
        ),
        (
            api_contract.AudioCandidateSummaryRecord,
            state_schema.AudioCandidateSummaryPublic,
        ),
        # MOR-5628: the in-use facts' nested records.
        (
            api_contract.AudioBusyEndpointRecord,
            state_schema.AudioBusyEndpointPublic,
        ),
        (
            api_contract.AudioBusyModeRecord,
            state_schema.AudioBusyModePublic,
        ),
        (
            api_contract.AudioBusyOsErrorRecord,
            state_schema.AudioBusyOsErrorPublic,
        ),
        (
            api_contract.AudioBusyHolderRecord,
            state_schema.AudioBusyHolderPublic,
        ),
    )
    for record, model in pairs:
        assert set(typing.get_type_hints(record)) == set(model.model_fields), (
            record.__name__,
            model.__name__,
        )


def test_detail_is_optional_and_never_null_on_both_sides():
    """``detail`` is optional, not nullable, in the producer contract and in
    the wire schema: a failure without one omits the key, and the producer
    never sends ``null`` (MOR-5389).

    Fails on the old code, where the contract refused ``null`` but the schema
    (and the generated TypeScript with it) accepted ``"detail": null``.
    """
    import typing

    from pydantic import ValidationError

    from rigplane.web import api_contract, state_schema

    # The contract. ``__optional_keys__` is empty under ``from __future__
    # import annotations``, so the marker is read from the evaluated hints.
    record = api_contract.AudioReceiveFailureRecord
    marked = typing.get_type_hints(record, include_extras=True)
    assert typing.get_origin(marked["detail"]) is typing.NotRequired
    assert typing.get_type_hints(record)["detail"] is (
        api_contract.AudioStartFailureDetailRecord
    )

    # The wire schema: an RX-restoration failure has no detail, and the key
    # being absent is a valid record. ``null`` is not one.
    restore = {
        "stage": "rx_recovery",
        "code": "core_rx_restore_failed",
        "reason": "retries_exhausted",
    }
    parsed = state_schema.AudioReceiveFailurePublic.model_validate(restore)
    assert "detail" not in parsed.model_fields_set
    with pytest.raises(ValidationError):
        state_schema.AudioReceiveFailurePublic.model_validate(
            {**restore, "detail": None}
        )


def test_generated_typescript_carries_the_detail_record():
    generated = (
        Path(__file__).parents[1] / "frontend" / "src" / "lib" / "types" / "state.ts"
    ).read_text()
    assert "detail?: AudioStartFailureDetailPublic;" in generated
    assert "candidates: AudioCandidateSummaryPublic[] | null;" in generated
    assert "nameClass: string;" in generated


def test_generated_typescript_carries_the_in_use_facts_records():
    """MOR-5628: the generated contract knows the four optional keys and
    their records. Fails on the old code: none of them existed."""
    generated = (
        Path(__file__).parents[1] / "frontend" / "src" / "lib" / "types" / "state.ts"
    ).read_text()
    for line in (
        "endpoint?: AudioBusyEndpointPublic;",
        "mode?: AudioBusyModePublic;",
        "osError?: AudioBusyOsErrorPublic;",
        "holderInfo?: AudioBusyHolderPublic;",
        "export interface AudioBusyHolderPublic {",
        # The class is always there and kept as sent; the rest is optional
        # without ``null``, as the producer contract has it.
        "holderClass: string;",
        "exe?: string;",
        "pid?: number;",
        "code: number;",
        "text?: string;",
    ):
        assert line in generated, line


@pytest.mark.parametrize(
    ("nested", "record", "key"),
    [
        ("osError", {"code": -9996, "text": None}, "text"),
        ("holderInfo", {"holderClass": "other", "exe": None}, "exe"),
        ("holderInfo", {"holderClass": "other", "pid": None}, "pid"),
    ],
)
def test_a_nested_busy_key_is_optional_and_never_null(nested, record, key):
    """The nested in-use records follow the detail's rule: a key is absent
    or carries its value. Fails on the old code, where ``text``, ``exe`` and
    ``pid`` accepted an explicit ``null`` that the producer never sends."""
    from pydantic import ValidationError

    from rigplane.web.state_schema import AudioStartFailureDetailPublic

    base = {"reason": "device_in_use", "candidates": None}
    # Omitted: the record parses and the key is simply not set.
    omitted = {name: value for name, value in record.items() if name != key}
    parsed = AudioStartFailureDetailPublic.model_validate({**base, nested: omitted})
    inner = getattr(parsed, nested)
    assert getattr(inner, key) is None
    assert key not in inner.model_fields_set
    # Present as ``null``: refused.
    with pytest.raises(ValidationError):
        AudioStartFailureDetailPublic.model_validate({**base, nested: record})


async def test_a_holder_name_never_rides_a_refusal_of_another_category(station):
    server, radio, broadcaster = station
    ws = _make_ws()
    await broadcaster.subscribe(ws=ws)
    frame = json.loads(ws.send_text.await_args[0][0])
    assert "holder" not in frame
    assert "holder" not in (await info(server))["failure"]


# ---------------------------------------------------------------------------
# MOR-5628: an in-use failure says what was opened, how, why it failed and who
# holds the endpoint. The facts ride in ``detail`` only; ``holder`` and the
# client frame are unchanged for old receivers.
# ---------------------------------------------------------------------------

REAL_INVALID_DEVICE = "Error opening InputStream: Invalid device [PaErrorCode -9996]"

_IN_USE_FACTS = AudioBusyFacts(
    endpoint_name="Microphone (USB Audio CODEC)",
    endpoint_index=19,
    requested_mode="exclusive-preferred",
    failed_mode="shared",
    os_error=AudioOsError(-9996, REAL_INVALID_DEVICE),
    holder=HolderInfo(exe="rigplane-pro.exe", pid=3100, holder_class="rigplane"),
)

_IN_USE_DETAIL = {
    "reason": "device_in_use",
    "candidates": None,
    "endpoint": {"name": "Microphone (USB Audio CODEC)", "portAudioIndex": 19},
    "mode": {"requested": "exclusive-preferred", "failed": "shared"},
    "osError": {"code": -9996, "text": REAL_INVALID_DEVICE},
    "holderInfo": {"holderClass": "rigplane", "exe": "rigplane-pro.exe", "pid": 3100},
}


class _FactsBusyRadio(RefusingRadio):
    """A radio whose RX start refuses with the in-use error and its facts."""

    def __init__(self, facts: AudioBusyFacts):
        super().__init__()
        self.facts = facts

    async def start_rx(self, callback, *, jitter_depth=None):
        raise AudioDeviceBusyError(
            "private device /private/example is in use",
            device_index=self.facts.endpoint_index,
            holder=self.facts.holder.exe,
            facts=self.facts,
        )


async def _facts_station(model, facts):
    """The station is built for several radios: the wire does not depend on
    the profile, as the open path does not."""
    server = WebServer(_FactsBusyRadio(facts), WebConfig(radio_model=model))
    return server, server._audio_broadcaster


_IN_USE_MODELS = ["IC-7300", "IC-7610", "FTX-1"]


@pytest.mark.parametrize("model", _IN_USE_MODELS)
async def test_in_use_detail_says_what_was_opened_how_why_and_by_whom(model):
    """Fails on the old code: ``detail`` had no endpoint, mode, osError or
    holderInfo."""
    server, broadcaster = await _facts_station(model, _IN_USE_FACTS)
    try:
        ws = _make_ws()
        await broadcaster.subscribe(ws=ws)
        status = await info(server)
        assert status == {
            "schemaVersion": 1,
            "failure": {
                "stage": "rx_start",
                "code": "core_rx_start_failed",
                "reason": "device_in_use",
                # The old key: still the bare executable file name.
                "holder": "rigplane-pro.exe",
                "detail": _IN_USE_DETAIL,
            },
        }
        # The client frame is unchanged: the category and the holder only.
        assert json.loads(ws.send_text.await_args[0][0]) == {
            "type": "error",
            "message": "audio_start: RX audio failed to start: device_in_use",
            "reason": "device_in_use",
            "holder": "rigplane-pro.exe",
        }
        # The wire record conforms to the public state schema, facts included.
        from rigplane.web.state_schema import AudioReceivePublic

        parsed = AudioReceivePublic.model_validate(status).failure
        assert parsed is not None and parsed.detail is not None
        detail = parsed.detail
        assert detail.endpoint is not None
        assert (detail.endpoint.name, detail.endpoint.portAudioIndex) == (
            "Microphone (USB Audio CODEC)",
            19,
        )
        assert detail.mode is not None
        assert (detail.mode.requested, detail.mode.failed) == (
            "exclusive-preferred",
            "shared",
        )
        assert detail.osError is not None
        assert (detail.osError.code, detail.osError.text) == (
            -9996,
            REAL_INVALID_DEVICE,
        )
        assert detail.holderInfo is not None
        assert (
            detail.holderInfo.holderClass,
            detail.holderInfo.exe,
            detail.holderInfo.pid,
        ) == ("rigplane", "rigplane-pro.exe", 3100)
    finally:
        await broadcaster._stop_relay()


async def test_in_use_detail_without_a_code_or_a_holder_says_unknown_and_nothing_else():
    """Nothing guessed: no ``osError`` key when the refusal carried no code,
    ``holderClass: unknown`` with no name and no pid, and no old ``holder``
    key either."""
    facts = AudioBusyFacts(
        endpoint_name="Microphone (2- USB Audio CODEC)",
        endpoint_index=17,
        requested_mode="shared",
        failed_mode="shared",
        os_error=None,
        holder=UNKNOWN_HOLDER,
    )
    server, broadcaster = await _facts_station("IC-7300", facts)
    try:
        # The relay's start is what refuses and retains the failure.
        ws = _make_ws()
        await broadcaster.subscribe(ws=ws)
        # Nothing known about the holder: the client frame names no program.
        frame = json.loads(ws.send_text.await_args[0][0])
        assert frame["reason"] == "device_in_use"
        assert "holder" not in frame
        failure = (await info(server))["failure"]
        assert failure == {
            "stage": "rx_start",
            "code": "core_rx_start_failed",
            "reason": "device_in_use",
            "detail": {
                "reason": "device_in_use",
                "candidates": None,
                "endpoint": {
                    "name": "Microphone (2- USB Audio CODEC)",
                    "portAudioIndex": 17,
                },
                "mode": {"requested": "shared", "failed": "shared"},
                "holderInfo": {"holderClass": "unknown"},
            },
        }
        assert "holder" not in failure
    finally:
        await broadcaster._stop_relay()


def test_the_wire_model_keeps_a_holder_class_it_does_not_know():
    """Receivers tolerate the unknown: a class Core does not send today is
    kept, not refused. Fails on the old code: ``holderInfo`` was unknown to
    the strict model."""
    from rigplane.web.state_schema import AudioStartFailureDetailPublic

    parsed = AudioStartFailureDetailPublic.model_validate(
        {
            "reason": "device_in_use",
            "candidates": None,
            "holderInfo": {"holderClass": "martian"},
            "mode": {"requested": "martian", "failed": "martian"},
        }
    )
    assert parsed.holderInfo is not None
    assert parsed.holderInfo.holderClass == "martian"
    assert parsed.holderInfo.exe is None and parsed.holderInfo.pid is None
    assert parsed.mode is not None
    assert (parsed.mode.requested, parsed.mode.failed) == ("martian", "martian")


def test_the_wire_model_refuses_a_null_fact_and_an_unknown_key():
    """Optional, never null: the key is absent or carries its record."""
    from pydantic import ValidationError

    from rigplane.web.state_schema import AudioStartFailureDetailPublic

    base = {"reason": "device_in_use", "candidates": None}
    for bad in (
        {"holderInfo": None},
        {"osError": None},
        {"endpoint": None},
        {"mode": None},
        {"holderInfo": {"holderClass": "other", "path": "C:\\Users\\someone"}},
        {"osError": {"text": "no code"}},
    ):
        with pytest.raises(ValidationError):
            AudioStartFailureDetailPublic.model_validate({**base, **bad})
    plain = AudioStartFailureDetailPublic.model_validate(base)
    assert plain.holderInfo is None and plain.osError is None
    assert "holderInfo" not in plain.model_fields_set


def test_the_busy_facts_are_in_the_detail_only_for_device_in_use():
    """The classification publishes them with their category and nowhere
    else."""
    busy = AudioDeviceBusyError(
        "private", device_index=19, holder="rigplane-pro.exe", facts=_IN_USE_FACTS
    )
    detail = classify_audio_start_failure(busy)
    assert detail.reason == "device_in_use"
    assert detail.busy is _IN_USE_FACTS
    raised = None
    try:
        raise AudioLibraryMissingError() from busy
    except AudioLibraryMissingError as exc:
        raised = exc
    other = classify_audio_start_failure(raised)
    assert other.reason == "audio_library_missing" and other.busy is None
    # A refusal raised without facts (an older caller) keeps the bare shape.
    bare = classify_audio_start_failure(AudioDeviceBusyError("busy", device_index=1))
    assert bare.reason == "device_in_use" and bare.busy is None and bare.holder is None
