"""Tests for the LIVE RX-audio probes on the hardware path (MOR-668).

``audio.rx.rms`` and ``scope.fft.presence`` (AUDIO_PROBE check-kind,
MOR-639/641) previously ran only in CI against ``FakeAudioBackend`` and stayed
MANUAL_REQUIRED on real hardware. These tests prove the LIVE wiring: when the
CLI hardware path captures a real RX-PCM window and threads it into
``execute_hardware_checks`` (or the probe functions directly), the probes run
for real and PASS on a non-silent stream / FAIL on a dead one.

The capture seam goes through the radio-owned :class:`AudioSession`
(``radio.audio_session``) — the SAME codec-negotiated RX path the web server and
bridge use — NOT the Opus-only ``start_audio_rx_pcm`` decoder. Direct IC-7610
LAN audio is PCM-first, so the old Opus decoder rejected every on-wire PCM frame
and captured ZERO frames; this is the bug these tests now pin.

Per CLAUDE.md, audio tests use ``FakeAudioBackend``/real audio primitives — never
one-off mocks. The stand-in radios here drive a real :class:`AudioBus` +
:class:`AudioSession`, feeding scripted on-wire ``AudioPacket`` frames through
the bus's ``start_rx`` callback exactly as a backend would.

MOR-5507: a process without OS microphone permission is handed bit-exact zeros
in place of audio when it captures a local audio device. The caller may declare
that (``rigplane validate --no-microphone-permission``); only a declared AND
local capture that is nothing but zeros turns the two RX-audio probes from FAIL
into SKIP. Every other window keeps its measured verdict.
"""

from __future__ import annotations

import argparse
import asyncio

import pytest

from rigplane.audio.backend import AudioDeviceId, AudioDeviceInfo, FakeAudioBackend
from rigplane.audio.bus import AudioBus
from rigplane.audio.lan_stream import AudioPacket
from rigplane.audio.session import AudioSession
from rigplane.audio.usb_driver import AudioCaptureOpenTimeoutError, UsbAudioDriver
from rigplane.backends.config import YaesuCatBackendConfig
from rigplane.backends.ic7300.serial import Ic7300SerialRadio
from rigplane.cli import _validate
from rigplane.cli._validate import (
    _AUDIO_PROBE_TARGET_FRAMES,
    _capture_rx_audio_probe,
    _RxCaptureNotStarted,
)
from rigplane.core.radio_protocol import AudioCapable
from rigplane.core.types import AudioCodec
from rigplane.testing.timing import VirtualClock
from rigplane.validation.audio_checks import (
    PROBE_FRAME_BYTES,
    PROBE_SAMPLES_PER_FRAME,
    PROBE_TONE_HZ,
    run_rx_rms_check_on_frames,
    run_scope_presence_check_on_frames,
)
from rigplane.validation.hardware import execute_hardware_checks
from rigplane.validation.schema import (
    CapabilityDeclaration,
    CapabilityDeclarationEntry,
    CheckStatus,
    FailureDomain,
    MatrixTemplate,
    OperatorSafetyBlock,
    RadioTarget,
    ValidationLevel,
)

from _audio_pipeline_helpers import sine_pcm16_mono

_TONE = sine_pcm16_mono(PROBE_TONE_HZ, samples=PROBE_SAMPLES_PER_FRAME)
_SILENCE = b"\x00" * PROBE_FRAME_BYTES
# One LSB tick in an otherwise zero frame (MOR-5507): non-zero, yet its RMS is
# far below LIVE_RX_RMS_MIN. A quiet band still carries noise, never bit-exact
# zeros, so a window of this must keep failing however the run was declared.
_QUIET = b"\x01\x00" + b"\x00" * (PROBE_FRAME_BYTES - 2)
_ZERO_WINDOW = [_SILENCE] * 8


