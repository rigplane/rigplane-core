"""Server-side TX frame accounting and the operator toast (MOR-4602).

The two silent server-side TX failure classes from the mic error-routing
audit:

* sustained dropping at the codec/push boundary — no decoder, decode
  failure, send-to-radio error: the browser keeps sending, the radio is
  keyed, and no modulation reaches the air while nothing on screen says
  so;
* a transmission that ends with zero frames received (the 44.1 kHz
  encoder class, MOR-4594): the ``TX stopped`` log line carried no frame
  count, so a support report showed the failure only by the absence of
  ``TX frame #1``.

One mechanism only: the existing ``send_notification_to_session`` toast
path, one toast per transmission per class, plus a frame count on the
stop log line. The toast targets the audio channel's session control
channel, resolved through the real ControllerAuthority (each channel
attaches with its own label; the control channel registers for targeted
sends under its own). No clocks anywhere: the sustained-drop streak is
counted in frames.

MOR-5829 extends the zero-frames class only: the browser reports the
input it opened (``audio_tx_input``), and the same toast then names the
device, with one structured log line and a copy for the support report.

MOR-5849 adds what tells a crackle apart: the stop line and the support
report count the gaps in the browser's frame sequence, the frames that
arrived late or twice, and the underruns of the station's TX output.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import zipfile
import logging
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from _order_sensitive_radios import LanLikeRadio
from test_managed_tx_authority import authority
from test_web_controller import request

from rigplane.audio.backend import (
    AudioDeviceId,
    AudioDeviceInfo,
    FakeAudioBackend,
    FakeTxStream,
    TxOutputHealth,
    TxStreamHealth,
)
from rigplane.audio.bus import AudioBus
from rigplane.audio.session import AudioSession
from rigplane.audio.usb_driver import TX_HEALTH_RETIRED, UsbAudioDriver
from rigplane.backends._icom_serial_base import _IcomSerialRadioBase
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core._bounded_queue import BoundedQueue
from rigplane.core.types import AudioCodec
from rigplane.runtime.controller_authority import (
    ControllerAuthority,
    ControllerTicket,
)
from rigplane.web import server as server_module
from rigplane.web.channel_attach import data_channel_spec
from rigplane.web.handlers import AudioHandler
from rigplane.web.handlers.audio import (
    TX_DROP_NOTIFY_AFTER,
    AudioBroadcaster,
    parse_tx_input_facts,
)
from rigplane.web.protocol import (
    AUDIO_CODEC_OPUS,
    AUDIO_CODEC_PCM16,
    AUDIO_HEADER_SIZE,
    MSG_TYPE_AUDIO_TX,
)
from rigplane.web.server import WebConfig, WebServer

if TYPE_CHECKING:
    from rigplane.diagnostics.contributor import TxStreamFacts

_LOGGER = "rigplane.web.handlers.audio"


class _SessionLanRadio(LanLikeRadio):
    """LAN-like stub + radio-owned session singleton (MOR-579 shape)."""

    capabilities = {"audio", "tx"}
    backend_id = "rigplane"
    has_usb_audio = True
    audio_sample_rate = 48000

    def __init__(self) -> None:
        super().__init__()
        self.pushed: list[bytes] = []
        self._audio_session: AudioSession | None = None

    @property
    def audio_session(self) -> AudioSession:
        if self._audio_session is None:
            self._audio_session = AudioSession(self)
        return self._audio_session

    async def push_tx(self, audio_data: bytes) -> None:
        await super().push_tx(audio_data)  # raises unless TX is armed
        self.pushed.append(audio_data)


class _PushRefusingRadio(_SessionLanRadio):
    """Radio whose TX push path always fails (send-to-radio error class)."""

    async def push_tx(self, audio_data: bytes) -> None:
        raise RuntimeError("send-to-radio failure")


class _CapturingWs:
    """WS double capturing the JSON text frames the handler sends."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.recv = AsyncMock()
        self.send_binary = AsyncMock()

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))


class _CapturingServer:
    """Server double capturing targeted session notifications."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send_notification_to_session(
        self,
        session_id: str,
        level: str,
        message: str,
        category: str = "system",
        *,
        code: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> bool:
        self.sent.append(
            {
                "session_id": session_id,
                "level": level,
                "message": message,
                "category": category,
                "code": code,
                "params": params,
            }
        )
        return True


@dataclass
class _Channels:
    """A real authority with the native primary, the browser auxiliary
    control channel and the audio channel of one session."""

    ctrl: ControllerAuthority
    key: str
    control: ControllerTicket
    browser: ControllerTicket
    audio: ControllerTicket


async def _noop_cleanup() -> None:
    return None


@pytest.fixture
async def controller_station() -> Any:
    """A real WebServer with its controller authority installed and the
    managed-TX port wired (the ``test_web_controller.station`` shape), so
    the HTTP acquisition and the audio gate behave as in production."""
    import time as _time

    from rigplane.core.state_pipeline_contracts import (
        Observation,
        SourceMetadata,
    )
    from rigplane.core.tx_observation import OBSERVED_PTT_PATH, ObservedPtt
    from test_managed_tx_web_projection import _GatePort

    managed, *_ = authority()
    server = WebServer(None, WebConfig(radio_model="IC-7610"))
    server._production_managed_tx_port = _GatePort(managed)
    server._controller_installed = True
    server._controller_enforcement_ready = True
    server.command_state_store.apply_current(
        Observation(
            path=OBSERVED_PTT_PATH,
            value=ObservedPtt.OFF,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=_time.monotonic(),
            max_age=60,
        )
    )
    yield server, managed
    server._controller.revoke()
    await server._controller.settle()
    await managed.close()


@pytest.fixture
async def local_channels() -> Any:
    """Local-mode multi-client session: one key, native primary (the
    companion), browser auxiliary control, audio auxiliary — the shape
    the desktop-PTT case produces."""
    ctrl = ControllerAuthority(ready=lambda: True, cleanup=_noop_cleanup)
    grant = ctrl.acquire("browser")
    key = grant["controller_key"]
    control = ctrl.attach(key, "primary", "controller-test-native")
    browser = ctrl.attach(key, "auxiliary", "controller-test-browser")
    ctrl.add_channel(browser, lambda: None)
    audio = ctrl.attach(key, "auxiliary", "controller-test-audio")
    yield _Channels(ctrl, key, control, browser, audio)
    ctrl.revoke()
    await ctrl.settle()


@pytest.fixture
async def remote_channels() -> Any:
    """Remote mode: one exclusive key, global native control primary,
    browser auxiliary control, audio auxiliary."""
    ctrl = ControllerAuthority(ready=lambda: True, cleanup=_noop_cleanup)
    await ctrl.set_mode("remote")
    grant = ctrl.acquire("pro")
    key = grant["controller_key"]
    control = ctrl.attach(key, "primary", "controller-test-rnative")
    browser = ctrl.attach(key, "auxiliary", "controller-test-rbrowser")
    ctrl.add_channel(browser, lambda: None)
    audio = ctrl.attach(key, "auxiliary", "controller-test-raudio")
    yield _Channels(ctrl, key, control, browser, audio)
    ctrl.revoke()
    await ctrl.settle()


def _healthy_decoder(data: bytes) -> bytes:
    return b"pcm:" + data


def _raising_decoder(data: bytes) -> bytes:
    raise ValueError("decode failure")


class _FlippingGate:
    """TX gate that admits the first check and closes every later one."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self) -> bool:
        self.calls += 1
        return self.calls == 1


def _make_handler(
    radio: _SessionLanRadio,
    *,
    opus_to_pcm: Any = None,
    channels: _Channels | None = None,
    server: Any = None,
    tx_gate: Any = None,
    broadcaster: AudioBroadcaster | None = None,
) -> tuple[AudioHandler, _CapturingWs]:
    """Handler with decoder availability injected, not discovered.

    ``opus_to_pcm=None`` means no transcoder exists; a callable is used
    as the decoder for every Opus frame. ``channels`` wires the real
    authority whose control channel the toast targets.
    """
    ws = _CapturingWs()
    handler = AudioHandler(
        ws,
        radio,
        broadcaster,
        tx_gate=tx_gate,
        controller=channels.ctrl if channels is not None else None,
        controller_ticket=channels.audio if channels is not None else None,
        server=server,
    )

    def _ensure() -> bool:
        if opus_to_pcm is None:
            handler._transcoder = None
            handler._transcoder_rate = 0
            return False
        handler._transcoder = SimpleNamespace(opus_to_pcm=opus_to_pcm)
        handler._transcoder_rate = radio.audio_sample_rate
        return True

    handler._ensure_tx_transcoder = _ensure  # type: ignore[method-assign]
    return handler, ws


