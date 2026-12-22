"""Browser audio start; Linux uses synthetic sysfs, not hardware-verified."""

import asyncio
import json
import sys
import threading
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_audio_device_in_use_mor4030 import no_windows_com as no_windows_com
from test_icom7610_serial_radio import (
    _FakeSerialCivLink,
    _connect_driven,
    _disconnect_driven,
)
from test_serial_link_health import _Cable, _patch_serial_monotonic
from test_usb_pairing_windows import (
    W3_ENDPOINT_RENAMES,
    _inject_windows,
    _w1_session,
    _w3_session,
    rename_w3_endpoints,
)
from test_usb_pairing_macos import (
    FTX_PORT,
    MAC_PORT,
    MAC_RX_ID,
    MAC_TX_ID,
    _inject_macos,
    _macos_session,
    _second_same_named_burr_brown,
    _second_same_named_c_media,
    _synthetic_macos,
)
from test_usb_pairing_linux import LINUX_ID, LINUX_NAME, LINUX_PORT, _inject_linux
from test_web_auth_compare_digest import _MemoryWriter
from test_web_server import (
    _close_ws,
    _http_get,
    _ws_connect,
    _ws_recv_frame,
    _ws_send_text,
)
from test_yaesu_cat_identity_gate import FakeCatTransport

from rigplane.audio import usb_driver
from rigplane.audio._usb_holder import UNKNOWN_HOLDER, HolderInfo
from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.ic705 import Ic705SerialRadio
from rigplane.backends.icom7610 import Icom7610SerialRadio
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.backends.yaesu_cat import transport as cat_transport
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.radio_protocol import UsbAudioTreeWarmupCapable, radio_audio_ready
from rigplane.core.types import AudioCodec
from rigplane.core.usb_identity import UsbAudioIdentity, UsbFunctionId
from rigplane.profiles import get_radio_profile
from rigplane.runtime.radio import IcomRadio
from rigplane.testing.timing import (
    await_until,
    virtual_clock,
    wait_until,
)
from rigplane.web.protocol import (
    AUDIO_CODEC_PCM16,
    AUDIO_HEADER_SIZE,
    MSG_TYPE_AUDIO_RX,
)
from rigplane.web.server import WebConfig, WebServer
from rigplane.ws import WS_OP_BINARY, WS_OP_TEXT


W1_RX_ID = r"MME|SWD\MMDEVAPI\{0.0.1.00000000}.{963D478C-4D8C-412E-A32C-387169AFB3A0}"
W1_TX_ID = r"MME|SWD\MMDEVAPI\{0.0.0.00000000}.{9082644E-6A88-4638-B416-E1788AAC0FDF}"

# MOR-5389: ``detail.candidates`` describes each listed device with one of
# these name classes and nothing else — no stable id, no device name, no path.
_NAME_CLASSES = frozenset(
    {
        "usb_audio_codec",
        "usb_audio",
        "icom",
        "yaesu",
        "kenwood",
        "c_media",
        "cmedia",
        "ftdi",
        "other",
    }
)

# What the driver lists for the W1 radio while the exclusive-preferred mode
# prefers WASAPI: the radio's codec first, then the virtual cables.
_W1_WASAPI_LISTED = [
    {
        "direction": "render",
        "hostApi": "Windows WASAPI",
        "nearRadio": True,
        "nameClass": "usb_audio_codec",
    },
    {
        "direction": "capture",
        "hostApi": "Windows WASAPI",
        "nearRadio": True,
        "nameClass": "usb_audio_codec",
    },
    {
        "direction": "render",
        "hostApi": "Windows WASAPI",
        "nearRadio": False,
        "nameClass": "other",
    },
    {
        "direction": "render",
        "hostApi": "Windows WASAPI",
        "nearRadio": False,
        "nameClass": "other",
    },
    {
        "direction": "capture",
        "hostApi": "Windows WASAPI",
        "nearRadio": False,
        "nameClass": "other",
    },
    {
        "direction": "capture",
        "hostApi": "Windows WASAPI",
        "nearRadio": False,
        "nameClass": "other",
    },
]


def _summaries_align(failure):
    """``detail.candidates`` is the offer reduced to direction, host API,
    nearness and a name class: the offer's order, and nothing else in it."""
    offered = failure["candidates"]
    summaries = failure["detail"]["candidates"]
    assert [
        (summary["direction"], summary["hostApi"], summary["nearRadio"])
        for summary in summaries
    ] == [
        (candidate["direction"], candidate["hostApi"], candidate["nearRadio"])
        for candidate in offered
    ], summaries
    assert all(
        set(summary) == {"direction", "hostApi", "nearRadio", "nameClass"}
        for summary in summaries
    ), summaries
    assert {summary["nameClass"] for summary in summaries} <= _NAME_CLASSES
    published = json.dumps(failure["detail"])
    for summary, candidate in zip(summaries, offered, strict=True):
        if "usb audio codec" in candidate["displayName"].lower():
            assert summary["nameClass"] == "usb_audio_codec", summary
        assert candidate["stableId"] not in published
        assert candidate["displayName"] not in published
    return True


@pytest.mark.parametrize("refusal", ["timeout", "unmatched-names"])
async def test_generated_picker_candidates_reach_audio_start_api(monkeypatch, refusal):
    session = _w3_padded_session()
    if refusal == "unmatched-names":
        for row in session["raw"]["windows"]["devnodes"]:
            if row["class_name"] == "AudioEndpoint":
                row["friendly_name"] = "Unmatched " + row["friendly_name"]
    backend, _ = _inject_windows(monkeypatch, session)
    monkeypatch.setattr(usb_driver, "PortAudioBackend", lambda: backend)
    if refusal == "timeout":
        import subprocess

        def timed_out(timeout_s):
            raise subprocess.TimeoutExpired("topology", timeout_s)

        monkeypatch.setattr(
            "rigplane.audio._usb_raw_windows.read_raw_windows", timed_out
        )
    radio = Ic7300SerialRadio(
        device="COM3",
        profile=get_radio_profile("IC-7300"),
        audio_codec=AudioCodec.PCM_1CH_16BIT,
        civ_link=_FakeSerialCivLink(model_id=0x94),
        _enumerate_serial_ports_fn=lambda: [],
    )
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = None
    try:
        await radio.connect()
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer, _ = await _ws_connect("127.0.0.1", server.port, "/api/v1/audio")
        await _ws_send_text(
            writer,
            json.dumps(
                {
                    "type": "audio_start",
                    "direction": "rx",
                    "preferred_rx_codec": "pcm16",
                }
            ),
        )
        messages = []
        async with asyncio.timeout(5):
            while True:
                opcode, payload = await _ws_recv_frame(reader)
                assert opcode == WS_OP_TEXT
                messages.append(json.loads(payload))
                if messages[-1]["type"] == "audio_format":
                    break
        assert any(message["type"] == "error" for message in messages)
        status, _, body = await _http_get("127.0.0.1", server.port, "/api/v1/info")
        assert status == 200
        failure = json.loads(body)["audioReceive"]["failure"]
        assert failure["reason"] == (
            "usb_topology_unavailable" if refusal == "timeout" else "usb_topology_names"
        )
        assert failure["detail"]["pairingCheck"] == (
            "device_tree_read_budget_exceeded"
            if refusal == "timeout"
            else "no_unique_same_host_api_pair"
        )
        if refusal == "timeout":
            assert failure["detail"]["treeReadCause"] == "native_pending"
            assert failure["detail"]["treeReadDurationMs"] >= 0
        candidates = failure["candidates"]
        expected = {(1, "capture"), (2, "capture"), (5, "render"), (6, "render")}
        assert {(c["portAudioIndex"], c["direction"]) for c in candidates} == expected
        devices = {d["index"]: d for d in session["raw"]["portaudio"]["devices"]}
        for candidate in candidates:
            assert (
                candidate["displayName"] == devices[candidate["portAudioIndex"]]["name"]
            )
            assert candidate["stableId"] == "MME|name:" + candidate["displayName"]
            assert candidate["hostApi"] == "MME"
            assert candidate["nearRadio"] is False
        assert radio.audio_session.rx_demand == 0
        assert not (backend.rx_streams or backend.tx_streams or backend.duplex_streams)
    finally:
        try:
            if writer is not None:
                await _close_ws(writer)
        finally:
            try:
                await server.stop()
            finally:
                await radio.disconnect()