def _ulaw_encode_pcm16(pcm: bytes) -> bytes:
    """Reference μ-law encoder (G.711) for the codec-decode test.

    Inverse of ``rigplane.audio._codecs.decode_ulaw_to_pcm16`` so the probe's
    codec-correct decode reproduces the original PCM tone byte-for-byte.
    """
    out = bytearray()
    bias = 0x84
    for offset in range(0, len(pcm), 2):
        sample = int.from_bytes(pcm[offset : offset + 2], "little", signed=True)
        sign = 0x80 if sample < 0 else 0x00
        if sample < 0:
            sample = -sample
        if sample > 32635:
            sample = 32635
        sample += bias
        exponent = 7
        mask = 0x4000
        while exponent > 0 and not (sample & mask):
            exponent -= 1
            mask >>= 1
        mantissa = (sample >> (exponent + 3)) & 0x0F
        out.append(~(sign | (exponent << 4) | mantissa) & 0xFF)
    return bytes(out)


# ---------------------------------------------------------------------------
# Live-shaped radios driving a real AudioBus + AudioSession (no one-off mocks)
# ---------------------------------------------------------------------------


class _SessionProbeRadio:
    """AudioCapable stand-in that delivers scripted on-wire RX frames.

    Drives a real :class:`AudioBus`/:class:`AudioSession`: ``subscribe_rx``
    arms RX via the bus, which calls this radio's ``start_rx(callback)``; the
    radio then feeds the scripted :class:`AudioPacket` frames through that
    callback — exactly the codec-negotiated path the web relay uses. The
    Opus-only ``start_audio_rx_pcm`` is present (protocol satisfaction) but
    raises to PROVE the probe no longer uses it; the TX surface raises to prove
    the probe is RX-only.
    """

    audio_sample_rate = 48000

    def __init__(
        self,
        frames: list[bytes | None],
        *,
        codec: AudioCodec = AudioCodec.PCM_1CH_16BIT,
        fail_start: bool = False,
    ) -> None:
        self._frames = frames
        self.audio_codec = codec
        self._fail_start = fail_start
        self.rx_started = False
        self.rx_stopped = False
        self._callback = None
        self.audio_bus = AudioBus(self)
        self.audio_session = AudioSession(self, bus=self.audio_bus)

    async def __aenter__(self) -> _SessionProbeRadio:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def start_rx(self, callback) -> None:
        if self._fail_start:
            raise OSError("audio port unavailable")
        self.rx_started = True
        self._callback = callback
        for frame in self._frames:
            packet = None if frame is None else AudioPacket(0x0001, 0, frame)
            callback(packet)

    async def stop_rx(self) -> None:
        self.rx_stopped = True
        self._callback = None

    # Opus-only RX decoder — MUST NOT be used by the session-routed probe.
    async def start_audio_rx_pcm(self, *a, **k):  # pragma: no cover
        raise AssertionError(
            "probe must use the codec-negotiated AudioSession path, "
            "not the Opus-only start_audio_rx_pcm"
        )

    async def stop_audio_rx_pcm(self):  # pragma: no cover
        raise AssertionError("Opus-only stop_audio_rx_pcm must not be used")

    async def start_audio_rx_opus(self, *a, **k):  # pragma: no cover
        raise AssertionError("opus RX not used by the probe")

    async def stop_audio_rx_opus(self):  # pragma: no cover
        raise AssertionError("opus RX not used by the probe")

    async def push_audio_tx_opus(self, *a, **k):  # pragma: no cover
        raise AssertionError("TX must not be touched by the RX probe")

    async def start_audio_tx_pcm(self, *a, **k):  # pragma: no cover
        raise AssertionError("TX must not be touched by the RX probe")

    async def push_audio_tx_pcm(self, *a, **k):  # pragma: no cover
        raise AssertionError("TX must not be touched by the RX probe")

    async def stop_audio_tx_pcm(self):  # pragma: no cover
        raise AssertionError("TX must not be touched by the RX probe")

    async def start_audio_tx_opus(self):  # pragma: no cover
        raise AssertionError("TX must not be touched by the RX probe")

    async def stop_audio_tx_opus(self):  # pragma: no cover
        raise AssertionError("TX must not be touched by the RX probe")

    async def get_audio_stats(self):  # pragma: no cover
        return {}