_tx_frame_seqs = itertools.count()


def _tx_frame(codec: int, payload: bytes) -> bytes:
    """A TX frame with the next in-order sequence number, as a healthy
    browser sends them."""
    return _tx_seq_frame(next(_tx_frame_seqs), payload, codec=codec)


async def _start_tx(handler: AudioHandler) -> None:
    await handler._handle_control({"type": "audio_start", "direction": "tx"})


async def _stop_tx(handler: AudioHandler) -> None:
    await handler._handle_control({"type": "audio_stop", "direction": "tx"})


def _stop_lines(caplog) -> list[str]:
    return [
        record.message
        for record in caplog.records
        if record.levelno == logging.INFO and "TX stopped" in record.message
    ]


def _tx_seq_frame(seq: int, payload: bytes, *, codec: int = AUDIO_CODEC_PCM16) -> bytes:
    """A TX frame carrying ``seq`` in header bytes 2-3, as the browser
    stamps every frame (``buildTxHeader``; a wrapping uint16)."""
    return (
        bytes([MSG_TYPE_AUDIO_TX, codec, seq & 0xFF, (seq >> 8) & 0xFF])
        + b"\x00" * (AUDIO_HEADER_SIZE - 4)
        + payload
    )


def _stop_line(
    frames: int,
    pushed: int,
    *,
    gaps: int = 0,
    late: int = 0,
    underruns: str = "n/a",
    underrun_ms: str = "n/a",
) -> str:
    """The one stop line of a transmission (MOR-4602 counts, MOR-5849
    gaps and underruns). ``n/a``: the radio reports no TX output health."""
    return (
        f"audio: TX stopped (client request) frames={frames} pushed={pushed} "
        f"seq_gaps={gaps} seq_reordered_or_duplicate={late} "
        f"out_underruns={underruns} out_underrun_ms={underrun_ms}"
    )


def _audio_report(tmp_path: Path, facts: TxStreamFacts | None) -> dict[str, Any]:
    """``audio/audio.json`` as the support report writes it."""
    from rigplane.diagnostics.contributor import BundleContext
    from rigplane.diagnostics.contributors.audio import AudioContributor

    ctx = BundleContext(
        radio=None,
        config_dir=tmp_path,
        log_dir=tmp_path,
        user_description=None,
        issue_ref=None,
        contact_email=None,
        contact_callsign=None,
        submission_id="test",
        generated_at_unix=0,
        last_tx_stream=facts,
    )
    out = tmp_path / "audio"
    out.mkdir()
    AudioContributor().contribute(ctx, out)
    return json.loads((out / "audio.json").read_text(encoding="utf-8"))


def test_every_emitted_tx_toast_code_has_a_catalog_entry_in_every_locale() -> None:
    """The server's toast codes are a contract with the frontend catalog
    (RP-ML-005): a code without ``core.toast.<code>`` renders the generic
    unknown fallback, hiding the cause the toast exists to name. This
    fails the day someone emits a new TX toast code without its entries."""
    import json as _json
    from pathlib import Path as _Path

    locales = _Path(__file__).resolve().parents[1] / "frontend/src/lib/i18n/locales"
    shipped = sorted(p.name for p in locales.glob("*.json"))
    assert shipped, "the locale catalog directory moved — update this test"
    for name in shipped:
        catalog = _json.loads((locales / name).read_text(encoding="utf-8"))
        for code in ("txAudioDropped", "txAudioNoFrames", "txAudioNoFramesInput"):
            key = f"core.toast.{code}"
            assert catalog.get(key), f"{name} lacks {key}"


# ---- MOR-5829: the no-frames toast names the input the browser opened ------

_INPUT_LABEL = "CABLE Output (VB-Audio Virtual Cable)"
_INPUT_FACTS = {
    "label": _INPUT_LABEL,
    "device_id": "7f3a9c21",
    "sample_rate": 48000,
    "channels": 2,
    "context_state": "suspended",
}


def _input_report(**overrides: Any) -> dict[str, Any]:
    """The ``audio_tx_input`` uplink as the browser sends it after
    ``audio_start``: the wire names of ``TxInputFacts``, nothing else."""
    report: dict[str, Any] = {"type": "audio_tx_input", **_INPUT_FACTS}
    report.update(overrides)
    return report


def _no_frames_lines(caplog: Any) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("audio.tx.no_frames:")
    ]


async def test_zero_frame_transmission_names_the_reported_input(
    local_channels, caplog
) -> None:
    """With the browser's report the toast names the input and says what
    to do, the log line carries every fact, and the broadcaster keeps the
    report for the support report."""
    radio = _SessionLanRadio()
    server = _CapturingServer()
    broadcaster = AudioBroadcaster(None)
    handler, _ws = _make_handler(
        radio,
        opus_to_pcm=_healthy_decoder,
        channels=local_channels,
        server=server,
        broadcaster=broadcaster,
    )
    await _start_tx(handler)
    await handler._handle_control(_input_report())

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _stop_tx(handler)

    assert [note["code"] for note in server.sent] == ["txAudioNoFramesInput"] * 2
    note = server.sent[0]
    assert note["level"] == "error"
    assert note["params"] == {"label": _INPUT_LABEL, "rate": 48000, "channels": 2}
    assert note["message"] == (
        "TX stopped with no audio frames received from the browser — input: "
        "CABLE Output (VB-Audio Virtual Cable) (48000 Hz, 2 ch). Choose the "
        "audio source JTDX/WSJT-X sends to as the default recording device "
        "in Windows, or close the other program using it."
    )
    assert _no_frames_lines(caplog) == [
        "audio.tx.no_frames: label='CABLE Output (VB-Audio Virtual Cable)' "
        "device_id=7f3a9c21 sample_rate=48000 channels=2 context_state=suspended"
    ]
    assert broadcaster.tx_no_frames_input() == _INPUT_FACTS
    # The runtime endpoint's identity-free capture diagnostics are not
    # where a device name goes.
    assert broadcaster.capture_diagnostics() == {
        "schemaVersion": 1,
        "lastFailureCategory": None,
    }


async def test_zero_frame_transmission_without_a_report_keeps_the_plain_message(
    local_channels, caplog
) -> None:
    """An older client never sends ``audio_tx_input``: the toast is the
    unchanged MOR-4602 message with no parameters, the log line says that
    nothing was reported, and nothing is retained for the support report."""
    radio = _SessionLanRadio()
    server = _CapturingServer()
    broadcaster = AudioBroadcaster(None)
    handler, _ws = _make_handler(
        radio,
        opus_to_pcm=_healthy_decoder,
        channels=local_channels,
        server=server,
        broadcaster=broadcaster,
    )
    await _start_tx(handler)
    await handler._handle_control({"type": "future_message", "label": "ignored"})

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _stop_tx(handler)

    assert [(n["code"], n["params"]) for n in server.sent] == [
        ("txAudioNoFrames", None),
        ("txAudioNoFrames", None),
    ]
    assert server.sent[0]["message"] == (
        "TX stopped with no audio frames received from the browser"
    )
    assert _no_frames_lines(caplog) == [
        "audio.tx.no_frames: label=None device_id=None sample_rate=None "
        "channels=None context_state=None"
    ]
    assert broadcaster.tx_no_frames_input() is None