@pytest.mark.parametrize(
    "os_name", ["windows", "macos", "macos-frozen", "linux", "linux-frozen"]
)
@pytest.mark.parametrize(
    "codec_matches,explicit_choice",
    [
        (True, False),
        (False, False),
        (False, True),
    ],
    ids=["w1-mme", "wrong-codec", "stable-choice-overrides-wrong-codec"],
)
async def test_w1_owner_browser_audio_start_replays_windows_usb_pairing(
    tmp_path, monkeypatch, codec_matches, explicit_choice, os_name
):
    """Real web/driver seam; Linux fixtures are not hardware-verified."""
    from rigplane.audio import _usb_pairing

    if os_name.startswith("linux"):
        if os_name == "linux-frozen":
            monkeypatch.setattr(sys, "frozen", True, raising=False)
            monkeypatch.setattr(sys, "executable", "frozen-sidecar-must-not-relaunch")
            monkeypatch.setattr(
                "subprocess.Popen",
                Mock(side_effect=AssertionError("Linux pairing must stay in process")),
            )
        backend, _, _, _ = _inject_linux(tmp_path, monkeypatch)
        rx_id = tx_id = LINUX_ID
        indices = (0, 0)
        radio_class, port, model, address = Ic705SerialRadio, LINUX_PORT, "IC-705", 0xA4
        expected_candidates = (
            (rx_id, 0, LINUX_NAME, "capture"),
            (tx_id, 0, LINUX_NAME, "render"),
        )
    elif os_name.startswith("macos"):
        frozen = os_name == "macos-frozen"
        if frozen:
            monkeypatch.setattr(sys, "frozen", True, raising=False)
            monkeypatch.setattr(sys, "executable", "frozen-sidecar-must-not-relaunch")
        backend, _ = _inject_macos(monkeypatch, _macos_session(), real_reader=frozen)
        rx_id, tx_id, indices = MAC_RX_ID, MAC_TX_ID, (2, 1)
        radio_class, port, model, address = Ic705SerialRadio, MAC_PORT, "IC-705", 0xA4
        expected_candidates = (
            (rx_id, 2, "USB Audio CODEC", "capture"),
            (tx_id, 1, "USB Audio CODEC", "render"),
        )
    else:
        backend, _ = _inject_windows(monkeypatch, _w1_session())
        rx_id, tx_id, indices = W1_RX_ID, W1_TX_ID, (1, 5)
        radio_class, port, model, address = Ic7300SerialRadio, "COM3", "IC-7300", 0x94
        expected_candidates = (
            (rx_id, 1, "Microphone (USB Audio CODEC )", "capture"),
            (tx_id, 5, "Speakers (USB Audio CODEC )", "render"),
        )
    monkeypatch.setattr(usb_driver, "PortAudioBackend", lambda: backend)
    pairing = Mock(wraps=_usb_pairing.pair)
    monkeypatch.setattr(_usb_pairing, "pair", pairing)
    profile = get_radio_profile(model)
    if not codec_matches:
        profile = replace(
            profile,
            usb_identity=UsbAudioIdentity(frozenset({UsbFunctionId("0D8C", "0016")})),
        )
    radio = radio_class(
        device=port,
        profile=profile,
        audio_codec=AudioCodec.PCM_1CH_16BIT,
        rx_device=rx_id if explicit_choice else None,
        tx_device=tx_id if explicit_choice else None,
        civ_link=_FakeSerialCivLink(model_id=address),
        _enumerate_serial_ports_fn=lambda: [],
    )
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = None
    try:
        await radio.connect()
        # Bind the real HTTP/WS dispatcher without the unrelated CAT poller.
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer, _ = await _ws_connect("127.0.0.1", server.port, "/api/v1/audio")
        await _ws_send_text(
            writer,
            json.dumps(
                {
                    "type": "audio_start",
                    "direction": "rx",
                    "preferred_rx_codec": "pcm16",
                }
            ),
        )
        messages = []
        async with asyncio.timeout(5):
            while True:
                opcode, payload = await _ws_recv_frame(reader)
                assert opcode == WS_OP_TEXT
                message = json.loads(payload)
                messages.append(message)
                if message["type"] == "audio_format":
                    break

        status, _, body = await _http_get("127.0.0.1", server.port, "/api/v1/info")
        assert status == 200
        audio_receive = json.loads(body)["audioReceive"]
        if not codec_matches and not explicit_choice:
            assert audio_receive["schemaVersion"] == 1
            failure = audio_receive["failure"]
            assert {
                key: value
                for key, value in failure.items()
                if key not in {"candidates", "detail"}
            } == {
                "stage": "rx_start",
                "code": "core_rx_start_failed",
                "reason": "usb_topology_unavailable",
            }
            candidates = failure["candidates"]
            for stable_id, index, name, direction in expected_candidates:
                assert {
                    "stableId": stable_id,
                    "displayName": name,
                    "direction": direction,
                    "hostApi": "ALSA"
                    if os_name.startswith("linux")
                    else "Core Audio"
                    if os_name.startswith("macos")
                    else "MME",
                    "portAudioIndex": index,
                    "nearRadio": True,
                } in candidates
            assert all(
                set(candidate)
                == {
                    "stableId",
                    "displayName",
                    "direction",
                    "hostApi",
                    "portAudioIndex",
                    "nearRadio",
                }
                for candidate in candidates
            )
            # MOR-5389: the category hides which rule refused; the detail
            # names it and summarizes the same offer, a codec still
            # recognized as one.
            assert failure["detail"]["reason"] == "codec_identity_mismatch"
            assert _summaries_align(failure)
            assert any(message["type"] == "error" for message in messages)
            assert radio.audio_session.rx_demand == 0
            assert not (
                backend.rx_streams or backend.tx_streams or backend.duplex_streams
            )
            return

        assert audio_receive == {"schemaVersion": 1, "failure": None}
        if explicit_choice:
            pairing.assert_not_called()
        assert not any(message["type"] == "error" for message in messages)
        assert radio.audio_session.rx_demand == 1
        driver = radio._serial_audio_driver
        assert (
            driver.selected_rx_device.index,
            driver.selected_tx_device.index,
        ) == indices
        assert len(backend.rx_streams) == 1
        assert backend.rx_streams[0].running
        pcm = b"\x01\x00" * 960
        backend.rx_streams[0].inject_frame(pcm)
        opcode, frame = await _ws_recv_frame(reader, timeout=5)
        assert opcode == WS_OP_BINARY
        assert frame[:2] == bytes([MSG_TYPE_AUDIO_RX, AUDIO_CODEC_PCM16])
        assert frame[AUDIO_HEADER_SIZE:] == pcm
    finally:
        try:
            if writer is not None:
                await _close_ws(writer)
        finally:
            try:
                await server.stop()
            finally:
                await radio.disconnect()


async def test_w1_serial_ambiguous_refusal_reaches_ws_client_as_category_only(
    tmp_path, monkeypatch
):
    """MOR-3823 seam test: a REAL S3 ``serial_ambiguous`` pairing refusal —
    the W1 recording plus a second UART on the same hub — travels pairing ->
    driver -> broadcaster to the WebSocket client as the category token only.

    The client frame must never carry the exception text (host-side
    instructions such as "select explicit RX/TX devices" or the
    ``serial_ambiguous`` stage name); the same category is what
    ``/api/v1/info`` publishes under ``audioReceive.failure.reason``.
    """
    session = _w1_session()
    hub = r"USB\VID_0451&PID_2046\6&3878EF1F&0&2"
    serial_row = next(
        row
        for row in session["raw"]["windows"]["devnodes"]
        if row["class_name"] == "Ports"
    )
    session["raw"]["windows"]["devnodes"].append(
        {
            **serial_row,
            "instance_id": r"USB\VID_10C4&PID_EA70\EXTRAUART",
            "parent_id": hub,
            "friendly_name": "Second UART (COM9)",
        }
    )
    backend, _ = _inject_windows(monkeypatch, session)
    monkeypatch.setattr(usb_driver, "PortAudioBackend", lambda: backend)
    radio = Ic7300SerialRadio(
        device="COM3",
        profile=get_radio_profile("IC-7300"),
        audio_codec=AudioCodec.PCM_1CH_16BIT,
        civ_link=_FakeSerialCivLink(model_id=0x94),
        _enumerate_serial_ports_fn=lambda: [],
    )
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = None
    try:
        await radio.connect()
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer, _ = await _ws_connect("127.0.0.1", server.port, "/api/v1/audio")
        await _ws_send_text(
            writer,
            json.dumps(
                {
                    "type": "audio_start",
                    "direction": "rx",
                    "preferred_rx_codec": "pcm16",
                }
            ),
        )
        errors = []
        async with asyncio.timeout(5):
            while True:
                opcode, payload = await _ws_recv_frame(reader)
                assert opcode == WS_OP_TEXT
                message = json.loads(payload)
                if message["type"] == "error":
                    # No part of the exception text may reach the wire.
                    assert b"serial_ambiguous" not in payload
                    assert b"USB audio parents" not in payload
                    assert b"select explicit RX/TX devices" not in payload
                    errors.append(message)
                if message["type"] == "audio_format":
                    break

        assert errors == [
            {
                "type": "error",
                "message": "audio_start: RX audio failed to start: usb_ambiguous",
                "reason": "usb_ambiguous",
            }
        ]
        status, _, body = await _http_get("127.0.0.1", server.port, "/api/v1/info")
        assert status == 200
        failure = json.loads(body)["audioReceive"]["failure"]
        assert failure["reason"] == "usb_ambiguous"
        assert radio.audio_session.rx_demand == 0
    finally:
        try:
            if writer is not None:
                await _close_ws(writer)
        finally:
            try:
                await server.stop()
            finally:
                await radio.disconnect()


class _FakePortAudioError(Exception):
    """The shape sounddevice's PortAudioError has: (message, code[, host error])."""


def _held(value):
    """A holder lookup answer built from the producer's type: *value* is the
    executable of pid 100 (a path or a file name), or ``None`` for nothing
    found (MOR-5628)."""
    if not value:
        return UNKNOWN_HOLDER
    return HolderInfo(exe=value, pid=100, holder_class="other")


def _w1_in_use_facts(endpoint_name, holder):
    """What the W1 in-use refusal saw, as ``detail`` carries it (MOR-5628)."""
    return {
        "endpoint": {"name": endpoint_name, "portAudioIndex": 19},
        "mode": {"requested": "exclusive-preferred", "failed": "shared"},
        "osError": {"code": -9996, "text": REAL_INVALID_DEVICE},
        "holderInfo": (
            {"holderClass": "other", "exe": holder, "pid": 100}
            if holder
            else {"holderClass": "unknown"}
        ),
    }


def _fake_portaudio(session, *, exclusive_error, shared_error):
    """A fake ``sounddevice`` over the W1 enumeration whose WASAPI opens raise.

    It is the lowest seam: everything above it (PortAudioBackend, the capture
    policy, the driver, the radio, the web server and its WebSocket) is real.
    """
    from types import SimpleNamespace

    enumeration = session["raw"]["portaudio"]
    devices = enumeration["devices"]
    opened = []

    class WasapiSettings:
        def __init__(self, exclusive=False, auto_convert=False):
            self.exclusive = exclusive
            self.auto_convert = auto_convert

    class InputStream:
        def __init__(self, **kwargs):
            extra = kwargs.get("extra_settings")
            opened.append(extra.exclusive if extra is not None else None)
            error = exclusive_error if extra and extra.exclusive else shared_error
            if error is not None:
                raise error

        def start(self):
            raise AssertionError("an open that was refused must not start")

        def close(self):
            pass

    def hostapis():
        return [
            {
                "name": api["name"],
                "devices": [
                    d["index"] for d in devices if d["hostapi"] == api["index"]
                ],
                "default_input_device": api["default_input"],
                "default_output_device": api["default_output"],
            }
            for api in enumeration["hostapis"]
        ]

    sd = SimpleNamespace(
        default=SimpleNamespace(device=(19, 17)),
        WasapiSettings=WasapiSettings,
        InputStream=InputStream,
        query_devices=lambda index=None: devices if index is None else devices[index],
        query_hostapis=lambda index=None: (
            hostapis() if index is None else hostapis()[index]
        ),
        check_input_settings=lambda **kwargs: None,
        check_output_settings=lambda **kwargs: None,
    )
    return sd, opened