class _SlowOpenProbeRadio(_SessionProbeRadio):
    """A radio whose RX leg takes a while to open; frames follow the open."""

    def __init__(self, frames: list[bytes | None], *, open_seconds: float) -> None:
        super().__init__(frames)
        self._open_seconds = open_seconds

    async def start_rx(self, callback) -> None:
        await asyncio.sleep(self._open_seconds)
        self.rx_started = True
        self._callback = callback
        loop = asyncio.get_running_loop()
        for index, frame in enumerate(self._frames):
            packet = None if frame is None else AudioPacket(0x0001, index, frame)
            loop.call_later(0.02 * (index + 1), callback, packet)


class _OpenTimeoutProbeRadio(_SessionProbeRadio):
    """A radio whose sound device does not open within the driver's limit."""

    async def start_rx(self, callback) -> None:
        raise AudioCaptureOpenTimeoutError("capture open did not finish")


def _usb_codec_device() -> FakeAudioBackend:
    """A fake backend holding one USB audio codec device."""
    return FakeAudioBackend(
        [
            AudioDeviceInfo(
                id=AudioDeviceId(1),
                name="USB Audio CODEC",
                input_channels=1,
                output_channels=1,
            )
        ]
    )


class _UsbCaptureProbeRadio(_SessionProbeRadio):
    """The scripted radio, with RX audio captured from a local USB device.

    Holds a real :class:`UsbAudioDriver` (over ``FakeAudioBackend``) in the
    ``_audio_driver`` slot the Yaesu CAT backend uses, so the radio-owned
    :class:`AudioSession` reports a local capture exactly as the FTX-1 does on
    the bench (MOR-5507). The scripted frames stand for what that capture
    delivered; the driver itself is never started.
    """

    def __init__(self, frames: list[bytes | None]) -> None:
        super().__init__(frames)
        self._audio_driver = UsbAudioDriver(backend=_usb_codec_device())


class _NoSessionRadio:
    """AudioCapable-shaped but with no ``audio_session`` → MANUAL fallback.

    Mirrors a not-yet-migrated/bare backend: the probe must degrade to
    MANUAL_REQUIRED (return None) rather than crash or touch the Opus API.
    """

    audio_session = None
    audio_codec = AudioCodec.PCM_1CH_16BIT
    audio_sample_rate = 48000

    def __init__(self) -> None:
        self.audio_bus = AudioBus(self)

    async def start_audio_rx_pcm(self, *a, **k):  # pragma: no cover
        raise AssertionError("Opus-only start_audio_rx_pcm must not be used")

    async def stop_audio_rx_pcm(self):  # pragma: no cover
        raise AssertionError

    async def start_audio_rx_opus(self, *a, **k):  # pragma: no cover
        raise AssertionError

    async def stop_audio_rx_opus(self):  # pragma: no cover
        raise AssertionError

    async def push_audio_tx_opus(self, *a, **k):  # pragma: no cover
        raise AssertionError

    async def start_audio_tx_pcm(self, *a, **k):  # pragma: no cover
        raise AssertionError

    async def push_audio_tx_pcm(self, *a, **k):  # pragma: no cover
        raise AssertionError

    async def stop_audio_tx_pcm(self):  # pragma: no cover
        raise AssertionError

    async def start_audio_tx_opus(self):  # pragma: no cover
        raise AssertionError

    async def stop_audio_tx_opus(self):  # pragma: no cover
        raise AssertionError

    async def get_audio_stats(self):  # pragma: no cover
        return {}


class _NoAudioRadio:
    """A radio with no audio surface — not AudioCapable."""


class _FakeCivLink:
    """Minimal serial CI-V link double so ``Ic7300SerialRadio`` constructs."""

    def __init__(self) -> None:
        self.connected = False
        self.ready = False
        self.healthy = False

    async def connect(self) -> None:
        self.connected = self.ready = self.healthy = True

    async def disconnect(self) -> None:
        self.connected = self.ready = self.healthy = False

    async def send(self, frame: bytes) -> None:
        _ = frame