async def test_input_facts_belong_to_one_transmission(local_channels) -> None:
    """The latest report of a transmission wins, and a new transmission
    starts without one: the previous device is never named by its toast."""
    radio = _SessionLanRadio()
    server = _CapturingServer()
    handler, _ws = _make_handler(
        radio, opus_to_pcm=_healthy_decoder, channels=local_channels, server=server
    )

    await _start_tx(handler)
    await handler._handle_control(_input_report(label="first"))
    await handler._handle_control(_input_report(label="latest"))
    await _stop_tx(handler)
    await _start_tx(handler)  # reports nothing
    await _stop_tx(handler)

    assert [note["code"] for note in server.sent] == (
        ["txAudioNoFramesInput"] * 2 + ["txAudioNoFrames"] * 2
    )
    assert server.sent[0]["params"]["label"] == "latest"
    assert handler._tx_input_facts is None


async def test_report_without_a_label_keeps_the_plain_toast_and_the_facts(
    local_channels, caplog
) -> None:
    """A browser that names no device gets the plain toast; its other
    facts still reach the log line and the support report."""
    radio = _SessionLanRadio()
    server = _CapturingServer()
    broadcaster = AudioBroadcaster(None)
    handler, _ws = _make_handler(
        radio,
        opus_to_pcm=_healthy_decoder,
        channels=local_channels,
        server=server,
        broadcaster=broadcaster,
    )
    await _start_tx(handler)
    await handler._handle_control(_input_report(label="", device_id=None))

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _stop_tx(handler)

    assert [note["code"] for note in server.sent] == ["txAudioNoFrames"] * 2
    assert _no_frames_lines(caplog) == [
        "audio.tx.no_frames: label='' device_id=None sample_rate=48000 "
        "channels=2 context_state=suspended"
    ]
    assert broadcaster.tx_no_frames_input() == {
        "label": "",
        "device_id": None,
        "sample_rate": 48000,
        "channels": 2,
        "context_state": "suspended",
    }


async def test_report_without_rate_or_channels_fills_their_place_with_a_question_mark(
    local_channels,
) -> None:
    radio = _SessionLanRadio()
    server = _CapturingServer()
    handler, _ws = _make_handler(
        radio, opus_to_pcm=_healthy_decoder, channels=local_channels, server=server
    )
    await _start_tx(handler)
    await handler._handle_control(_input_report(sample_rate="48000", channels=None))
    await _stop_tx(handler)

    assert server.sent[0]["code"] == "txAudioNoFramesInput"
    assert server.sent[0]["params"] == {
        "label": _INPUT_LABEL,
        "rate": "?",
        "channels": "?",
    }
    assert "(? Hz, ? ch)" in server.sent[0]["message"]


async def test_unusable_report_does_not_replace_a_usable_one(local_channels) -> None:
    radio = _SessionLanRadio()
    server = _CapturingServer()
    handler, _ws = _make_handler(
        radio, opus_to_pcm=_healthy_decoder, channels=local_channels, server=server
    )
    await _start_tx(handler)
    await handler._handle_control(_input_report())
    await handler._handle_control(
        {"type": "audio_tx_input", "label": {"nested": "not a string"}}
    )
    await _stop_tx(handler)

    assert server.sent[0]["params"]["label"] == _INPUT_LABEL


async def test_input_report_is_dumped_nowhere_but_the_debug_trace(
    local_channels, caplog
) -> None:
    """The label reaches the INFO log once, as the structured line of the
    transmission that failed; the generic control-message trace of a
    browser self-report stays at DEBUG like ``audio_stats``."""
    radio = _SessionLanRadio()
    handler, _ws = _make_handler(
        radio, opus_to_pcm=_healthy_decoder, channels=local_channels
    )
    await _start_tx(handler)

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await handler._handle_control(_input_report())
    assert _INPUT_LABEL not in caplog.text
    assert "7f3a9c21" not in caplog.text

    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        await handler._handle_control(_input_report())
    assert _INPUT_LABEL in caplog.text


@pytest.mark.parametrize(
    "field,value",
    [
        ("label", 123),
        ("label", None),
        ("label", " \n\t "),
        ("device_id", b"bytes"),
        ("device_id", 42),
        ("sample_rate", True),
        ("sample_rate", 48000.0),
        ("sample_rate", 0),
        ("sample_rate", -1),
        ("sample_rate", 384001),
        ("sample_rate", "48000"),
        ("channels", True),
        ("channels", 0),
        ("channels", 65),
        ("channels", 2.5),
        ("context_state", ["running"]),
    ],
)
def test_input_report_field_that_is_not_usable_reads_as_not_reported(
    field: str, value: Any
) -> None:
    report = _input_report()
    report[field] = value

    facts = parse_tx_input_facts(report)

    assert facts is not None
    assert facts[field] == ("" if field == "label" else None)  # type: ignore[literal-required]


def test_input_report_bounds_strings_and_clears_control_characters() -> None:
    """A label holding a newline must not forge a second log line, and an
    oversized value must not swell the toast or the log."""
    facts = parse_tx_input_facts(
        _input_report(
            label="Mic\r\naudio: TX stopped (faked) frames=9\x00",
            device_id="x" * 500,
            context_state="running\x1b[31m",
        )
    )

    assert facts is not None
    assert facts["label"] == "Mic audio: TX stopped (faked) frames=9"
    assert facts["device_id"] == "x" * 128
    assert facts["context_state"] == "running[31m"


@pytest.mark.parametrize(
    "report",
    [
        {"type": "audio_tx_input"},
        {"type": "audio_tx_input", "label": "", "sample_rate": None},
        {"type": "audio_tx_input", "future_field": {"nested": 1}},
    ],
)
def test_input_report_with_no_usable_fact_is_no_report(report: dict[str, Any]) -> None:
    assert parse_tx_input_facts(report) is None


def test_input_report_keeps_unknown_fields_out_and_keeps_unknown_states() -> None:
    """A newer client's extra fields are ignored; a context state this
    server has never seen is kept, not rejected."""
    facts = parse_tx_input_facts(_input_report(context_state="running/suspended"))

    assert facts is not None
    assert facts["context_state"] == "running/suspended"
    assert set(facts) == set(_INPUT_FACTS)


async def test_input_toast_reaches_the_real_registered_control_queue(
    local_channels,
) -> None:
    """The same seam with a report: the wire notification on the BROWSER
    control queue carries the device as toast parameters, and the real
    server's broadcaster — the one the support report reads — keeps them."""
    radio = _SessionLanRadio()
    server = WebServer(None, WebConfig(radio_model="IC-7300"))
    queue: BoundedQueue[dict[str, Any]] = BoundedQueue(maxsize=100)
    server.register_control_event_queue(
        queue, session_id=local_channels.browser.session_id
    )

    handler, _ws = _make_handler(
        radio,
        opus_to_pcm=_healthy_decoder,
        channels=local_channels,
        server=server,
        broadcaster=server._audio_broadcaster,
    )
    await _start_tx(handler)
    await handler._handle_control(_input_report())
    await _stop_tx(handler)

    frames = [queue.get_nowait() for _ in range(queue.qsize())]
    assert [f["type"] for f in frames] == ["notification"]
    assert frames[0] == {
        "type": "notification",
        "level": "error",
        "message": (
            "TX stopped with no audio frames received from the browser — "
            "input: CABLE Output (VB-Audio Virtual Cable) (48000 Hz, 2 ch). "
            "Choose the audio source JTDX/WSJT-X sends to as the default "
            "recording device in Windows, or close the other program using it."
        ),
        "category": "audio",
        "code": "txAudioNoFramesInput",
        "params": {"label": _INPUT_LABEL, "rate": 48000, "channels": 2},
    }
    assert server._audio_broadcaster.tx_no_frames_input() == _INPUT_FACTS


async def test_sustained_no_decoder_drops_send_one_operator_toast(
    local_channels, caplog
) -> None:
    """Every frame dropped with no decoder: exactly one toast to the
    session's CONTROL channel label, plus the dispatch trace in the log."""
    radio = _SessionLanRadio()
    server = _CapturingServer()
    handler, _ws = _make_handler(
        radio, opus_to_pcm=None, channels=local_channels, server=server
    )
    await _start_tx(handler)

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        for _ in range(TX_DROP_NOTIFY_AFTER + 5):
            await handler._handle_tx_audio(_tx_frame(AUDIO_CODEC_OPUS, b"opus"))

    assert radio.pushed == []
    assert len(server.sent) == 2, "one toast per control channel, per transmission"
    assert {note["session_id"] for note in server.sent} == {
        local_channels.control.session_id,
        local_channels.browser.session_id,
    }, "the browser auxiliary control channel is a target, not just the primary"
    note = server.sent[0]
    assert note["level"] == "error"
    assert note["code"] == "txAudioDropped"
    assert note["params"] == {"reason": "dropped_no_transcoder"}
    assert any(
        "TX operator toast" in record.message and "txAudioDropped" in record.message
        for record in caplog.records
    ), "the toast dispatch leaves a support-report trace"