REAL_INVALID_DEVICE = "Error opening InputStream: Invalid device [PaErrorCode -9996]"
ACCESS_DENIED_ERROR = (
    "Error opening InputStream: Unanticipated host error [PaErrorCode -9999]"
)


@pytest.mark.parametrize(
    "shared_error,reason,lookup_result,holder",
    [
        (
            _FakePortAudioError(REAL_INVALID_DEVICE, -9996),
            "device_in_use",
            "python.exe",
            "python.exe",
        ),
        (
            _FakePortAudioError(REAL_INVALID_DEVICE, -9996),
            "device_in_use",
            r"C:\Users\someone\AppData\Local\Programs\Python\python.exe",
            "python.exe",
        ),
        (_FakePortAudioError(REAL_INVALID_DEVICE, -9996), "device_in_use", None, None),
        (
            _FakePortAudioError(
                ACCESS_DENIED_ERROR,
                -9999,
                ("Windows WASAPI", -2147024891, "Access is denied. (0x80070005)"),
            ),
            "device_access_denied",
            "python.exe",
            None,
        ),
    ],
    ids=[
        "codec-held-by-a-named-program",
        "holder-path-reduced-to-the-file-name",
        "codec-held-by-an-unnamed-program",
        "access-denied-never-names-a-holder",
    ],
)
async def test_w1_exclusive_preferred_in_use_refusal_reaches_ws_client(
    tmp_path, monkeypatch, shared_error, reason, lookup_result, holder
):
    """MOR-4030 seam test: browser ``audio_start`` over the REAL ``/api/v1/audio``
    WebSocket against a W1 Windows pairing in ``exclusive-preferred`` mode.

    Only ``sounddevice`` is faked. The exclusive open and the shared fallback
    both raise the real run's ``Invalid device [PaErrorCode -9996]`` (the codec
    is held by another program), so the refusal is ``device_in_use``; a shared
    failure that says access denied is ``device_access_denied`` (P22). A fake
    holder lookup (the only other fake) names the program: the frame and
    ``/api/v1/info`` carry ``holder`` (the bare file name) for ``device_in_use``
    only, and no ``holder`` key when the lookup finds nothing. The frame below is
    the exact frame the frontend routes to the in-use toast
    (``audio-manager-rx-refusal.isolated.test.ts``).
    """
    session = _w1_session()
    backend, _ = _inject_windows(monkeypatch, session)
    sd, opened = _fake_portaudio(
        session,
        exclusive_error=_FakePortAudioError(REAL_INVALID_DEVICE, -9996),
        shared_error=shared_error,
    )
    real_backend = usb_driver.PortAudioBackend
    lookups = []

    def make_backend(**kwargs):
        made = real_backend(dependency_loader=lambda: (sd, object()), **kwargs)
        made._capture_policy.holder_lookup = lambda name: (
            lookups.append(name) or _held(lookup_result)
        )
        return made

    monkeypatch.setattr(usb_driver, "PortAudioBackend", make_backend)
    radio = Ic7300SerialRadio(
        device="COM3",
        profile=get_radio_profile("IC-7300"),
        audio_codec=AudioCodec.PCM_1CH_16BIT,
        civ_link=_FakeSerialCivLink(model_id=0x94),
        _enumerate_serial_ports_fn=lambda: [],
        capture_mode="exclusive-preferred",
    )
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = None
    try:
        await radio.connect()
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer, _ = await _ws_connect("127.0.0.1", server.port, "/api/v1/audio")
        await _ws_send_text(
            writer,
            json.dumps(
                {
                    "type": "audio_start",
                    "direction": "rx",
                    "preferred_rx_codec": "pcm16",
                }
            ),
        )
        errors = []
        async with asyncio.timeout(5):
            while not errors:
                opcode, payload = await _ws_recv_frame(reader)
                assert opcode == WS_OP_TEXT
                message = json.loads(payload)
                assert message["type"] != "audio_format", "the refused RX started"
                if message["type"] == "error":
                    errors.append(message)

        assert errors == [
            {
                "type": "error",
                "message": f"audio_start: RX audio failed to start: {reason}",
                "reason": reason,
                **({"holder": holder} if holder else {}),
            }
        ]
        # The lookup is asked, with the capture endpoint's name, only for the
        # in-use refusal.
        assert lookups == (
            ["Microphone (USB Audio CODEC )"] if reason == "device_in_use" else []
        )
        # WASAPI exclusive first, then shared WASAPI with auto-convert.
        assert opened == [True, False]
        status, _, body = await _http_get("127.0.0.1", server.port, "/api/v1/info")
        assert status == 200
        failure = json.loads(body)["audioReceive"]["failure"]
        assert failure == {
            "stage": "rx_start",
            "code": "core_rx_start_failed",
            "reason": reason,
            **({"holder": holder} if holder else {}),
            # MOR-5389: an open failure carries no offer, so the OS is asked
            # what it lists. The radio's codec is there — held, not gone.
            # MOR-5628: the in-use refusal also says what was opened (the
            # WASAPI capture endpoint), how (exclusive, then shared), with
            # which raw code and by whom.
            "detail": {
                "reason": reason,
                "candidates": _W1_WASAPI_LISTED,
                **(
                    _w1_in_use_facts(lookups[0], holder)
                    if reason == "device_in_use"
                    else {}
                ),
            },
        }
        # That list is the on-demand listing of GET /api/v1/audio/candidates,
        # reduced: no stable id and no device name travels with it.
        on_demand = await server._audio_broadcaster.audio_candidates()
        assert on_demand is not None and on_demand["source"] == "usb_topology"
        assert failure["detail"]["candidates"] == [
            {
                "direction": candidate["direction"],
                "hostApi": candidate["hostApi"],
                "nearRadio": candidate["nearRadio"],
                "nameClass": "usb_audio_codec" if candidate["nearRadio"] else "other",
            }
            for candidate in on_demand["candidates"]
        ]
        assert "candidates" not in failure
        assert radio.audio_session.rx_demand == 0
    finally:
        try:
            if writer is not None:
                await _close_ws(writer)
        finally:
            try:
                await server.stop()
            finally:
                await radio.disconnect()


@pytest.mark.usefixtures("no_windows_com")
@pytest.mark.parametrize(
    "lookup_result,holder", [(r"C:\Apps\wsjtx.exe", "wsjtx.exe"), (None, None)]
)
async def test_w1_shared_in_use_refusal_reaches_ws_client(
    monkeypatch, lookup_result, holder
):
    """A Windows shared-mode refusal reaches the browser and retained status."""
    session = _w1_session()
    _inject_windows(monkeypatch, session)
    monkeypatch.setattr("rigplane.audio.backend.sys.platform", "win32")
    sd, opened = _fake_portaudio(
        session,
        exclusive_error=None,
        shared_error=_FakePortAudioError(REAL_INVALID_DEVICE, -9996),
    )
    real_backend = usb_driver.PortAudioBackend
    lookups = []

    def make_backend(**kwargs):
        made = real_backend(dependency_loader=lambda: (sd, object()), **kwargs)
        made._capture_policy.holder_lookup = lambda name: (
            lookups.append(name) or _held(lookup_result)
        )
        return made

    monkeypatch.setattr(usb_driver, "PortAudioBackend", make_backend)
    radio = Ic7300SerialRadio(
        device="COM3",
        profile=get_radio_profile("IC-7300"),
        audio_codec=AudioCodec.PCM_1CH_16BIT,
        civ_link=_FakeSerialCivLink(model_id=0x94),
        _enumerate_serial_ports_fn=lambda: [],
        capture_mode="shared",
    )
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = None
    try:
        await radio.connect()
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer, _ = await _ws_connect("127.0.0.1", server.port, "/api/v1/audio")
        await _ws_send_text(
            writer,
            json.dumps(
                {
                    "type": "audio_start",
                    "direction": "rx",
                    "preferred_rx_codec": "pcm16",
                }
            ),
        )
        async with asyncio.timeout(5):
            while True:
                opcode, payload = await _ws_recv_frame(reader)
                assert opcode == WS_OP_TEXT
                message = json.loads(payload)
                assert message["type"] != "audio_format", "the refused RX started"
                if message["type"] == "error":
                    break
        holder_field = {"holder": holder} if holder else {}
        assert message == {
            "type": "error",
            "message": "audio_start: RX audio failed to start: device_in_use",
            "reason": "device_in_use",
            **holder_field,
        }
        assert opened == [None]  # One plain open, without WASAPI extra settings.
        assert lookups == ["Microphone (USB Audio CODEC )"]
        status, _, body = await _http_get("127.0.0.1", server.port, "/api/v1/info")
        assert status == 200
        failure = json.loads(body)["audioReceive"]["failure"]
        assert failure["stage"] == "rx_start"
        assert failure["code"] == "core_rx_start_failed"
        assert failure["reason"] == "device_in_use"
        assert failure.get("holder") == holder
        assert ("holder" in failure) == (holder is not None)
        assert failure["detail"]["reason"] == "device_in_use"
        # MOR-5628: the one plain open was a shared one; no exclusive attempt.
        assert failure["detail"]["mode"] == {
            "requested": "shared",
            "failed": "shared",
        }
        assert failure["detail"]["endpoint"] == {
            "name": "Microphone (USB Audio CODEC )",
            # Shared mode opens the host API pairing picks first: MME.
            "portAudioIndex": 1,
        }
        assert failure["detail"]["osError"] == {
            "code": -9996,
            "text": REAL_INVALID_DEVICE,
        }
        assert (
            failure["detail"]["holderInfo"]
            == _w1_in_use_facts("", holder)["holderInfo"]
        )
        assert radio.audio_session.rx_demand == 0
    finally:
        try:
            if writer is not None:
                await _close_ws(writer)
        finally:
            try:
                await server.stop()
            finally:
                await radio.disconnect()


def _w3_padded_session():
    """W3 with PortAudio list positions matching its indices.

    The runtime enumeration path (``read_portaudio_enumeration``) numbers
    devices by list position, so the four-entry W3 fixture (indices 1, 2, 5,
    6) is padded here with silent entries until position ``i`` carries index
    ``i`` — the same shape the W1 recording already has.
    """
    session = _w3_session()
    by_index = {
        device["index"]: dict(device)
        for device in session["raw"]["portaudio"]["devices"]
    }
    devices = []
    for index in range(7):
        if index in by_index:
            devices.append({**by_index[index], "index": index})
        else:
            devices.append(
                {
                    "index": index,
                    "name": f"Unrelated device {index}",
                    "hostapi": 0,
                    "max_input_channels": 0,
                    "max_output_channels": 0,
                    "default_samplerate": 44100.0,
                    "default_low_input_latency": 0.09,
                    "default_low_output_latency": 0.09,
                    "default_high_input_latency": 0.18,
                    "default_high_output_latency": 0.18,
                }
            )
    session["raw"]["portaudio"]["devices"] = devices
    return session