def _probe_template() -> MatrixTemplate:
    """Template carrying the two live probes as MANUAL_REQUIRED (hardware default)."""
    return MatrixTemplate(
        radio=RadioTarget(model="IC-7610", profile_id="ic7610"),
        entries=[
            CapabilityDeclarationEntry(
                check_id="audio.rx.rms",
                capability="audio",
                level=ValidationLevel.COMPATIBILITY_SURFACES,
                declaration=CapabilityDeclaration.MANUAL_REQUIRED,
                summary="rx rms",
            ),
            CapabilityDeclarationEntry(
                check_id="scope.fft.presence",
                capability="scope",
                level=ValidationLevel.COMPATIBILITY_SURFACES,
                declaration=CapabilityDeclaration.MANUAL_REQUIRED,
                summary="scope presence",
            ),
        ],
    )


def _flatten(levels):
    return {check.check_id: check for level in levels for check in level.checks}


def _safety() -> OperatorSafetyBlock:
    return OperatorSafetyBlock(tx_allowed=False, tuner_allowed=False)


# ---------------------------------------------------------------------------
# Capture helper (the live AudioSession RX seam)
# ---------------------------------------------------------------------------


async def test_capture_returns_none_for_non_audio_radio() -> None:
    """A non-AudioCapable radio yields None (no session opened, no hang)."""
    radio = _NoAudioRadio()
    assert not isinstance(radio, AudioCapable)
    assert await _capture_rx_audio_probe(radio) is None


async def test_capture_returns_none_without_audio_session() -> None:
    """An AudioCapable radio with no session → MANUAL fallback (None), no crash."""
    radio = _NoSessionRadio()
    assert isinstance(radio, AudioCapable)
    assert await _capture_rx_audio_probe(radio) is None


async def test_capture_collects_frames_via_session_and_tears_down() -> None:
    # Deliver exactly the target count so the capture returns once the window
    # fills (no reliance on the wall-clock ceiling).
    window = [_TONE] * _AUDIO_PROBE_TARGET_FRAMES
    radio = _SessionProbeRadio(window)
    captured = await asyncio.wait_for(_capture_rx_audio_probe(radio), timeout=5.0)
    assert captured == window
    # RX was armed through the session/bus and torn down (subscription released
    # → bus drops the last subscriber → radio.stop_rx).
    assert radio.rx_started
    assert radio.rx_stopped
    assert radio.audio_session.rx_demand == 0


async def test_capture_decodes_ulaw_to_pcm_via_negotiated_codec() -> None:
    """Codec-correct decode: a μ-law on-wire frame is expanded to PCM16.

    Proves the probe honours ``radio.audio_codec`` (the negotiated path) rather
    than treating every payload as raw PCM. The decoded frame round-trips back
    to the original tone within μ-law quantisation tolerance, and crucially is
    NON-silent so the downstream RMS check would PASS.
    """
    ulaw_frame = _ulaw_encode_pcm16(_TONE)
    radio = _SessionProbeRadio([ulaw_frame], codec=AudioCodec.ULAW_1CH)
    captured = await asyncio.wait_for(_capture_rx_audio_probe(radio), timeout=5.0)
    assert len(captured) == 1
    decoded = captured[0]
    assert decoded is not None
    # μ-law decode yields s16le PCM the same length as the tone (2 bytes/sample).
    assert len(decoded) == len(_TONE)
    # Non-silent: the decoded window must carry energy (RMS check would PASS).
    result = await run_rx_rms_check_on_frames(captured)
    assert result.status is CheckStatus.PASS