async def test_sustained_decode_failures_send_one_operator_toast(
    local_channels,
) -> None:
    """A decoder that raises on every frame is the same operator-visible
    failure class, with its own reason token."""
    radio = _SessionLanRadio()
    server = _CapturingServer()
    handler, _ws = _make_handler(
        radio, opus_to_pcm=_raising_decoder, channels=local_channels, server=server
    )
    await _start_tx(handler)

    for _ in range(TX_DROP_NOTIFY_AFTER):
        await handler._handle_tx_audio(_tx_frame(AUDIO_CODEC_OPUS, b"opus"))

    assert radio.pushed == []
    assert [note["code"] for note in server.sent] == [
        "txAudioDropped",
        "txAudioDropped",
    ]
    assert server.sent[0]["params"] == {"reason": "dropped_transcode_failed"}


async def test_sustained_push_errors_send_one_operator_toast(
    local_channels,
) -> None:
    """A radio-side push failure on every frame is the third drop class."""
    radio = _PushRefusingRadio()
    server = _CapturingServer()
    handler, _ws = _make_handler(
        radio, opus_to_pcm=_healthy_decoder, channels=local_channels, server=server
    )
    await _start_tx(handler)

    for _ in range(TX_DROP_NOTIFY_AFTER):
        await handler._handle_tx_audio(_tx_frame(AUDIO_CODEC_OPUS, b"opus"))

    assert radio.pushed == []
    assert [note["code"] for note in server.sent] == [
        "txAudioDropped",
        "txAudioDropped",
    ]
    assert server.sent[0]["params"] == {"reason": "push_tx_error"}


async def test_broken_drop_streak_does_not_notify(local_channels) -> None:
    """Below-threshold streaks interrupted by a pushed frame never toast:
    the streak counts consecutive drops, not total drops."""
    radio = _SessionLanRadio()
    server = _CapturingServer()
    handler, _ws = _make_handler(
        radio, opus_to_pcm=None, channels=local_channels, server=server
    )
    await _start_tx(handler)

    for _ in range(TX_DROP_NOTIFY_AFTER - 1):
        await handler._handle_tx_audio(_tx_frame(AUDIO_CODEC_OPUS, b"opus"))
    await handler._handle_tx_audio(_tx_frame(AUDIO_CODEC_PCM16, b"pcm"))
    for _ in range(TX_DROP_NOTIFY_AFTER - 1):
        await handler._handle_tx_audio(_tx_frame(AUDIO_CODEC_OPUS, b"opus"))

    assert radio.pushed == [b"pcm"]
    assert server.sent == [], "intermittent drops with audio flowing are not sustained"


async def test_gate_withheld_frame_is_neither_pushed_nor_dropped(
    local_channels,
) -> None:
    """A frame the admission guard withholds between the outer gate check
    and submission counts as neither pushed nor dropped."""
    radio = _SessionLanRadio()
    server = _CapturingServer()
    gate = _FlippingGate()
    handler, _ws = _make_handler(
        radio,
        opus_to_pcm=_healthy_decoder,
        channels=local_channels,
        server=server,
        tx_gate=gate,
    )
    await _start_tx(handler)

    await handler._handle_tx_audio(_tx_frame(AUDIO_CODEC_PCM16, b"pcm"))

    assert gate.calls == 2, "outer check plus submission guard"
    assert radio.pushed == []
    assert handler._tx_frames_pushed == 0
    assert handler._tx_frames_received == 1
    assert server.sent == []


async def test_zero_frame_transmission_notifies_once_at_stop(
    local_channels, caplog
) -> None:
    """The 44.1 kHz class: TX opens and closes with no frame ever
    received — one toast at stop, and the stop log names the count."""
    radio = _SessionLanRadio()
    server = _CapturingServer()
    handler, _ws = _make_handler(
        radio, opus_to_pcm=_healthy_decoder, channels=local_channels, server=server
    )
    await _start_tx(handler)

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _stop_tx(handler)
        await _stop_tx(handler)  # a duplicate stop must not toast again

    assert [note["code"] for note in server.sent] == [
        "txAudioNoFrames",
        "txAudioNoFrames",
    ]
    assert {note["session_id"] for note in server.sent} == {
        local_channels.control.session_id,
        local_channels.browser.session_id,
    }
    assert server.sent[0]["level"] == "error"
    assert _stop_lines(caplog) == [_stop_line(0, 0)]


async def test_healthy_transmission_logs_frame_count_without_toast(
    local_channels, caplog
) -> None:
    """A normal transmission keeps its toast silence and gains a count."""
    radio = _SessionLanRadio()
    server = _CapturingServer()
    handler, _ws = _make_handler(
        radio, opus_to_pcm=_healthy_decoder, channels=local_channels, server=server
    )
    await _start_tx(handler)
    for i in range(3):
        await handler._handle_tx_audio(_tx_frame(AUDIO_CODEC_PCM16, b"pcm-%d" % i))

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _stop_tx(handler)

    assert server.sent == []
    assert _stop_lines(caplog) == [_stop_line(3, 3)]


# ---- MOR-5849: the stop line and the report count gaps and underruns ------


def _underruns(events: int, audio_ms: float) -> TxStreamHealth:
    return TxStreamHealth(
        callback_underrun_events=events, callback_underrun_audio_ms=audio_ms
    )


class _UnderrunRadio(_SessionLanRadio):
    """Session radio whose TX output reports health the test can move, as
    the USB audio driver's stream does while it runs.

    ``set_health`` moves the counters of the stream that is open;
    ``replace_stream`` is the driver tearing that stream down and opening
    another in its place: the last reading is kept and a new instance
    counts from zero, as ``UsbAudioDriver.tx_write_health`` reports.
    ``close_stream`` is the stream vanishing and nothing kept of it.
    """

    def __init__(self, events: int = 0, audio_ms: float = 0.0) -> None:
        super().__init__()
        self._instance = 0
        self._retired: tuple[TxOutputHealth, ...] = ()
        self._live: TxOutputHealth | None = None
        self.set_health(events, audio_ms)

    def read_health(self) -> tuple[TxOutputHealth, ...]:
        return self._retired + (() if self._live is None else (self._live,))

    @property
    def tx_output_health(self) -> tuple[TxOutputHealth, ...]:
        return self.read_health()

    def set_health(self, events: int, audio_ms: float) -> None:
        self._live = TxOutputHealth(self._instance, _underruns(events, audio_ms), True)

    def replace_stream(self, events: int = 0, audio_ms: float = 0.0) -> None:
        if self._live is not None:
            self._retired = (self._live._replace(live=False),)
        self._instance += 1
        self.set_health(events, audio_ms)

    def close_stream(self) -> None:
        self._live = None


async def test_stop_line_and_report_count_sequence_gaps_and_repeats(
    local_channels, caplog, tmp_path
) -> None:
    """Frames the handler never sees and frames that arrive late or twice
    are counted per transmission and named on the stop line. The sequence
    wraps at 16 bits like the browser's counter: 65534 and 65535 in order,
    2 skips 0 and 1, 2 again is a repeat, 1 arrives behind 2 and fills its
    place, 0 never comes, 3 in order."""
    radio = _SessionLanRadio()
    broadcaster = AudioBroadcaster(None)
    handler, _ws = _make_handler(
        radio,
        opus_to_pcm=_healthy_decoder,
        channels=local_channels,
        broadcaster=broadcaster,
    )
    await _start_tx(handler)
    for seq in (65534, 65535, 2, 2, 1, 3):
        await handler._handle_tx_audio(_tx_seq_frame(seq, b"pcm"))

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _stop_tx(handler)

    assert radio.pushed == [b"pcm"] * 6, "a late frame is pushed like any other"
    assert _stop_lines(caplog) == [_stop_line(6, 6, gaps=1, late=2)]
    facts = broadcaster.last_tx_stream()
    assert facts == {
        "frames_received": 6,
        "frames_pushed": 6,
        "seq_gaps": 1,
        "seq_reordered_or_duplicate": 2,
        "output_underruns": None,
        "output_underrun_audio_ms": None,
    }
    report = _audio_report(tmp_path, facts)
    assert report["last_tx_stream"] == facts