@pytest.mark.parametrize("variant", W3_ENDPOINT_RENAMES)
async def test_w3_dual_cp210x_browser_audio_start_selects_ic7610_codec(
    monkeypatch, variant
):
    """MOR-3885 seam test: the dual-CP210x topology plus the real IC-7610
    serial backend starts RX through the product ``audio_start`` path.

    Profile loading, pairing, driver selection, and web handling stay real.
    With the old S3 implementation (one serial function per VID:PID) the
    second CP210x refuses pairing and this test fails at ``audio_format``.
    The renames cover the Windows "2-" duplicate prefix and user-chosen
    non-English names on the IC-7610 endpoints: selection follows topology,
    not endpoint names (MOR-3710).
    """
    from rigplane import IC_7610_ADDR

    session = rename_w3_endpoints(_w3_padded_session(), W3_ENDPOINT_RENAMES[variant])
    backend, _ = _inject_windows(monkeypatch, session)
    monkeypatch.setattr(usb_driver, "PortAudioBackend", lambda: backend)
    radio = Icom7610SerialRadio(
        device="COM5",
        profile=get_radio_profile("IC-7610"),
        audio_codec=AudioCodec.PCM_1CH_16BIT,
        civ_link=_FakeSerialCivLink(model_id=IC_7610_ADDR),
        _enumerate_serial_ports_fn=lambda: [],
    )
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = None
    try:
        await radio.connect()
        # Bind the real HTTP/WS dispatcher without the unrelated CAT poller.
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer, _ = await _ws_connect("127.0.0.1", server.port, "/api/v1/audio")
        await _ws_send_text(
            writer,
            json.dumps(
                {
                    "type": "audio_start",
                    "direction": "rx",
                    "preferred_rx_codec": "pcm16",
                }
            ),
        )
        messages = []
        async with asyncio.timeout(5):
            while True:
                opcode, payload = await _ws_recv_frame(reader)
                assert opcode == WS_OP_TEXT
                message = json.loads(payload)
                messages.append(message)
                if message["type"] == "audio_format":
                    break

        status, _, body = await _http_get("127.0.0.1", server.port, "/api/v1/info")
        assert status == 200
        assert json.loads(body)["audioReceive"] == {"schemaVersion": 1, "failure": None}
        assert not any(message["type"] == "error" for message in messages)
        assert radio.audio_session.rx_demand == 1
        driver = radio._serial_audio_driver
        assert (
            driver.selected_rx_device.index,
            driver.selected_tx_device.index,
        ) == (1, 5)
        assert len(backend.rx_streams) == 1
        assert backend.rx_streams[0].running
        pcm = b"\x01\x00" * 960
        backend.rx_streams[0].inject_frame(pcm)
        opcode, frame = await _ws_recv_frame(reader, timeout=5)
        assert opcode == WS_OP_BINARY
        assert frame[:2] == bytes([MSG_TYPE_AUDIO_RX, AUDIO_CODEC_PCM16])
        assert frame[AUDIO_HEADER_SIZE:] == pcm
    finally:
        try:
            if writer is not None:
                await _close_ws(writer)
        finally:
            try:
                await server.stop()
            finally:
                await radio.disconnect()


@pytest.mark.parametrize(
    "shape,port,indices",
    [
        ("split", MAC_PORT, (1, 0)),
        ("split", "/dev/cu.other", (3, 2)),
        ("duplex", FTX_PORT, (3, 3)),
        ("duplex", "/dev/cu.other", (17, 17)),
    ],
)
async def test_macos_same_named_codec_pair_browser_audio_start_uses_own_records(
    monkeypatch, shape, port, indices
):
    """MOR-4356 product seam: browser ``audio_start`` over the REAL
    ``/api/v1/audio`` WebSocket against two macOS radios whose CODECs share
    one CoreAudio name — the split Burr-Brown "USB Audio CODEC" pair
    (IC-705 + IC-7300 shape) and the duplex C-Media "USB Audio Device" pair
    (G7250 + FTX-1 shape).

    Only hardware is faked: topology, PortAudio and the audio backend come
    from the recorded macOS session and the existing helpers; the web
    server, pairing, driver selection and the radio stay real (the duplex
    radio is the real YaesuCatRadio over a scripted CAT transport). With
    the pre-binding name-only record matching each pair refused as
    ``contested`` and these cases fail waiting for ``audio_format``.
    """
    if shape == "split":
        session = _synthetic_macos()
        _second_same_named_burr_brown(session)
    else:
        session = _macos_session()
        _second_same_named_c_media(session)
    backend, _ = _inject_macos(monkeypatch, session)
    monkeypatch.setattr(usb_driver, "PortAudioBackend", lambda: backend)
    if shape == "split":
        radio = Ic705SerialRadio(
            device=port,
            profile=get_radio_profile("IC-705"),
            audio_codec=AudioCodec.PCM_1CH_16BIT,
            civ_link=_FakeSerialCivLink(model_id=0xA4),
            _enumerate_serial_ports_fn=lambda: [],
        )
    else:
        radio = YaesuCatRadio(device=port)
        radio._transport = FakeCatTransport(["ID0840"])
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = None
    try:
        await radio.connect()
        # Bind the real HTTP/WS dispatcher without the unrelated CAT poller.
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer, _ = await _ws_connect("127.0.0.1", server.port, "/api/v1/audio")
        await _ws_send_text(
            writer,
            json.dumps(
                {
                    "type": "audio_start",
                    "direction": "rx",
                    "preferred_rx_codec": "pcm16",
                }
            ),
        )
        messages = []
        async with asyncio.timeout(5):
            while True:
                opcode, payload = await _ws_recv_frame(reader)
                assert opcode == WS_OP_TEXT
                message = json.loads(payload)
                messages.append(message)
                if message["type"] == "audio_format":
                    break

        status, _, body = await _http_get("127.0.0.1", server.port, "/api/v1/info")
        assert status == 200
        assert json.loads(body)["audioReceive"] == {"schemaVersion": 1, "failure": None}
        assert not any(message["type"] == "error" for message in messages)
        assert radio.audio_session.rx_demand == 1
        driver = radio._serial_audio_driver if shape == "split" else radio._audio_driver
        assert (
            driver.selected_rx_device.index,
            driver.selected_tx_device.index,
        ) == indices
        assert len(backend.rx_streams) == 1
        assert backend.rx_streams[0].running
        pcm = b"\x01\x00" * 960
        backend.rx_streams[0].inject_frame(pcm)
        opcode, frame = await _ws_recv_frame(reader, timeout=5)
        assert opcode == WS_OP_BINARY
        assert frame[:2] == bytes([MSG_TYPE_AUDIO_RX, AUDIO_CODEC_PCM16])
        assert frame[AUDIO_HEADER_SIZE:] == pcm
    finally:
        try:
            if writer is not None:
                await _close_ws(writer)
        finally:
            try:
                await server.stop()
            finally:
                await radio.disconnect()


def _ic7300_on_an_absent_port(monkeypatch):
    backend, _ = _inject_windows(monkeypatch, _w1_session())
    monkeypatch.setattr(usb_driver, "PortAudioBackend", lambda: backend)
    return Ic7300SerialRadio(
        device="COM42",
        profile=get_radio_profile("IC-7300"),
        audio_codec=AudioCodec.PCM_1CH_16BIT,
        civ_link=_FakeSerialCivLink(model_id=0x94),
        _enumerate_serial_ports_fn=lambda: [],
    )


def _ic7610_on_an_absent_port(monkeypatch):
    from rigplane import IC_7610_ADDR

    backend, _ = _inject_windows(monkeypatch, _w3_padded_session())
    monkeypatch.setattr(usb_driver, "PortAudioBackend", lambda: backend)
    return Icom7610SerialRadio(
        device="COM42",
        profile=get_radio_profile("IC-7610"),
        audio_codec=AudioCodec.PCM_1CH_16BIT,
        civ_link=_FakeSerialCivLink(model_id=IC_7610_ADDR),
        _enumerate_serial_ports_fn=lambda: [],
    )


def _ftx1_on_an_absent_port(monkeypatch):
    backend, _ = _inject_macos(monkeypatch, _macos_session())
    monkeypatch.setattr(usb_driver, "PortAudioBackend", lambda: backend)
    radio = YaesuCatRadio(device="/dev/cu.usbserial-absent")
    radio._transport = FakeCatTransport(["ID0840"])
    return radio


async def _retained_failure(radio):
    """Start RX once, and read the retained ``audioReceive`` failure back."""
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    try:
        await radio.connect()
        await server._audio_broadcaster.ensure_relay()
        writer = _MemoryWriter()
        await server._handle_http(writer, "GET", "/api/v1/info", {})
        assert writer.buffer.startswith(b"HTTP/1.1 200 ")
        failure = json.loads(writer.buffer.split(b"\r\n\r\n", 1)[1])["audioReceive"][
            "failure"
        ]
        assert radio.audio_session.rx_demand == 0
        return failure
    finally:
        try:
            await server.stop()
        finally:
            await radio.disconnect()


@pytest.mark.parametrize(
    "make_radio,host_api",
    [
        (_ic7300_on_an_absent_port, "MME"),
        (_ic7610_on_an_absent_port, "MME"),
        (_ftx1_on_an_absent_port, "Core Audio"),
    ],
    ids=["ic7300-windows", "ic7610-windows", "ftx1-macos"],
)
async def test_absent_serial_port_refusal_carries_its_reason_on_every_radio(
    monkeypatch, make_radio, host_api
):
    """MOR-5389 seam test: three radios, one shared path, no per-radio branch.

    Each radio sits on a serial port the recorded topology does not know.
    The backend, driver, pairing rule, broadcaster and ``/api/v1/info`` stay
    real; the OS and the radio's control link are faked.
    ``audioReceive.failure.reason`` is the same coarse
    ``usb_topology_unavailable`` on all three — what telemetry saw, with
    nothing behind it. Fails on the old code: ``detail`` did not exist.
    """
    failure = await _retained_failure(make_radio(monkeypatch))
    assert failure["reason"] == "usb_topology_unavailable"
    assert failure["detail"]["reason"] == "serial_not_found"
    assert failure["detail"]["pairingCheck"] == "serial_port_missing"
    assert _summaries_align(failure)
    summaries = failure["detail"]["candidates"]
    assert {summary["direction"] for summary in summaries} == {"capture", "render"}
    # One host API's list, and nothing ranked near a radio that was not found.
    assert {summary["hostApi"] for summary in summaries} == {host_api}
    assert not any(summary["nearRadio"] for summary in summaries)