async def test_capture_start_failure_is_named_and_leaves_no_demand() -> None:
    """An RX leg that does not start is reported as that, not as silence."""
    radio = _SessionProbeRadio([_TONE], fail_start=True)
    with pytest.raises(_RxCaptureNotStarted) as failure:
        await _capture_rx_audio_probe(radio)
    assert failure.value.reason == "other"
    # subscribe_rx unwinds the failed RX arm itself: no leaked session demand.
    assert radio.audio_session.rx_demand == 0


@pytest.mark.timeout(10)
async def test_capture_window_starts_after_a_slow_device_open(
    virtual_clock: VirtualClock,
) -> None:
    """Opening may outlast the window; the window is not spent on it (MOR-6423)."""
    window = [_TONE] * _AUDIO_PROBE_TARGET_FRAMES
    radio = _SlowOpenProbeRadio(window, open_seconds=3.4)
    capture = asyncio.create_task(_capture_rx_audio_probe(radio))
    await virtual_clock.elapse(3.4 + 1.0)
    assert await capture == window
    assert radio.audio_session.rx_demand == 0


@pytest.mark.parametrize("codec", [AudioCodec.PCM_1CH_8BIT, AudioCodec.PCM_2CH_8BIT])
async def test_live_probe_does_not_measure_unmapped_pcm8_as_pcm16(codec) -> None:
    # The production PCM ingress has no s16le mapping for these codecs (see
    # test_pcm_ingress_decode). Raw carrier energy is not decoded PCM proof.
    radio = _SessionProbeRadio(
        [b"\x80" * 960] * _AUDIO_PROBE_TARGET_FRAMES, codec=codec
    )
    captured = await _capture_rx_audio_probe(radio)
    result = await run_rx_rms_check_on_frames(captured)
    assert result.status is CheckStatus.FAIL
    assert radio.audio_session.rx_demand == 0


async def test_live_probe_does_not_measure_unknown_codec_bytes_as_pcm16() -> None:
    # Literal unrecognized wire format; apparent energy in its bytes must not
    # count as decoded audio. No decoder, PortAudio, radio or device is opened.
    radio = _SessionProbeRadio(
        [b"\x10\x20" * 960] * _AUDIO_PROBE_TARGET_FRAMES, codec=0x7F
    )
    captured = await _capture_rx_audio_probe(radio)
    result = await run_rx_rms_check_on_frames(captured)
    assert result.status is CheckStatus.FAIL
    assert radio.audio_session.rx_demand == 0


async def test_capture_does_not_block_on_short_stream() -> None:
    """Fewer frames than the target must not hang — capture returns promptly."""
    radio = _SessionProbeRadio([_TONE, _TONE])
    captured = await asyncio.wait_for(_capture_rx_audio_probe(radio), timeout=10.0)
    assert captured == [_TONE, _TONE]
    assert radio.rx_stopped


# ---------------------------------------------------------------------------
# Pure measurement on captured frames
# ---------------------------------------------------------------------------


async def test_rx_rms_on_frames_passes_for_non_silent() -> None:
    result = await run_rx_rms_check_on_frames([_TONE, _TONE, _TONE])
    assert result.status is CheckStatus.PASS
    assert result.evidence["live"] is True
    assert float(result.evidence["rms"]) > 0.0


async def test_rx_rms_on_frames_fails_for_silence() -> None:
    result = await run_rx_rms_check_on_frames([_SILENCE, _SILENCE])
    assert result.status is CheckStatus.FAIL
    assert result.evidence["live"] is True
    assert result.error is not None
    # MOR-5507: without the caller's declaration exact zeros are never skipped.
    assert "reason" not in result.evidence


async def test_rx_rms_on_frames_fails_for_empty_window() -> None:
    result = await run_rx_rms_check_on_frames([])
    assert result.status is CheckStatus.FAIL


async def test_rx_rms_on_frames_drops_gap_placeholders() -> None:
    result = await run_rx_rms_check_on_frames([None, _TONE, None, _TONE])
    assert result.status is CheckStatus.PASS
    assert result.evidence["gap_frames"] == 2