async def test_a_radio_without_tx_output_health_reports_no_underruns(
    local_channels, caplog, tmp_path
) -> None:
    """No output ring on the TX path is stated as not measured, never as
    a clean zero; and a process without an ended transmission has no
    ``last_tx_stream`` in the report at all."""
    radio = _SessionLanRadio()
    broadcaster = AudioBroadcaster(None)
    assert broadcaster.last_tx_stream() is None
    assert "last_tx_stream" not in _audio_report(tmp_path, None)
    handler, _ws = _make_handler(
        radio, opus_to_pcm=_healthy_decoder, channels=local_channels
    )
    await _start_tx(handler)
    await handler._handle_tx_audio(_tx_seq_frame(0, b"pcm"))
    await _stop_tx(handler)

    assert radio.pushed, "the frame reached the radio"
    assert getattr(radio, "tx_output_health", None) is None


async def test_stop_line_and_report_count_tx_output_underruns(
    local_channels, caplog, tmp_path
) -> None:
    """The underruns of the station's TX output during the transmission:
    counted from the baseline taken at TX start, so a stream that outlives
    the transmission (duplex) reports only what it underran while keyed."""
    radio = _UnderrunRadio(events=5, audio_ms=100.0)
    broadcaster = AudioBroadcaster(None)
    handler, _ws = _make_handler(
        radio,
        opus_to_pcm=_healthy_decoder,
        channels=local_channels,
        broadcaster=broadcaster,
    )
    await _start_tx(handler)  # the baseline: 5 underruns, 100 ms
    await handler._handle_tx_audio(_tx_seq_frame(0, b"pcm"))
    radio.set_health(8, 160.0)

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _stop_tx(handler)

    assert _stop_lines(caplog) == [_stop_line(1, 1, underruns="3", underrun_ms="60.0")]
    facts = broadcaster.last_tx_stream()
    assert facts is not None
    assert facts["output_underruns"] == 3
    assert facts["output_underrun_audio_ms"] == 60.0
    assert _audio_report(tmp_path, facts)["last_tx_stream"] == facts


async def test_reordered_frames_are_not_gaps_and_a_delayed_zero_is_no_restart(
    local_channels, caplog
) -> None:
    """The audio data channel is unordered (``channel_attach.DATA_CHANNELS``).
    Frames 10, 12, 11, 13 all arrive and all are pushed: 11 was late, not
    lost. A number the sequence skips counts as a gap only once
    ``TX_SEQ_REORDER_WINDOW`` newer frames came without it: 15, skipped
    by 16, is still outstanding after 50 newer frames (through 65) and is
    a gap after 51 (through 66); arriving later still, it is a late frame.

    The counter wraps like the browser's, and a 0 that arrives behind 1
    after 65535 is a late frame too, not a capture restart: numbering
    restarts only at the ``audio_start`` that begins a transmission, which
    is where the second transmission's counters start over."""
    assert data_channel_spec("audio").ordered is False
    radio = _SessionLanRadio()
    handler, _ws = _make_handler(
        radio, opus_to_pcm=_healthy_decoder, channels=local_channels
    )
    await _start_tx(handler)
    for seq in (10, 12, 11, 13):
        await handler._handle_tx_audio(_tx_seq_frame(seq, b"pcm"))
    assert handler._tx_seq.gaps == 0
    assert handler._tx_seq.reordered_or_duplicate == 1
    # 14, then 16 skips 15: still outstanding after 50 newer frames.
    for seq in (14, 16, *range(17, 66)):
        await handler._handle_tx_audio(_tx_seq_frame(seq, b"pcm"))
    assert handler._tx_seq.gaps == 0
    await handler._handle_tx_audio(_tx_seq_frame(66, b"pcm"))
    assert handler._tx_seq.gaps == 1, "the 51st newer frame gives 15 up"
    await handler._handle_tx_audio(_tx_seq_frame(15, b"pcm"))  # too late

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _stop_tx(handler)
        await _start_tx(handler)  # the capture boundary
        for seq in (65535, 1, 0, 2):
            await handler._handle_tx_audio(_tx_seq_frame(seq, b"pcm"))
        await _stop_tx(handler)

    # 10, 12, 11, 13, 14, 16, 17..65, 66, 15 = 57 frames.
    assert radio.pushed == [b"pcm"] * 61, "every frame that arrived was pushed"
    assert _stop_lines(caplog) == [
        _stop_line(57, 57, gaps=1, late=2),
        _stop_line(4, 4, gaps=0, late=1),
    ]


class _ClosableGate:
    """TX gate the test opens and closes by hand."""

    def __init__(self) -> None:
        self.admits = True

    async def __call__(self) -> bool:
        return self.admits


async def test_gate_rejected_frame_is_not_a_sequence_gap(
    local_channels, caplog
) -> None:
    """The gate turns frame 11 away between 10 and 12. The frame did
    arrive, so the sequence has no gap in it; only 10 and 12 are pushed,
    and the gate's own warning names the frame it dropped."""
    radio = _SessionLanRadio()
    gate = _ClosableGate()
    handler, _ws = _make_handler(
        radio,
        opus_to_pcm=_healthy_decoder,
        channels=local_channels,
        tx_gate=gate,
    )
    await _start_tx(handler)
    for seq, admits in ((10, True), (11, False), (12, True)):
        gate.admits = admits
        await handler._handle_tx_audio(_tx_seq_frame(seq, b"pcm"))

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _stop_tx(handler)

    assert radio.pushed == [b"pcm", b"pcm"], "the gated frame never reached the radio"
    assert handler._tx_warn_counts["tx_gate_closed"] == 1
    assert _stop_lines(caplog) == [_stop_line(3, 2)]


class _LateStreamRadio(_UnderrunRadio):
    """Radio whose TX stream opens on the first push: a TX-only session
    arms TX lazily (``AudioSession._converge_for_push``)."""

    def __init__(self) -> None:
        super().__init__()
        self.close_stream()

    async def push_tx(self, audio_data: bytes) -> None:
        await super().push_tx(audio_data)
        if self._live is None:
            self.set_health(3, 40.0)


class _StreamClosingBroadcaster:
    """Broadcaster double whose unsubscribe closes the radio's stream, as
    the last RX listener leaving does (the disconnect path stops RX
    first, then TX). Keeps the transmission's facts like the real one."""

    def __init__(self, radio: _UnderrunRadio) -> None:
        self._radio = radio
        self.recorded: list[TxStreamFacts] = []

    async def unsubscribe(self, queue: object) -> None:
        self._radio.close_stream()

    def configure_client_listening(self, _queue: object, requested: bool) -> None:
        assert requested is False

    def record_tx_stream(self, facts: TxStreamFacts) -> None:
        self.recorded.append(facts)


async def test_underruns_of_a_stream_opened_on_the_first_push_are_counted(
    local_channels, caplog
) -> None:
    """The transmission's first reading finds no stream; the first push
    opens one. Its whole life lies inside the transmission, so its
    underruns count from zero instead of reading as not measured."""
    radio = _LateStreamRadio()
    handler, _ws = _make_handler(
        radio, opus_to_pcm=_healthy_decoder, channels=local_channels
    )
    await _start_tx(handler)
    assert radio.tx_output_health == ()
    await handler._handle_tx_audio(_tx_seq_frame(0, b"pcm"))
    assert radio.pushed, "the push opened the stream"

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _stop_tx(handler)

    assert _stop_lines(caplog) == [_stop_line(1, 1, underruns="3", underrun_ms="40.0")]