async def test_unknown_device_override_names_itself_and_lists_what_is_left(
    monkeypatch,
):
    """MOR-5389 seam test: the saved RX choice names a device that is gone.

    The real IC-7300 backend, driver, pairing rule and broadcaster; the OS
    and the CI-V link are faked. This refusal is the ``other`` a support
    event could not split before: it now says the choice is unknown, and
    lists what the OS still offers for the radio. Fails on the old code:
    ``detail`` was absent.
    """
    backend, _ = _inject_windows(monkeypatch, _w1_session())
    monkeypatch.setattr(usb_driver, "PortAudioBackend", lambda: backend)
    radio = Ic7300SerialRadio(
        device="COM3",
        profile=get_radio_profile("IC-7300"),
        audio_codec=AudioCodec.PCM_1CH_16BIT,
        rx_device="MME|name:Gone",
        civ_link=_FakeSerialCivLink(model_id=0x94),
        _enumerate_serial_ports_fn=lambda: [],
    )
    failure = await _retained_failure(radio)
    assert failure["reason"] == "other"
    assert failure["detail"]["reason"] == "override_not_found"
    # Nothing was offered for explicit choice; the listing is the detail's.
    assert "candidates" not in failure
    summaries = failure["detail"]["candidates"]
    assert {(summary["direction"], summary["nearRadio"]) for summary in summaries} >= {
        ("capture", True),
        ("render", True),
    }
    published = json.dumps(failure["detail"])
    assert "USB Audio CODEC" not in published


async def test_same_port_icom_reconnect_discards_inflight_usb_tree(monkeypatch):
    from threading import Event

    from rigplane.audio import _usb_raw_windows

    backend, _ = _inject_windows(monkeypatch, _w3_padded_session())
    current = _usb_raw_windows.read_raw_windows(5)
    # The old inventory precedes COM3's return. Both codecs are already
    # present, so name-based fallback cannot identify the radio's codec.
    old = replace(
        current,
        devnodes=tuple(
            node for node in current.devnodes if "(COM3)" not in node.friendly_name
        ),
    )
    entered, release = Event(), Event()
    calls = []

    def read_tree(timeout):
        calls.append(timeout)
        if len(calls) == 1:
            entered.set()
            wait_until(release.is_set)
            return old
        return current

    monkeypatch.setattr(_usb_raw_windows, "read_raw_windows", read_tree)
    monkeypatch.setattr(usb_driver, "PortAudioBackend", lambda: backend)
    link = _FakeSerialCivLink(model_id=0x94)
    radio = Ic7300SerialRadio(
        device="COM3",
        profile=get_radio_profile("IC-7300"),
        audio_codec=AudioCodec.PCM_1CH_16BIT,
        civ_link=link,
        _enumerate_serial_ports_fn=lambda: [],
    )
    driver = radio._serial_audio_driver
    flight = None
    try:
        await radio.connect()
        radio.warm_usb_audio_tree()
        flight = driver._usb_tree_read
        assert flight is not None
        await await_until(entered.is_set)
        link.ready = False
        await radio.soft_reconnect()
        assert radio.connected
        assert link.connect_calls == 2
        assert link.device_history == []
        assert driver._usb_tree_read is flight
        assert not flight.future.done()

        release.set()
        await await_until(flight.future.done)
        assert driver._last_good_tree is None
        sub = await radio.audio_session.subscribe_rx("after-reconnect")
        try:
            assert driver.rx_running
            assert driver.selected_rx_device.index == 2
            assert driver._last_good_tree[3] is current
            assert len(calls) == 2
        finally:
            await sub.release()
    finally:
        release.set()
        try:
            if flight is not None:
                await await_until(flight.future.done)
        finally:
            await radio.disconnect()


@virtual_clock(start=10.0)
async def test_yaesu_transport_reopen_discards_inflight_usb_tree(clock, monkeypatch):
    from threading import Event

    from test_yaesu_cat_transport import FakeStreamWriter

    from rigplane.audio import _usb_raw_macos
    from rigplane.backends.yaesu_cat import transport as cat_transport

    backend, _ = _inject_macos(monkeypatch, _macos_session())
    read = _usb_raw_macos.read_raw_macos
    entered, release = Event(), Event()
    writers = []

    def blocked(timeout, **kwargs):
        entered.set()
        wait_until(release.is_set)
        return read(timeout, **kwargs)

    async def open_port(device, **kwargs):
        assert device == FTX_PORT
        writer = FakeStreamWriter()
        writers.append(writer)
        return asyncio.StreamReader(), writer

    monkeypatch.setattr(_usb_raw_macos, "read_raw_macos", blocked)
    monkeypatch.setattr(cat_transport, "_require_pyserial_asyncio", lambda: None)
    monkeypatch.setattr(cat_transport, "open_serial_port", open_port)
    clock.scope_to(monkeypatch, cat_transport)
    driver = usb_driver.UsbAudioDriver(
        backend=backend, serial_port=FTX_PORT, monotonic=clock
    )
    radio = YaesuCatRadio(device=FTX_PORT, audio_driver=driver)
    transport = radio._transport
    await transport.connect()
    radio.warm_usb_audio_tree()
    flight = driver._usb_tree_read
    try:
        assert flight is not None
        await await_until(entered.is_set)
        await transport.reconnect()
        assert transport.connected
        assert len(writers) == 2 and writers[0].closed
        assert driver._usb_tree_read is flight
        assert not flight.future.done()
        release.set()
        await await_until(flight.future.done)
        assert driver._last_good_tree is None
    finally:
        release.set()
        try:
            if flight is not None:
                await await_until(flight.future.done)
        finally:
            await transport.close()


@pytest.mark.parametrize("missing_endpoint", [False, True])
@virtual_clock
async def test_cached_tree_restart_over_web_audio(clock, monkeypatch, missing_endpoint):
    from threading import Event

    from rigplane.audio import _usb_raw_windows

    backend, _ = _inject_windows(monkeypatch, _w1_session())
    monkeypatch.setattr(usb_driver, "PortAudioBackend", lambda: backend)
    read = _usb_raw_windows.read_raw_windows
    entered = Event()
    release = Event()
    pending = False
    waiting_reads = []
    wait = usb_driver._UsbTreeRead.wait

    def reader(timeout):
        if pending:
            entered.set()
            release.wait()
        return read(timeout)

    async def observed_wait(flight, timeout):
        if pending:
            waiting_reads.append(flight)
        return await wait(flight, timeout)

    monkeypatch.setattr(_usb_raw_windows, "read_raw_windows", reader)
    monkeypatch.setattr(usb_driver._UsbTreeRead, "wait", observed_wait)
    radio = Ic7300SerialRadio(
        device="COM3",
        profile=get_radio_profile("IC-7300"),
        audio_codec=AudioCodec.PCM_1CH_16BIT,
        civ_link=_FakeSerialCivLink(model_id=0x94),
        _enumerate_serial_ports_fn=lambda: [],
    )
    driver = radio._serial_audio_driver
    driver._monotonic = clock
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = None
    flight = None
    start = {"type": "audio_start", "direction": "rx", "preferred_rx_codec": "pcm16"}

    try:
        await _connect_driven(radio, clock)
        assert driver._usb_tree_read is None
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader_ws, writer, _ = await _ws_connect(
            "127.0.0.1", server.port, "/api/v1/audio"
        )
        await await_until(lambda: driver._last_good_tree is not None)
        assert not driver.rx_running
        await _ws_send_text(writer, json.dumps(start))
        async with asyncio.timeout(5):
            while True:
                opcode, payload = await _ws_recv_frame(reader_ws)
                assert opcode == WS_OP_TEXT
                message = json.loads(payload)
                assert message["type"] != "error"
                if message["type"] == "audio_format":
                    break
        await _ws_send_text(
            writer, json.dumps({"type": "audio_stop", "direction": "rx"})
        )
        await await_until(
            lambda: radio.audio_session.rx_demand == 0 and not driver.rx_running
        )
        if missing_endpoint:
            backend._devices = [d for d in backend._devices if int(d.id) != 1]
        pending = True
        await _ws_send_text(writer, json.dumps(start))
        await await_until(entered.is_set, description="the gated USB tree worker")
        (flight,) = await await_until(
            lambda: waiting_reads, description="the RX topology wait"
        )
        assert not flight.future.done()
        await clock.elapse(5.01)
        if missing_endpoint:
            # The web error is sent after diagnostic candidate listing, which
            # joins the same read with its own topology budget.
            await await_until(
                lambda: len(waiting_reads) >= 2,
                description="the diagnostic candidate topology wait",
            )
            assert waiting_reads[1] is flight
            await clock.elapse(5.01)
        async with asyncio.timeout(5):
            while True:
                opcode, payload = await _ws_recv_frame(reader_ws)
                assert opcode == WS_OP_TEXT
                message = json.loads(payload)
                if message["type"] in {"error", "audio_format"}:
                    break
        assert not flight.future.done()
        if missing_endpoint:
            assert message["type"] == "error"
            status, _, body = await _http_get("127.0.0.1", server.port, "/api/v1/info")
            assert status == 200
            detail = json.loads(body)["audioReceive"]["failure"]["detail"]
            assert detail["reason"] == "topology_mismatch"
            assert detail["treeSource"] == "last_good"
            assert detail["treeReadCause"] == "native_pending"
            assert detail["treeReadDurationMs"] == pytest.approx(5000, abs=1)
        else:
            assert message["type"] == "audio_format"
            assert not release.is_set()
            pcm = b"\x01\x00" * 960
            backend.rx_streams[-1].inject_frame(pcm)
            await clock.elapse(0.5)  # release the sender's old queue wait
            opcode, frame = await _ws_recv_frame(reader_ws, timeout=5)
            assert opcode == WS_OP_BINARY
            assert frame[:2] == bytes([MSG_TYPE_AUDIO_RX, AUDIO_CODEC_PCM16])
            assert frame[AUDIO_HEADER_SIZE:] == pcm
    finally:
        release.set()
        try:
            if flight is not None:
                await await_until(flight.future.done)
            await await_until(lambda: usb_driver.bounded_portaudio_pool.inflight == 0)
            if writer is not None:
                await _close_ws(writer)
        finally:
            try:
                await server.stop()
            finally:
                await _disconnect_driven(radio, clock)