async def test_scope_presence_on_frames_passes_for_tone() -> None:
    # A strong in-band tone across several frames must register spectral presence.
    result = await run_scope_presence_check_on_frames([_TONE] * 8)
    # SKIP only when numpy is unavailable; otherwise it must PASS on a real tone.
    if result.status is CheckStatus.SKIP:
        pytest.skip("numpy FFT dependency unavailable")
    assert result.status is CheckStatus.PASS
    assert result.evidence["live"] is True


async def test_scope_presence_on_frames_fails_for_silence() -> None:
    result = await run_scope_presence_check_on_frames([_SILENCE] * 8)
    if result.status is CheckStatus.SKIP:
        pytest.skip("numpy FFT dependency unavailable")
    assert result.status is CheckStatus.FAIL


# ---------------------------------------------------------------------------
# End-to-end seam through execute_hardware_checks
# ---------------------------------------------------------------------------


async def test_execute_runs_live_probes_when_frames_supplied() -> None:
    radio = _SessionProbeRadio([])  # radio object unused by the live probe path
    levels = await execute_hardware_checks(
        radio,
        _probe_template(),
        _safety(),
        allow_writes=True,
        audio_probe_frames=[_TONE] * 8,
    )
    checks = _flatten(levels)
    assert checks["audio.rx.rms"].status is CheckStatus.PASS
    scope_status = checks["scope.fft.presence"].status
    assert scope_status in {CheckStatus.PASS, CheckStatus.SKIP}


async def test_execute_fails_live_rms_on_silent_stream() -> None:
    radio = _SessionProbeRadio([])
    levels = await execute_hardware_checks(
        radio,
        _probe_template(),
        _safety(),
        allow_writes=True,
        audio_probe_frames=[_SILENCE] * 8,
    )
    checks = _flatten(levels)
    assert checks["audio.rx.rms"].status is CheckStatus.FAIL


async def test_execute_leaves_probes_manual_without_frames() -> None:
    """No captured window (non-hardware/non-AudioCapable) → unchanged behaviour."""
    radio = _SessionProbeRadio([])
    levels = await execute_hardware_checks(
        radio,
        _probe_template(),
        _safety(),
        allow_writes=True,
        audio_probe_frames=None,
    )
    checks = _flatten(levels)
    assert checks["audio.rx.rms"].status is CheckStatus.MANUAL_REQUIRED
    assert checks["scope.fft.presence"].status is CheckStatus.MANUAL_REQUIRED


# ---------------------------------------------------------------------------
# MOR-5507 — a declared local capture of nothing but digital zeros is SKIP
# ---------------------------------------------------------------------------


def _reason(check: object) -> str:
    return str(getattr(check, "evidence").get("reason", ""))


async def test_rx_rms_skips_a_zero_window_from_an_unpermitted_local_capture() -> None:
    result = await run_rx_rms_check_on_frames(
        _ZERO_WINDOW, unpermitted_local_capture=True
    )
    assert result.status is CheckStatus.SKIP
    assert result.failure_domain is None
    assert result.error is None
    assert "digital zeros" in _reason(result)
    assert "microphone permission" in _reason(result)
    # The window is reported as it was measured; nothing was invented.
    assert result.evidence["rms"] == 0.0
    assert result.evidence["frames_received"] == len(_ZERO_WINDOW)


@pytest.mark.parametrize(
    "frames",
    [
        pytest.param([], id="no-frames"),
        pytest.param([None, None], id="gap-placeholders-only"),
        pytest.param([b""], id="empty-frame"),
        pytest.param([_QUIET] * 8, id="quiet-but-non-zero"),
        pytest.param([_SILENCE] * 7 + [_QUIET], id="one-non-zero-frame"),
        pytest.param([None, _SILENCE], id="gap-next-to-zeros"),
        pytest.param([b"", _SILENCE], id="empty-frame-next-to-zeros"),
    ],
)
async def test_rx_rms_declared_capture_still_fails_on_anything_but_pure_zeros(
    frames: list[bytes | None],
) -> None:
    """Only a window of non-empty zero frames, and nothing else, is skipped."""
    result = await run_rx_rms_check_on_frames(frames, unpermitted_local_capture=True)
    assert result.status is CheckStatus.FAIL
    assert "reason" not in result.evidence
    assert result.failure_domain is FailureDomain.AUDIO