async def test_underruns_keep_their_last_reading_when_the_stream_closes_first(
    local_channels, caplog
) -> None:
    """Underruns after the last frame and before the last RX listener
    takes the stream down are still the transmission's: the reading is
    taken before that teardown and kept through the final one."""
    radio = _UnderrunRadio(events=5, audio_ms=100.0)
    broadcaster = _StreamClosingBroadcaster(radio)
    handler, _ws = _make_handler(
        radio,
        opus_to_pcm=_healthy_decoder,
        channels=local_channels,
        broadcaster=broadcaster,  # type: ignore[arg-type]
    )
    await _start_tx(handler)
    await handler._handle_tx_audio(_tx_seq_frame(0, b"pcm"))
    radio.set_health(8, 160.0)  # after the last frame
    handler._rx_active = True  # this channel listens to RX as well

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await handler._stop_rx()
        await _stop_tx(handler)

    assert radio.tx_output_health == ()
    assert _stop_lines(caplog) == [_stop_line(1, 1, underruns="3", underrun_ms="60.0")]
    assert broadcaster.recorded[0]["output_underruns"] == 3


async def test_replaced_stream_is_never_subtracted_across_its_counter_reset(
    local_channels, caplog
) -> None:
    """The driver replaces the stream midway. The first instance counts
    to its last reading, the new one from its own zero; one baseline
    subtracted from the other instance's counters would read as a clean
    zero while four underruns happened."""
    radio = _UnderrunRadio(events=5, audio_ms=100.0)
    handler, _ws = _make_handler(
        radio, opus_to_pcm=_healthy_decoder, channels=local_channels
    )
    await _start_tx(handler)
    await handler._handle_tx_audio(_tx_seq_frame(0, b"pcm"))
    radio.set_health(8, 160.0)
    await handler._handle_tx_audio(_tx_seq_frame(1, b"pcm"))
    radio.replace_stream(events=1, audio_ms=20.0)

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _stop_tx(handler)

    assert _stop_lines(caplog) == [_stop_line(2, 2, underruns="4", underrun_ms="80.0")]


_TX_DEVICE = AudioDeviceInfo(
    id=AudioDeviceId(0),
    name="USB Audio CODEC",
    input_channels=2,
    output_channels=2,
    default_samplerate=48_000,
    is_default_input=True,
    is_default_output=True,
)

_RX_DEVICE = AudioDeviceInfo(
    id=AudioDeviceId(1),
    name="BlackHole 2ch",
    input_channels=2,
    output_channels=2,
)


class _ReportingTxStream(FakeTxStream):
    """FakeTxStream whose output ring reports the underruns the test moves."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.output = TxStreamHealth()

    @property
    def write_health(self) -> TxStreamHealth:
        return self.output


class _ReportingTxBackend(FakeAudioBackend):
    """FakeAudioBackend whose TX streams report underruns."""

    def open_tx(self, device: AudioDeviceId, **kwargs: Any) -> FakeTxStream:
        if not any(d.id == device for d in self._devices):
            raise ValueError(f"Unknown device id {device}")
        stream = _ReportingTxStream()
        self.tx_streams.append(stream)
        return stream


def _usb_driver() -> UsbAudioDriver:
    return UsbAudioDriver(
        rx_device=_RX_DEVICE.name,
        tx_device=_TX_DEVICE.name,
        backend=_ReportingTxBackend(devices=[_TX_DEVICE, _RX_DEVICE]),
    )


class _DriverRadio:
    """Radio whose RX and TX legs are a real ``UsbAudioDriver`` on the
    fake backend, wired as the USB backends wire theirs: the session is
    radio-owned (MOR-579), the driver is ``_audio_driver`` and
    ``tx_output_health`` is its ``tx_write_health``."""

    capabilities = {"audio", "tx"}
    backend_id = "rigplane"
    has_usb_audio = True
    audio_sample_rate = 48000
    audio_tx_codec = AudioCodec.PCM_1CH_16BIT
    audio_setup_order = "rx_first"

    def __init__(self) -> None:
        self.pushed: list[bytes] = []
        self.audio_bus = AudioBus(self)
        self._audio_session: AudioSession | None = None
        self._audio_driver = _usb_driver()

    @property
    def audio_session(self) -> AudioSession:
        if self._audio_session is None:
            self._audio_session = AudioSession(self)
        return self._audio_session

    @property
    def tx_output_health(self) -> tuple[TxOutputHealth, ...]:
        return self._audio_driver.tx_write_health

    async def start_rx(self, callback: Any) -> None:
        await self._audio_driver.start_rx(callback)

    async def stop_rx(self) -> None:
        await self._audio_driver.stop_rx()

    async def start_tx(self) -> None:
        await self._audio_driver.start_tx()

    async def push_tx(self, audio_data: bytes) -> None:
        await self._audio_driver._push_tx_pcm(audio_data)
        self.pushed.append(audio_data)

    async def stop_tx(self) -> None:
        await self._audio_driver.stop_tx()


async def test_underruns_survive_another_handlers_rx_teardown(
    local_channels, caplog
) -> None:
    """A second handler drops the last RX subscription after the last TX
    frame of a transmission. The session tears the transmission's stream
    down and opens another in its place. The old stream's underruns came
    after its last frame, so no read of the transmitting handler saw them
    live; they are still the transmission's: the driver keeps a stream's
    last reading at its teardown and hands it out with the readings that
    follow."""
    radio = _DriverRadio()
    broadcaster = AudioBroadcaster(radio)  # type: ignore[arg-type]
    listener, _ws_listener = _make_handler(
        radio,  # type: ignore[arg-type]
        opus_to_pcm=_healthy_decoder,
        channels=local_channels,
        broadcaster=broadcaster,
    )
    transmitter, _ws_transmitter = _make_handler(
        radio,  # type: ignore[arg-type]
        opus_to_pcm=_healthy_decoder,
        channels=local_channels,
        broadcaster=broadcaster,
    )
    await listener._start_rx()
    await _start_tx(transmitter)
    await transmitter._handle_tx_audio(_tx_seq_frame(0, b"pcm"))
    stream = radio._audio_driver._tx_stream
    assert stream is not None and radio.pushed == [b"pcm"]
    assert isinstance(stream, _ReportingTxStream)
    stream.output = _underruns(3, 60.0)  # after the last frame

    await listener._stop_rx()  # the last RX listener leaves

    assert radio._audio_driver._tx_stream is not stream, (
        "the session opened another stream in its place"
    )
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _stop_tx(transmitter)

    assert _stop_lines(caplog) == [_stop_line(1, 1, underruns="3", underrun_ms="60.0")]
    assert broadcaster.last_tx_stream()["output_underruns"] == 3


class _UnreadableHealthRadio(_SessionLanRadio):
    """Radio whose TX output health read fails, as a stream going away
    under the reader can."""

    @property
    def tx_output_health(self) -> tuple[TxOutputHealth, ...]:
        raise OSError("device not connected")


class _OnceUnreadableRadio(_UnderrunRadio):
    """Radio whose TX output health read fails a set number of times, as a
    stream going away under the reader can, then answers again."""

    def __init__(self, events: int, audio_ms: float, failures: int) -> None:
        super().__init__(events, audio_ms)
        self.failures = failures

    def read_health(self) -> tuple[TxOutputHealth, ...]:
        if self.failures:
            self.failures -= 1
            raise OSError("device not connected")
        return super().read_health()


async def test_unreadable_baseline_charges_no_underruns_of_before(
    local_channels, caplog
) -> None:
    """The stream was open before the transmission with 50 underruns of
    its own, and the read at TX start fails once. The healthy reads that
    follow charge none of them to a transmission that underran nothing: an
    unreadable baseline counts from the first reading it could take, where
    an absent stream at TX start counts what it sees later from zero."""
    radio = _OnceUnreadableRadio(events=50, audio_ms=1000.0, failures=1)
    handler, _ws = _make_handler(
        radio, opus_to_pcm=_healthy_decoder, channels=local_channels
    )
    await _start_tx(handler)  # the baseline read fails
    assert radio.failures == 0
    await handler._handle_tx_audio(_tx_seq_frame(0, b"pcm"))

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _stop_tx(handler)

    assert _stop_lines(caplog) == [_stop_line(1, 1, underruns="0", underrun_ms="0.0")]


async def test_unreadable_tx_output_health_never_holds_tx(
    local_channels, caplog
) -> None:
    """A health read that fails is logged and reads as not measured. It
    is telemetry: the client-request stop (errors not suppressed) still
    releases the lease and stops the radio's TX, and raises nothing."""
    radio = _UnreadableHealthRadio()
    handler, _ws = _make_handler(
        radio, opus_to_pcm=_healthy_decoder, channels=local_channels
    )
    await _start_tx(handler)
    await handler._handle_tx_audio(_tx_seq_frame(0, b"pcm"))
    assert radio.pushed, (
        "the unreadable health kept neither TX nor the push from working"
    )

    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        await _stop_tx(handler)

    assert handler._tx_lease is None
    assert radio.audio_session._tx_leases == []
    assert _stop_lines(caplog) == [_stop_line(1, 1)]
    assert any(
        "TX output health unreadable" in record.message for record in caplog.records
    )