@pytest.mark.parametrize("provider", ["icom-serial", "yaesu-serial", "network-radio"])
async def test_web_warms_only_ready_providers_with_the_usb_tree_capability(
    monkeypatch, provider
):
    from rigplane.audio.backend import FakeAudioBackend

    driver = usb_driver.UsbAudioDriver(backend=FakeAudioBackend())
    warm = Mock(spec=driver.warm_usb_tree)
    monkeypatch.setattr(driver, "warm_usb_tree", warm)
    if provider == "icom-serial":
        radio = Ic7300SerialRadio(device="/dev/fake-icom", audio_driver=driver)
    elif provider == "yaesu-serial":
        radio = YaesuCatRadio(device="/dev/fake-yaesu", audio_driver=driver)
    else:
        radio = IcomRadio("192.0.2.1", model="IC-7610")

    ready = False
    monkeypatch.setattr(type(radio), "connected", property(lambda _: ready))
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    serial = provider != "network-radio"
    assert isinstance(radio, UsbAudioTreeWarmupCapable) is serial
    server._warm_usb_audio_tree()
    warm.assert_not_called()

    ready = True
    assert radio_audio_ready(radio)
    server._warm_usb_audio_tree()
    assert warm.call_count == int(serial)


@virtual_clock
async def test_cold_web_audio_start_recovers_from_the_original_late_read(
    clock, monkeypatch
):
    from threading import Event

    from rigplane.audio import _usb_raw_windows

    backend, _ = _inject_windows(monkeypatch, _w3_padded_session())
    monkeypatch.setattr(usb_driver, "PortAudioBackend", lambda: backend)
    original = _usb_raw_windows.read_raw_windows(5)
    release = Event()
    calls = []

    def blocked_read(timeout):
        calls.append(timeout)
        wait_until(release.is_set)
        return original

    waiting = asyncio.Event()
    wait = usb_driver._UsbTreeRead.wait

    async def observed(flight, timeout):
        waiting.set()
        return await wait(flight, timeout)

    monkeypatch.setattr(_usb_raw_windows, "read_raw_windows", blocked_read)
    monkeypatch.setattr(usb_driver._UsbTreeRead, "wait", observed)
    radio = Ic7300SerialRadio(
        device="COM3",
        profile=get_radio_profile("IC-7300"),
        audio_codec=AudioCodec.PCM_1CH_16BIT,
        civ_link=_FakeSerialCivLink(model_id=0x94),
        _enumerate_serial_ports_fn=lambda: [],
    )
    driver = radio._serial_audio_driver
    driver._monotonic = clock
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    start = json.dumps(
        {"type": "audio_start", "direction": "rx", "preferred_rx_codec": "pcm16"}
    )

    async def receive_start_outcome():
        while True:
            opcode, payload = await _ws_recv_frame(reader)
            assert opcode == WS_OP_TEXT
            message = json.loads(payload)
            if message["type"] in {"error", "audio_format"}:
                return message["type"]

    async def audio_receive_status():
        status, _, body = await _http_get("127.0.0.1", server.port, "/api/v1/info")
        assert status == 200
        return json.loads(body)["audioReceive"]

    writer = None
    flight = None
    try:
        await _connect_driven(radio, clock)
        assert driver._last_good_tree is None
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer, _ = await _ws_connect("127.0.0.1", server.port, "/api/v1/audio")
        await _ws_send_text(writer, start)
        await await_until(waiting.is_set)
        await await_until(lambda: len(calls) == 1)
        flight = driver._usb_tree_read
        assert flight is not None
        await clock.elapse(5.0)
        assert await receive_start_outcome() == "error"
        # The failed start still sends its advisory format reply after the error.
        assert await receive_start_outcome() == "audio_format"
        assert not flight.future.done()
        assert driver._last_good_tree is None
        assert not backend.rx_streams
        bus = radio.audio_bus
        assert bus.subscriber_count == 0
        assert not bus.rx_active
        assert radio.audio_session.rx_demand == 0
        failure = (await audio_receive_status())["failure"]
        assert failure["code"] == "core_rx_start_failed"
        assert failure["reason"] == "usb_topology_unavailable"
        assert failure["detail"]["pairingCheck"] == "device_tree_read_budget_exceeded"
        assert failure["detail"]["treeReadCause"] == "native_pending"
        assert failure["detail"]["treeReadDurationMs"] == pytest.approx(5000, abs=1)
        assert "treeSource" not in failure["detail"]

        release.set()
        await await_until(flight.future.done)
        assert driver._last_good_tree is not None
        assert driver._last_good_tree[3] is original
        await _ws_send_text(writer, start)
        assert await receive_start_outcome() == "audio_format"
        await await_until(
            lambda: bus.rx_active and bus.subscriber_count == 1,
            description="the retry's live RX bus subscription",
        )
        assert radio.audio_session.rx_demand == 1
        selected_rx = driver.selected_rx_device
        assert selected_rx is not None
        assert selected_rx.index == 2
        assert len(backend.rx_streams) == 1
        assert backend.rx_streams[0].running
        pcm = b"\x01\x00" * 960
        backend.rx_streams[0].inject_frame(pcm)
        # Let the sender's 500 ms wait on the first start's queue expire.
        await clock.elapse(0.5)
        async with asyncio.TaskGroup() as tasks:
            received = tasks.create_task(_ws_recv_frame(reader))
            await await_until(
                received.done, description="the retry's PCM WebSocket frame"
            )
            opcode, frame = received.result()
        assert opcode == WS_OP_BINARY
        assert frame[:2] == bytes([MSG_TYPE_AUDIO_RX, AUDIO_CODEC_PCM16])
        assert frame[AUDIO_HEADER_SIZE:] == pcm
        assert await audio_receive_status() == {"schemaVersion": 1, "failure": None}
        assert len(calls) == 1
        assert driver._last_good_tree is not None
        assert driver._last_good_tree[3] is original
    finally:
        release.set()
        try:
            if flight is not None:
                await await_until(flight.future.done)
            if writer is not None:
                await _close_ws(writer)
        finally:
            try:
                await server.stop()
            finally:
                await _disconnect_driven(radio, clock)


# ---------------------------------------------------------------------------
# MOR-5889: a slow USB device-list read across a serial drop and return
# ---------------------------------------------------------------------------

# Virtual seconds the OS USB tree read takes in these scenarios. 3 s fits the
# receive start's own topology budget (``usb_driver._USB_TOPOLOGY_TIMEOUT_S``)
# from wherever the read starts; the rest do not. Against the 8 s client
# delay of case B, a warm read started at the link's return covers up to the
# delay plus that budget; 15 s and 25 s stay out of reach. None of the
# durations sits on a budget edge: the pump releases a read exactly at its
# due virtual second (run 2), so the 5 s budget and an exactly due read are
# never ambiguous — the smallest margin in play is 1 s against a 0.05 s step.
_MOR5889_READ_DURATIONS_S = [3.0, 6.0, 10.0, 15.0, 25.0]
_MOR5889_AUDIO_START_DELAY_S = 8.0
_MOR5889_RX_START = json.dumps(
    {"type": "audio_start", "direction": "rx", "preferred_rx_codec": "pcm16"}
)
#: Virtual step of the pump.
_MOR5889_PUMP_STEP_S = 0.05
#: The no-client-action window whose client view case A pins (run 2).
_MOR5889_CLIENT_VIEW_WINDOW_S = 35.0