async def test_rx_rms_declared_capture_still_measures_a_real_signal() -> None:
    result = await run_rx_rms_check_on_frames(
        [_TONE] * 8, unpermitted_local_capture=True
    )
    assert result.status is CheckStatus.PASS
    assert "reason" not in result.evidence


async def test_scope_presence_skips_the_same_zero_window() -> None:
    result = await run_scope_presence_check_on_frames(
        _ZERO_WINDOW, unpermitted_local_capture=True
    )
    # Decided before the FFT scope is built, so this holds without numpy too.
    assert result.status is CheckStatus.SKIP
    assert result.failure_domain is None
    assert "microphone permission" in _reason(result)
    # The zeros were never fed to the scope.
    assert "signal_peak" not in result.evidence


@pytest.mark.parametrize(
    "frames",
    [
        pytest.param([], id="no-frames"),
        pytest.param([None, None], id="gap-placeholders-only"),
    ],
)
async def test_scope_presence_declared_capture_still_fails_without_frames(
    frames: list[bytes | None],
) -> None:
    result = await run_scope_presence_check_on_frames(
        frames, unpermitted_local_capture=True
    )
    if result.status is CheckStatus.SKIP:
        pytest.skip("numpy FFT dependency unavailable")
    assert result.status is CheckStatus.FAIL
    assert "reason" not in result.evidence


async def test_scope_presence_declared_capture_still_measures_a_real_signal() -> None:
    result = await run_scope_presence_check_on_frames(
        [_TONE] * 8, unpermitted_local_capture=True
    )
    if result.status is CheckStatus.SKIP:
        pytest.skip("numpy FFT dependency unavailable")
    assert result.status is CheckStatus.PASS


async def test_execute_skips_both_live_probes_on_a_declared_zero_capture() -> None:
    """Both probes read the same window, so both say the same thing about it."""
    radio = _SessionProbeRadio([])
    levels = await execute_hardware_checks(
        radio,
        _probe_template(),
        _safety(),
        allow_writes=True,
        audio_probe_frames=list(_ZERO_WINDOW),
        unpermitted_local_capture=True,
    )
    checks = _flatten(levels)
    assert {check_id: check.status for check_id, check in checks.items()} == {
        "audio.rx.rms": CheckStatus.SKIP,
        "scope.fft.presence": CheckStatus.SKIP,
    }
    for check in checks.values():
        assert "microphone permission" in _reason(check)


def test_session_sees_a_local_capture_only_behind_a_usb_driver() -> None:
    # The LAN-shaped stand-in has no USB driver behind its audio.
    assert _SessionProbeRadio([]).audio_session.rx_local_device is False
    assert _UsbCaptureProbeRadio([]).audio_session.rx_local_device is True


def test_session_sees_a_local_capture_on_the_icom_serial_slot_too() -> None:
    """Not a Yaesu-only fact: the Icom serial backends hold their USB driver
    at ``_serial_audio_driver`` instead of ``_audio_driver`` (MOR-5507).

    The lookup is the one ``rx_silent`` already uses, so a rename of that slot
    or of ``rx_silent`` on the driver fails here and in the MOR-2792 tests.
    """
    radio = Ic7300SerialRadio(
        device="/dev/ttyUSB-fake",
        civ_link=_FakeCivLink(),
        audio_driver=UsbAudioDriver(backend=_usb_codec_device()),
    )
    assert AudioSession(radio).rx_local_device is True


# ---------------------------------------------------------------------------
# The CLI path: the declaration meets the origin of the capture
# ---------------------------------------------------------------------------


def _hardware_args(**overrides: object) -> argparse.Namespace:
    """Namespace with the defaults of a read-only native hardware run."""
    ns = argparse.Namespace(
        provider="native",
        read_only=True,
        timeout=5.0,
        compare=None,
        no_microphone_permission=False,
    )
    for key, value in overrides.items():
        setattr(ns, key, value)
    return ns