async def test_usb_driver_keeps_the_last_reading_of_a_torn_down_tx_stream() -> None:
    """The driver reads the health off the stream that carries TX — here
    its own TX stream (the duplex stream where the codec is opened
    duplex) — and nothing is reported before any exists. A stream it tears
    down leaves its last reading with the driver, handed out before the
    readings that follow: alone while no stream is open, then in front of
    the next stream's. The last ``TX_HEALTH_RETIRED`` readings are kept,
    oldest first, each under its own instance number."""
    driver = _usb_driver()
    assert driver.tx_write_health == ()

    await driver.start_tx()
    first = driver._tx_stream
    assert isinstance(first, _ReportingTxStream)
    first.output = _underruns(1, 20.0)
    assert driver.tx_write_health == (TxOutputHealth(1, _underruns(1, 20.0), True),)
    await driver.stop_tx()

    retired = TxOutputHealth(1, _underruns(1, 20.0), False)
    assert driver.tx_write_health == (retired,), "no stream is open"
    await driver.start_tx()
    assert driver.tx_write_health == (
        retired,
        TxOutputHealth(2, TxStreamHealth(), True),
    )

    for _ in range(TX_HEALTH_RETIRED + 1):
        await driver.stop_tx()
        await driver.start_tx()
    readings = driver.tx_write_health
    assert len(readings) == TX_HEALTH_RETIRED + 1
    assert readings[-1].live is True
    assert [reading.live for reading in readings[:-1]] == [False] * TX_HEALTH_RETIRED
    newest = readings[-1].instance
    assert [reading.instance for reading in readings] == list(
        range(newest - TX_HEALTH_RETIRED, newest + 1)
    )


def test_both_usb_audio_backends_forward_the_tx_output_health() -> None:
    """The handler reads ``tx_output_health`` off the radio it pushes to.
    Both backends that own a USB audio driver answer with that driver's
    TX-carrying stream readings, and with ``None`` for a driver that
    offers none (a test double, a LAN transport)."""
    health = (
        TxOutputHealth(
            1,
            TxStreamHealth(callback_underrun_events=2, callback_underrun_audio_ms=40.0),
            True,
        ),
    )
    icom = object.__new__(_IcomSerialRadioBase)
    icom._serial_audio_driver = SimpleNamespace(tx_write_health=health)
    assert icom.tx_output_health is health
    yaesu = object.__new__(YaesuCatRadio)
    yaesu._audio_driver = SimpleNamespace(tx_write_health=health)
    assert yaesu.tx_output_health is health
    icom._serial_audio_driver = object()
    assert icom.tx_output_health is None


async def test_support_report_carries_the_last_transmission_facts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The facts the audio broadcaster kept reach ``audio/audio.json`` of
    a report built through the real server preview and save, as the
    no-frame browser input does. A server that saw no ended transmission
    reports none."""
    from rigplane.diagnostics import _discovery
    from rigplane.diagnostics.contributors import AudioContributor
    from test_web_diagnostics import (
        _FakeWriter,
        _do_preview,
        _make_reader,
        _make_server,
        _post_headers,
        _stub_dirs,
    )

    built_in = list(_discovery._BUILT_IN_CONTRIBUTORS)
    _discovery._BUILT_IN_CONTRIBUTORS.append(AudioContributor)
    _stub_dirs(monkeypatch, tmp_path)
    facts: TxStreamFacts = {
        "frames_received": 6,
        "frames_pushed": 6,
        "seq_gaps": 2,
        "seq_reordered_or_duplicate": 2,
        "output_underruns": 3,
        "output_underrun_audio_ms": 60.0,
    }
    reported = _make_server()
    reported._audio_broadcaster.record_tx_stream(facts)
    silent = _make_server()
    reports: list[dict[str, Any]] = []
    try:
        for srv in (reported, silent):
            preview = await _do_preview(srv)
            body = json.dumps({"preview_id": preview["preview_id"]}).encode()
            writer = _FakeWriter()
            await srv._handle_diagnose_save(
                writer,  # type: ignore[arg-type]
                headers=_post_headers(
                    body, **{"x-diagnostic-csrf": preview["csrf_token"]}
                ),
                reader=_make_reader(body),
            )
            assert writer.response_status == 200
            zip_path = tmp_path / f"report-{len(reports)}.zip"
            zip_path.write_bytes(writer.response_body)
            with zipfile.ZipFile(zip_path) as zf:
                reports.append(json.loads(zf.read("audio/audio.json")))
    finally:
        _discovery._BUILT_IN_CONTRIBUTORS[:] = built_in
        for srv in (reported, silent):
            await srv._diagnostics.stop()

    assert reports[0]["last_tx_stream"] == facts
    assert "last_tx_stream" not in reports[1]


async def test_duplicate_audio_start_keeps_the_transmission_totals(
    local_channels,
) -> None:
    """A duplicate ``audio_start`` on a live transmission is the same
    transmission: totals and the one-toast latch survive it."""
    radio = _SessionLanRadio()
    server = _CapturingServer()
    handler, _ws = _make_handler(
        radio, opus_to_pcm=_healthy_decoder, channels=local_channels, server=server
    )
    await _start_tx(handler)
    await handler._handle_tx_audio(_tx_frame(AUDIO_CODEC_PCM16, b"pcm"))

    await _start_tx(handler)  # duplicate start on the live transmission
    await _stop_tx(handler)

    assert server.sent == [], "one pushed frame means the transmission is not silent"
    assert handler._tx_frames_received == 1


async def test_accounting_resets_between_transmissions(local_channels, caplog) -> None:
    """Each transmission gets its own accounting: a second one is notified
    again even after the first already toasted."""
    radio = _SessionLanRadio()
    server = _CapturingServer()
    handler, _ws = _make_handler(
        radio, opus_to_pcm=None, channels=local_channels, server=server
    )

    await _start_tx(handler)
    for _ in range(TX_DROP_NOTIFY_AFTER):
        await handler._handle_tx_audio(_tx_frame(AUDIO_CODEC_OPUS, b"opus"))
    await _stop_tx(handler)

    await _start_tx(handler)  # fresh transmission, fresh counters
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await _stop_tx(handler)

    assert [note["code"] for note in server.sent] == [
        "txAudioDropped",
        "txAudioDropped",
        "txAudioNoFrames",
        "txAudioNoFrames",
    ]
    assert _stop_lines(caplog) == [_stop_line(0, 0)]


async def test_without_server_target_degrades_to_log_only(caplog) -> None:
    """A handler constructed without a server (direct construction, or a
    session with no live control channel) keeps today's log-only
    behavior: no crash, no second error channel."""
    radio = _SessionLanRadio()
    handler, _ws = _make_handler(radio, opus_to_pcm=None)
    await _start_tx(handler)

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        for _ in range(TX_DROP_NOTIFY_AFTER):
            await handler._handle_tx_audio(_tx_frame(AUDIO_CODEC_OPUS, b"opus"))
        await _stop_tx(handler)

    assert _stop_lines(caplog) == [_stop_line(TX_DROP_NOTIFY_AFTER, 0)]


async def test_toast_reaches_the_real_registered_control_queue(
    local_channels,
) -> None:
    """Local session end of the real seam: the toast lands as a wire
    notification on the queue registered under the BROWSER control
    channel's label — the auxiliary that holds the operator's toasts
    while a native controller holds the primary."""
    radio = _SessionLanRadio()
    server = WebServer(None, WebConfig(radio_model="IC-7300"))
    queue: BoundedQueue[dict[str, Any]] = BoundedQueue(maxsize=100)
    initial = server.register_control_event_queue(
        queue, session_id=local_channels.browser.session_id
    )
    assert initial["type"] == "full", "registration returns the state baseline"

    handler, _ws = _make_handler(
        radio, opus_to_pcm=None, channels=local_channels, server=server
    )
    await _start_tx(handler)
    for _ in range(TX_DROP_NOTIFY_AFTER):
        await handler._handle_tx_audio(_tx_frame(AUDIO_CODEC_OPUS, b"opus"))

    frames = [queue.get_nowait() for _ in range(queue.qsize())]
    assert [f["type"] for f in frames] == ["notification"]
    assert frames[0] == {
        "type": "notification",
        "level": "error",
        "message": (
            "TX audio frames were dropped; microphone audio is not reaching the radio"
        ),
        "category": "audio",
        "code": "txAudioDropped",
        "params": {"reason": "dropped_no_transcoder"},
    }


async def test_remote_mode_toast_reaches_the_registered_control_channel(
    remote_channels,
) -> None:
    """Remote mode resolves the exclusive grant's control channels the
    same way."""
    radio = _SessionLanRadio()
    server = WebServer(None, WebConfig(radio_model="IC-7300"))
    queue: BoundedQueue[dict[str, Any]] = BoundedQueue(maxsize=100)
    server.register_control_event_queue(
        queue, session_id=remote_channels.browser.session_id
    )

    handler, _ws = _make_handler(
        radio, opus_to_pcm=_healthy_decoder, channels=remote_channels, server=server
    )
    await _start_tx(handler)
    await _stop_tx(handler)

    notes = [
        f
        for f in [queue.get_nowait() for _ in range(queue.qsize())]
        if f["type"] == "notification"
    ]
    assert [n["code"] for n in notes] == ["txAudioNoFrames"]


class _HangingConn:
    """WS double that parks in recv() like an idle open connection."""

    async def recv(self) -> tuple[int, bytes]:
        await asyncio.Event().wait()

    async def send_text(self, text: str) -> None:
        pass

    async def send_binary(self, data: bytes) -> None:
        pass

    async def close(self, code: int = 1000, reason: str = "") -> None:
        pass

    def abort(self) -> None:
        pass

    async def keepalive_loop(self, interval: float) -> None:
        pass


class _CapturingConn(_HangingConn):
    """Idle connection that records the JSON frames it is sent."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))

    def notifications(self, code: str) -> list[dict[str, Any]]:
        return [
            m
            for m in self.sent
            if m.get("type") == "notification" and m.get("code") == code
        ]