class _Mor5889Pump:
    """The ONE way the MOR-5889 slow-read tests move virtual time (run 2).

    Run 1's fake slow reader polled the virtual clock from its real worker
    thread: ``_finish``, ``clock.elapse`` and ``await_until_released`` moved
    virtual time without waiting for that thread, so virtual time could pass
    the read's due moment — or the whole 5 s budget — before the worker had
    entered the reader (CI: zero reads recorded, or a read that landed after
    its budget). Here the fake reader records its virtual start, signals
    that it entered, and blocks on a ``threading.Event``; it never polls the
    clock. The pump holds the other half: before every step it waits for a
    read the driver has in flight to enter the fake reader (a real event,
    ``await_until``), and a read due at or before the next step is released
    exactly at its due time, then awaited until its future is done and the
    loop has settled, before time moves on. Virtual time can therefore never
    pass a read's start or its due moment.

    Run 4: the tree read is not the only real thread. ``virtual_clock``
    inlines only the loop's default executor, so every job on
    ``bounded_portaudio_pool`` — the enumeration and pairing
    (``run_bounded``) around the tree read in ``_select_devices_bounded``,
    stream opens (``open_stream_bounded``) and stops (``_submit_stop``) —
    runs on a real worker, while the loop-side caller bounds it with a
    VIRTUAL timer. A step that moved time while such a job was still queued
    burned its whole budget in the real milliseconds the worker needed to
    start (CI: "RX device enumeration timed out after 5.000000000000001s"
    for a job that takes no time, the 8 s "RX stream stop timed out", a
    connect that never completed in 10 virtual seconds, a read that started
    at 0.6 instead of 0.0). So before every step the pump also waits, on
    real time, until ``bounded_portaudio_pool.inflight`` counts nothing but
    a slow read blocked in the fake reader (that one is submitted through
    ``submit_tracked_sync`` and counts too; the pump releases it at its due
    second), then lets the loop settle and repeats until quiet: a settled
    job's loop-side waiter can submit the next one (enumeration → tree read
    → pairing → open). No pool job here needs virtual time to finish, so
    the real-time wait cannot deadlock.

    ``reads`` collects one record per slow read in worker-entry order, with
    the ``started`` / ``due`` / ``ended`` virtual seconds. ``slow`` engages
    the fake reader; ``release_all`` frees every blocked read at teardown.
    """

    def __init__(self, clock, driver, read_duration):
        self.clock = clock
        self._driver = driver
        self.read_duration = read_duration
        self.slow = False
        self.reads: list[SimpleNamespace] = []
        self._reads_lock = threading.Lock()

    # -- the worker-thread side: the fake slow reader ---------------------

    def wrap_reader(self, fast_read):
        def read(timeout_s, **kwargs):
            if not self.slow:
                return fast_read(timeout_s, **kwargs)
            started = self.clock()
            record = SimpleNamespace(
                started=started,
                due=started + self.read_duration,
                entered=threading.Event(),
                release=threading.Event(),
                ended=None,
            )
            with self._reads_lock:
                self.reads.append(record)
            record.entered.set()
            record.release.wait()
            return fast_read(timeout_s, **kwargs)

        return read

    def release_all(self):
        with self._reads_lock:
            records = list(self.reads)
        for record in records:
            record.release.set()

    # -- the loop side -----------------------------------------------------

    def _in_flight_read(self):
        """The driver's not-yet-finished tree read, if one is in flight."""
        with self._driver._usb_tree_lock:
            read = self._driver._usb_tree_read
        if read is None or read.future.done():
            return None
        return read

    def _live_record(self):
        """The entered, not-yet-released slow-read record, if any."""
        with self._reads_lock:
            record = self.reads[-1] if self.reads else None
        if (
            record is not None
            and record.entered.is_set()
            and not record.release.is_set()
        ):
            return record
        return None

    def _blocked_records(self):
        """Every slow-read record whose worker is parked in the fake reader."""
        with self._reads_lock:
            return [
                record
                for record in self.reads
                if record.entered.is_set() and not record.release.is_set()
            ]

    async def _settle_pool(self, description=""):
        """Wait out every PortAudio pool job but a blocked slow tree read.

        Real time only (``await_until``); virtual time does not move here.
        The pool is read through the module at call time: the suite's pool
        isolation fixture resets the singleton in place. The one allowed
        survivor is a slow tree read blocked in the fake reader — the pump
        releases it itself at its due second. A pending read that has not
        reached its worker yet counts in ``inflight`` without a record, so
        it is awaited into the fake reader first.
        """
        pool = usb_driver.bounded_portaudio_pool
        while True:
            read = self._in_flight_read()
            if read is not None:
                await await_until(
                    lambda: self._live_record() is not None or read.future.done(),
                    timeout=60.0,
                    description="the in-flight USB tree read entering the fake"
                    f" reader ({description})",
                )
            await await_until(
                lambda: pool.inflight <= len(self._blocked_records()),
                timeout=60.0,
                description=f"the PortAudio worker pool settling ({description})",
            )
            # A settled job's loop-side waiter can submit the next one.
            await self.clock.elapse(0)
            read = self._in_flight_read()
            if pool.inflight <= len(self._blocked_records()) and (
                read is None or self._live_record() is not None
            ):
                return

    async def elapse(self, delta, description=""):
        """Advance virtual time by *delta*; never past a slow read's due.

        Every movement is one capped step, preceded by the pool settle: a
        pool job submitted by a timer fired inside a step is waited out
        before the next step, long before its virtual budget can burn. A
        blocked read's steps stop exactly at its due second.
        """
        clock = self.clock
        target = clock() + delta
        while True:
            await self._settle_pool(description)
            read = self._in_flight_read()
            record = self._live_record() if read is not None else None
            if record is not None and clock() >= record.due:
                # The read is due: release the worker, and wait out the
                # completion and the loop settle before time moves on.
                record.release.set()
                await await_until(
                    read.future.done,
                    timeout=60.0,
                    description=f"the due USB tree read finishing ({description})",
                )
                record.ended = clock()
                await clock.elapse(0)
                continue
            remaining = target - clock()
            if remaining <= 0:
                await clock.elapse(0)
                return
            step = min(_MOR5889_PUMP_STEP_S, remaining)
            if record is not None:
                # Never pass the read's due second: the last step lands on it.
                step = min(step, record.due - clock())
            await clock.elapse(step)

    async def wait_for(self, condition, description, timeout=30.0):
        """Poll *condition* on a real deadline, moving time only via the pump.

        The ``await_until_released`` shape for these tests: what the wait is
        for may sit behind a virtual timer (the topology budget), and the
        delivery itself travels a real socket.
        """
        deadline = time.monotonic() + timeout
        released = 0.0
        while True:
            value = condition()
            if value:
                return value
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"timed out after {timeout}s and {released:g}s of released "
                    f"virtual time waiting for {description}"
                )
            before = self.clock()
            await self.elapse(_MOR5889_PUMP_STEP_S, description)
            released += self.clock() - before
            time.sleep(0.01)
            await asyncio.sleep(0)

    async def finish(self, operation, description=None):
        """``_finish`` on the pump: drive *operation* to completion."""
        name = (
            description
            or getattr(operation, "__name__", None)
            or type(operation).__name__
        )
        task = asyncio.create_task(operation)
        try:
            for _ in range(100):
                await self.elapse(0, name)
                if task.done():
                    return task.result()
                await self.elapse(0.1, name)
            pytest.fail(f"{name} did not complete in 10 virtual seconds")
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _mor5889_rig(personality, clock, monkeypatch, read_duration):
    """A serial radio of *personality* (Icom CI-V or Yaesu CAT) on the shared
    fake cable, with its real USB audio driver over the family's recorded OS
    session.

    Both families run their real serial link (``SerialCivLink`` /
    ``YaesuCatTransport``), so the reopen record (MOR-5664) fires the way it
    does in production. Once ``pump.slow`` is engaged, every USB tree read
    finishes *read_duration* virtual seconds after it started, released by
    the pump exactly at its due second (see :class:`_Mor5889Pump`).
    """
    from rigplane.audio import _usb_raw_macos, _usb_raw_windows

    if personality == "icom":
        backend, _ = _inject_windows(monkeypatch, _w1_session())
        monkeypatch.setattr(
            usb_driver, "PortAudioBackend", lambda *args, **kwargs: backend
        )
        cable = _Cable("icom")
        link = SerialCivLink(
            device="COM3",
            open_serial_connection=cable.open,
            require_optional_deps=False,
        )
        radio = Ic7300SerialRadio(
            device="COM3",
            profile=get_radio_profile("IC-7300"),
            audio_codec=AudioCodec.PCM_1CH_16BIT,
            civ_link=link,
            _enumerate_serial_ports_fn=lambda: [],
        )
        # No CI-V watchdog ticks: the test drives the link-down and the
        # reconnect itself (the hold-off test_owner_reconnect_audio_non_lan
        # uses for the same reason).
        radio._SERIAL_WATCHDOG_INTERVAL_S = 3600.0
        driver = radio._serial_audio_driver
        pump = _Mor5889Pump(clock, driver, read_duration)
        monkeypatch.setattr(
            _usb_raw_windows,
            "read_raw_windows",
            pump.wrap_reader(_usb_raw_windows.read_raw_windows),
        )

        async def drop_and_return():
            await pump.finish(radio._declare_serial_link_down())
            await pump.finish(radio.soft_reconnect())

    else:
        backend, _ = _inject_macos(monkeypatch, _macos_session())
        monkeypatch.setattr(
            usb_driver, "PortAudioBackend", lambda *args, **kwargs: backend
        )
        cable = _Cable("yaesu")
        monkeypatch.setattr(cat_transport, "open_serial_port", cable.open)
        radio = YaesuCatRadio(device=FTX_PORT, profile="ftx1")
        driver = radio._audio_driver
        pump = _Mor5889Pump(clock, driver, read_duration)
        monkeypatch.setattr(
            _usb_raw_macos,
            "read_raw_macos",
            pump.wrap_reader(_usb_raw_macos.read_raw_macos),
        )

        async def drop_and_return():
            # The Yaesu backend has no link watchdog of its own: the owner
            # disconnect + connect pair is its serial drop and return (see
            # test_owner_reconnect_audio_non_lan.py).
            await pump.finish(radio.disconnect())
            await pump.finish(radio.connect())

    driver._monotonic = clock
    # The session liveness watchdog and the bus RX heartbeat must share ONE
    # clock (the MOR-607 caveat in ``AudioSession``): the radio builds both
    # with real ``time.monotonic``, so inject the virtual clock into the two
    # together — otherwise the 35 s client-view pin would depend on real
    # elapsed time (the watchdog compares real stamps and fires
    # ``RX_LIVENESS_TIMEOUT_S`` real seconds after the last frame, whenever
    # the loaded host gets there).
    session = radio.audio_session
    session._monotonic = clock
    session._bus._monotonic = clock
    return SimpleNamespace(
        radio=radio,
        driver=driver,
        backend=backend,
        pump=pump,
        drop_and_return=drop_and_return,
    )


async def _mor5889_start_outcome(reader_ws, pump, received):
    """The next deciding answer to an ``audio_start``: ``error`` or
    ``audio_format``, collecting every text message on the way.

    The answer can be gated on a virtual-clock budget (the topology read's),
    so the wait moves time through the pump while it polls.
    """

    async def collect():
        while True:
            opcode, payload = await _ws_recv_frame(reader_ws, timeout=3600.0)
            if opcode != WS_OP_TEXT:
                continue
            message = json.loads(payload)
            received.append(message)
            if message["type"] in {"error", "audio_format"}:
                return message["type"]

    task = asyncio.create_task(collect())
    try:
        return await pump.wait_for(
            lambda: task.result() if task.done() else None,
            description="the audio_start outcome",
        )
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _mor5889_assert_pcm_flows(reader_ws, backend, pump):
    """A PCM frame injected on the driver's live RX stream reaches the
    WebSocket as a binary pcm16 frame."""
    pcm = b"\x01\x00" * 960
    backend.rx_streams[-1].inject_frame(pcm)

    async def next_binary():
        while True:
            opcode, payload = await _ws_recv_frame(reader_ws, timeout=3600.0)
            if opcode == WS_OP_BINARY:
                return payload

    task = asyncio.create_task(next_binary())
    try:
        frame = await pump.wait_for(
            lambda: task.result() if task.done() else None,
            description="the PCM WebSocket frame",
        )
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert frame[:2] == bytes([MSG_TYPE_AUDIO_RX, AUDIO_CODEC_PCM16])
    assert frame[AUDIO_HEADER_SIZE:] == pcm


async def _mor5889_audio_receive(server):
    """The ``audioReceive`` block of ``/api/v1/info`` (the client view)."""
    status, _, body = await _http_get("127.0.0.1", server.port, "/api/v1/info")
    assert status == 200
    return json.loads(body)["audioReceive"]