def test_validate_declares_a_missing_microphone_permission_only_on_request() -> None:
    parser = argparse.ArgumentParser()
    _validate.add_subparser(parser.add_subparsers(dest="command"))
    bare = parser.parse_args(["validate", "--template", "x.json"])
    assert bare.no_microphone_permission is False
    declared = parser.parse_args(
        ["validate", "--template", "x.json", "--no-microphone-permission"]
    )
    assert declared.no_microphone_permission is True


async def _hardware_checks_on(
    monkeypatch: pytest.MonkeyPatch,
    radio: _SessionProbeRadio,
    **overrides: object,
) -> dict:
    """Run the CLI hardware path on ``radio`` and return its checks by id."""
    config = YaesuCatBackendConfig(device="/dev/ttyUSB-fake", model="FTX-1")

    async def fake_build_backend_config(_args: object) -> YaesuCatBackendConfig:
        return config

    monkeypatch.setattr("rigplane.cli._build_backend_config", fake_build_backend_config)
    monkeypatch.setattr("rigplane.backends.factory.create_radio", lambda _cfg: radio)

    exit_code, artifact = await _validate._run_hardware(
        _hardware_args(**overrides), _probe_template(), _safety()
    )

    assert exit_code == 0
    return _flatten(artifact.levels)


@pytest.mark.parametrize(
    ("declared", "local_capture", "expected"),
    [
        pytest.param(True, True, CheckStatus.SKIP, id="declared-local"),
        pytest.param(False, True, CheckStatus.FAIL, id="undeclared-local"),
        pytest.param(True, False, CheckStatus.FAIL, id="declared-lan"),
    ],
)
async def test_run_hardware_skips_a_zero_capture_only_when_declared_and_local(
    monkeypatch: pytest.MonkeyPatch,
    declared: bool,
    local_capture: bool,
    expected: CheckStatus,
) -> None:
    """The CLI combines the declaration with where the capture came from.

    The bench FTX-1 (``yaesu-cat`` over USB) captures RX audio from a local USB
    device. The LAN-shaped stand-in stands for a radio whose audio arrives over
    the network, where a window of zeros is a real finding whatever was declared.
    """
    radio_cls = _UsbCaptureProbeRadio if local_capture else _SessionProbeRadio
    radio = radio_cls([_SILENCE] * _AUDIO_PROBE_TARGET_FRAMES)

    checks = await _hardware_checks_on(
        monkeypatch, radio, no_microphone_permission=declared
    )
    rms = checks["audio.rx.rms"]
    assert rms.status is expected
    if expected is CheckStatus.SKIP:
        assert "microphone permission" in _reason(rms)
        assert checks["scope.fft.presence"].status is CheckStatus.SKIP
    else:
        assert "reason" not in rms.evidence
        assert rms.error is not None
    # The capture was released on every path.
    assert radio.audio_session.rx_demand == 0


async def test_run_hardware_says_the_device_did_not_open_in_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither probe calls a device that never opened "silent" (MOR-6423)."""
    radio = _OpenTimeoutProbeRadio([])

    checks = await _hardware_checks_on(monkeypatch, radio)

    for check_id in ("audio.rx.rms", "scope.fft.presence"):
        check = checks[check_id]
        assert check.status is CheckStatus.FAIL
        assert check.evidence["capture_start_failure"] == "open_timeout"
        assert check.error is not None
        assert "did not open in time" in check.error
        assert "silent" not in check.error
    assert radio.audio_session.rx_demand == 0


async def test_an_empty_window_that_did_start_is_reported_as_silent() -> None:
    result = await run_rx_rms_check_on_frames([])
    assert result.status is CheckStatus.FAIL
    assert result.error is not None
    assert "capture started" in result.error
    assert "did not open" not in result.error
    assert "capture_start_failure" not in result.evidence