class _ScriptedConn(_HangingConn):
    """Audio connection that yields scripted frames, then parks."""

    def __init__(self, frames: list[tuple[int, bytes]]) -> None:
        self._frames = list(frames)

    async def recv(self) -> tuple[int, bytes]:
        if self._frames:
            return self._frames.pop(0)
        return await super().recv()


async def test_serve_client_channel_wires_the_audio_handler_to_the_server(
    monkeypatch,
) -> None:
    """The production attach path passes the server into the audio
    handler — removing that wiring fails here even though every handler
    level test still passes."""
    server = WebServer(None, WebConfig(radio_model="IC-7300"))
    grant = server._controller.acquire("browser")
    key = grant["controller_key"]
    control = server._controller.attach(key, "primary", "controller-test-wcontrol")
    constructed: dict[str, Any] = {}
    real_handler = server_module.AudioHandler

    class _CapturingHandler(real_handler):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            constructed.update(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(server_module, "AudioHandler", _CapturingHandler)

    from rigplane.web.channel_attach import ClientChannelParams

    task = asyncio.create_task(
        server.attach_client_channel(
            _HangingConn(),
            "audio",
            ClientChannelParams(controller_key=key),
            ("127.0.0.1", 1),
            transport="ws",
        )
    )
    try:
        for _ in range(4):
            await asyncio.sleep(0)  # let the attach construct and park in recv
        assert constructed["server"] is server
        assert constructed["controller_ticket"].session_id not in (
            None,
            control.session_id,
        ), "the audio channel attaches with its own label, not the control one"
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    server._controller.revoke()
    await server._controller.settle()


@pytest.mark.realtime(
    reason="awaits real asyncio tasks (attach, control-channel registration "
    "and toast fan-out) through await_until"
)
async def test_sustained_drops_reach_the_browser_control_channel_end_to_end(
    controller_station, monkeypatch
) -> None:
    """The full production path, fake network only: a browser key
    acquired over the real HTTP route, a native primary, the browser's
    auxiliary control channel and its audio channel attached through
    ``attach_client_channel``, TX keyed through the managed authority,
    Opus frames with no decoder — and the toast arrives as a wire
    notification on the BROWSER control connection, not on an unrelated
    session's."""
    from rigplane.runtime.managed_tx_state import ManagedTxOutcome
    from rigplane.testing.timing import await_until
    from rigplane.web.channel_attach import ClientChannelParams
    from rigplane.ws import WS_OP_BINARY, WS_OP_TEXT

    server, managed = controller_station
    # Host independence (as in the codec-negotiation tests): force the
    # no-transcoder branch everywhere, so the drop reason is deterministic
    # on hosts that do ship a native Opus decoder.
    monkeypatch.setattr(
        server_module.AudioHandler,
        "_ensure_tx_transcoder",
        lambda self: False,
    )
    grant = await request(server, "POST", "/api/v1/controller", {"kind": "browser"})
    assert grant.status == 201
    key = grant.payload["controller_key"]
    other_grant = await request(
        server, "POST", "/api/v1/controller", {"kind": "browser"}
    )
    assert other_grant.status == 201
    other_key = other_grant.payload["controller_key"]

    native = server._controller.attach(key, "primary", "controller-e2e-native")
    # The unrelated session needs its own primary before its control attach.
    server._controller.attach(other_key, "primary", "other-e2e-native")

    browser_conn = _CapturingConn()
    other_conn = _CapturingConn()
    server._radio = _SessionLanRadio()

    def _attach(conn, kind, attach_key, role="auxiliary"):
        return asyncio.create_task(
            server.attach_client_channel(
                conn,
                kind,
                ClientChannelParams(controller_key=attach_key, controller_role=role),
                ("127.0.0.1", 1),
                transport="ws",
            )
        )

    tasks = [
        _attach(browser_conn, "control", key),
        _attach(other_conn, "control", other_key),
    ]
    try:
        await await_until(
            lambda: len(server._session_queues) >= 2,
            description="both control channels register their queues",
        )

        with server._controller.bind(native):
            owner = native.tx_owner
            assert owner is not None
            assert await managed.ptt_down(owner) is ManagedTxOutcome.ACCEPTED

        frames: list[tuple[int, bytes]] = [
            (
                WS_OP_TEXT,
                json.dumps({"type": "audio_start", "direction": "tx"}).encode(),
            )
        ]
        frames += [
            (WS_OP_BINARY, _tx_frame(AUDIO_CODEC_OPUS, b"opus"))
            for _ in range(TX_DROP_NOTIFY_AFTER)
        ]
        tasks.append(
            _attach(_ScriptedConn(frames), "audio", key),
        )

        notes = await await_until(
            lambda: browser_conn.notifications("txAudioDropped"),
            description="the browser control connection receives the toast",
        )
        assert notes[0]["level"] == "error"
        assert notes[0]["params"] == {"reason": "dropped_no_transcoder"}
        assert not [m for m in other_conn.sent if m.get("type") == "notification"], (
            "an unrelated session never sees the toast"
        )
        with server._controller.bind(native):
            await managed.ptt_up(owner)
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
    server._controller.revoke()
    await server._controller.settle()