async def _mor5889_audio_session(server):
    """The ``audioSession`` block of ``/api/v1/runtime`` (the client view)."""
    status, _, body = await _http_get("127.0.0.1", server.port, "/api/v1/runtime")
    assert status == 200
    return json.loads(body)["audioSession"]


async def _mor5889_teardown(rig, server, writer):
    pump = rig.pump
    pump.slow = False
    pump.release_all()
    try:
        if writer is not None:
            await _close_ws(writer)
        await await_until(
            lambda: usb_driver.bounded_portaudio_pool.inflight == 0,
            description="the PortAudio worker pool draining",
        )
    finally:
        try:
            await server.stop()
        finally:
            await pump.finish(rig.radio.disconnect())


@virtual_clock
@pytest.mark.parametrize("personality", ["icom", "yaesu"])
@pytest.mark.parametrize("read_duration", _MOR5889_READ_DURATIONS_S)
async def test_serial_reconnect_held_rx_demand_slow_usb_tree(
    clock, monkeypatch, personality, read_duration
):
    """MOR-5889 case A: RX demand held across a serial drop and return.

    The radio layer re-arms the held demand right after the link returns
    (``_icom_serial_base.py: _recover_serial_audio_after_connect`` /
    ``yaesu_cat/radio.py: _reestablish_audio_after_connect``), and that
    re-arm starts its own USB tree read, so the read's budget is the
    start's own ``_USB_TOPOLOGY_TIMEOUT_S`` whether or not a warm read ran
    at the reopen. A read inside the budget ends with RX live and no client
    action. A longer read fails the re-arm (the demand survives; nothing
    retries it on its own), the late read still lands in the driver's
    ``_last_good_tree``, and the next client demand edge starts RX from it.

    Run 2: all virtual-time movement goes through the pump, and the failed
    case also pins the client view — ``/api/v1/info`` ``audioReceive`` and
    ``/api/v1/runtime`` ``audioSession`` — at the moment of the failed
    re-arm and 35 virtual seconds later with no client action.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _mor5889_rig(personality, clock, monkeypatch, read_duration)
    radio, driver, backend, pump = rig.radio, rig.driver, rig.backend, rig.pump
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = None
    try:
        await pump.finish(radio.connect())
        assert radio.connected
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer, _ = await _ws_connect("127.0.0.1", server.port, "/api/v1/audio")
        received: list[dict] = []
        await _ws_send_text(writer, _MOR5889_RX_START)
        assert await _mor5889_start_outcome(reader, pump, received) == "audio_format"
        assert not any(message["type"] == "error" for message in received)
        assert driver.rx_running
        assert radio.audio_session.rx_demand == 1
        await _mor5889_assert_pcm_flows(reader, backend, pump)

        pump.slow = True
        await rig.drop_and_return()
        assert radio.connected
        # The re-arm submits its read inside the drop-and-return; wait the
        # worker's entry out through the pump instead of racing it (the
        # run-1 CI flake read ``len(rig.reads) == 0`` here).
        await pump.wait_for(
            lambda: pump.reads or None,
            description="the tree read serving the re-arm",
        )
        assert len(pump.reads) == 1  # one tree read serves the re-arm
        read = pump.reads[0]

        if read_duration <= usb_driver._USB_TOPOLOGY_TIMEOUT_S:
            # The re-arm's read made its budget: RX is back by itself, and
            # the pump released the worker exactly at the read's due second.
            await pump.wait_for(
                lambda: driver.rx_running or None,
                description="RX back after the re-arm's in-budget read",
            )
            assert read.ended == pytest.approx(read.due, abs=1e-6)
            await _mor5889_assert_pcm_flows(reader, backend, pump)
            return

        # The re-arm blew the topology budget: RX stays down and the demand
        # survives; the read is still blocked on its worker.
        assert not driver.rx_running
        assert radio.audio_session.rx_demand == 1
        assert read.ended is None
        # What a client can see at this moment (run 2). The web surface
        # keeps no RX failure — the relay's own start never failed; the
        # radio-layer recovery did. The session watchdog has flipped the
        # silent RX leg to RECOVERING (3 virtual seconds without frames; the
        # re-arm's 5 s budget outlives it), but for these serial backends
        # the transition is surface-only: nothing schedules a retry.
        assert await _mor5889_audio_receive(server) == {
            "schemaVersion": 1,
            "failure": None,
        }
        first_session = await _mor5889_audio_session(server)
        assert first_session["enabled"] is True
        assert first_session["state"] == "recovering"
        assert first_session["rxSilent"] is False
        assert first_session["lastEvent"]["reason"] == "rx_silent"

        # 35 virtual seconds with no client action: the abandoned read lands
        # in the driver's cache, released exactly at its due second, and the
        # client-visible signal does not move.
        await pump.elapse(
            _MOR5889_CLIENT_VIEW_WINDOW_S, "the 35 s no-client-action window"
        )
        assert read.ended == pytest.approx(read.due, abs=1e-6)
        assert driver._last_good_tree is not None
        assert await _mor5889_audio_receive(server) == {
            "schemaVersion": 1,
            "failure": None,
        }
        assert await _mor5889_audio_session(server) == first_session

        # The landed read carries the next client demand edge — here a fresh
        # audio channel.
        await _close_ws(writer)
        writer = None
        await await_until(
            lambda: radio.audio_session.rx_demand == 0,
            description="the closed channel's RX demand release",
        )
        reader, writer, _ = await _ws_connect("127.0.0.1", server.port, "/api/v1/audio")
        received = []
        await _ws_send_text(writer, _MOR5889_RX_START)
        assert await _mor5889_start_outcome(reader, pump, received) == "audio_format"
        assert not any(message["type"] == "error" for message in received)
        assert driver.rx_running
        await _mor5889_assert_pcm_flows(reader, backend, pump)
    finally:
        await _mor5889_teardown(rig, server, writer)


@virtual_clock
@pytest.mark.parametrize("personality", ["icom", "yaesu"])
@pytest.mark.parametrize("read_duration", _MOR5889_READ_DURATIONS_S)
async def test_serial_reconnect_delayed_audio_start_slow_usb_tree(
    clock, monkeypatch, personality, read_duration
):
    """MOR-5889 case B: the audio channel outlives the outage; no RX demand
    is held, and the client's ``audio_start`` lands
    ``_MOR5889_AUDIO_START_DELAY_S`` after the link is ready again, into a
    USB tree read that takes *read_duration*.

    A warm read started at the link's return covers reads up to the delay
    plus the start's own ``_USB_TOPOLOGY_TIMEOUT_S`` budget: the start joins
    the warm flight or its cache and RX runs. A longer read still fails the
    start after one budget — ``usb_topology_unavailable`` with
    ``device_tree_read_budget_exceeded`` / ``native_pending``, the field
    report's signature — then lands in the cache and carries the client's
    retry. Run 2: all virtual-time movement goes through the pump.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _mor5889_rig(personality, clock, monkeypatch, read_duration)
    radio, driver, backend, pump = rig.radio, rig.driver, rig.backend, rig.pump
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = None
    try:
        await pump.finish(radio.connect())
        assert radio.connected
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer, _ = await _ws_connect("127.0.0.1", server.port, "/api/v1/audio")
        # The channel-open warm read (fast here) caches the old link's tree.
        await await_until(
            lambda: driver._last_good_tree is not None,
            description="the channel-open USB tree warm read",
        )
        assert not driver.rx_running

        pump.slow = True
        await rig.drop_and_return()
        assert radio.connected
        # The dead link's tree stays dropped; no read has landed yet.
        assert driver._last_good_tree is None

        # The client asks for RX 8 s after the link is ready again.
        await pump.elapse(_MOR5889_AUDIO_START_DELAY_S, "the audio_start delay")
        received: list[dict] = []
        await _ws_send_text(writer, _MOR5889_RX_START)
        first = await _mor5889_start_outcome(reader, pump, received)
        covered = read_duration <= (
            _MOR5889_AUDIO_START_DELAY_S + usb_driver._USB_TOPOLOGY_TIMEOUT_S
        )
        await pump.wait_for(
            lambda: pump.reads or None,
            description="the tree read serving the audio_start",
        )
        assert len(pump.reads) == 1  # one tree read serves the start
        read = pump.reads[0]
        if covered:
            assert first == "audio_format"
            assert not any(message["type"] == "error" for message in received)
            # The read that carried the start was released exactly at its
            # due second (at or before the client's wait ended).
            assert read.ended == pytest.approx(read.due, abs=1e-6)
            assert driver.rx_running
            assert radio.audio_session.rx_demand == 1
            assert await _mor5889_audio_receive(server) == {
                "schemaVersion": 1,
                "failure": None,
            }
            await _mor5889_assert_pcm_flows(reader, backend, pump)
            return

        # The start blew the topology budget after one wait; the failure
        # keeps the field report's signature. The read is still blocked on
        # its worker.
        assert first == "error"
        assert read.ended is None
        # The failed start still sends its advisory format reply after the
        # error (pinned the same way in
        # test_cold_web_audio_start_recovers_from_the_original_late_read).
        assert await _mor5889_start_outcome(reader, pump, received) == "audio_format"
        assert not driver.rx_running
        assert radio.audio_session.rx_demand == 0
        failure = (await _mor5889_audio_receive(server))["failure"]
        assert failure["code"] == "core_rx_start_failed"
        assert failure["reason"] == "usb_topology_unavailable"
        detail = failure["detail"]
        assert detail["pairingCheck"] == "device_tree_read_budget_exceeded"
        assert detail["treeReadCause"] == "native_pending"
        assert detail["treeReadDurationMs"] == pytest.approx(5000, abs=1)
        assert "treeSource" not in detail

        # The read lands in the cache when it finishes, released exactly at
        # its due second; the client's retry on the same channel starts RX
        # from it.
        await pump.elapse(max(0.0, read.due - clock()) + 0.1, "the late USB tree read")
        assert read.ended == pytest.approx(read.due, abs=1e-6)
        assert driver._last_good_tree is not None
        await _ws_send_text(writer, _MOR5889_RX_START)
        assert await _mor5889_start_outcome(reader, pump, received) == "audio_format"
        assert driver.rx_running
        assert radio.audio_session.rx_demand == 1
        await _mor5889_assert_pcm_flows(reader, backend, pump)
        assert await _mor5889_audio_receive(server) == {
            "schemaVersion": 1,
            "failure": None,
        }
    finally:
        await _mor5889_teardown(rig, server, writer)
