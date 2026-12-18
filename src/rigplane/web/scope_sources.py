"""Web adapters for existing scope producer and ordered control contracts."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from rigplane.audio.scope_source import AudioPassband
from rigplane.audio.bus import STAGE_RX_POST_DSP
from rigplane.dsp.tap_registry import TapHandle
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.state_store import StateSnapshot


if TYPE_CHECKING:
    from .server import WebServer  # noqa: TID251

_AUDIO_MODE_ALIASES = {
    "DATA-U": "USB",
    "DATA-L": "LSB",
    "AM-N": "AM",
    "FM-N": "FM",
    "DATA-FM": "FM",
    "DATA-FM-N": "FM",
}
_CW_SIDED_MODES = frozenset({"CW-U", "CW-L"})
_CW_MODES = _CW_SIDED_MODES | frozenset({"CW", "CW-R"})
# MOR-5865: RTTY modes. Their tones and dial reference come from the profile
# (``[rtty]``); the sideband they demodulate on is not observed, so nothing is
# mirrored and the frame is placed by its audio frequencies alone.
_RTTY_MODES = frozenset({"RTTY", "RTTY-R", "RTTY-L", "RTTY-U"})
# Double-sideband modes: the audio range is the whole PCM range. An IF width
# is never an audio range (MOR-5865, R5); the state carries no RX audio cuts.
_SYMMETRIC_AUDIO_MODES = frozenset({"AM", "FM", "WFM", "DV"})


class WebScopePcmTap:
    def __init__(self, server: WebServer, *, sample_rate: int | None = None) -> None:
        if sample_rate is not None and (
            type(sample_rate) is not int or sample_rate <= 0
        ):
            raise ValueError("sample rate must be a positive integer")
        self._server = server
        self._sample_rate = sample_rate
        self._handle: TapHandle | None = None

    @staticmethod
    def _cw_pitch(snapshot: StateSnapshot) -> int | None:
        """The observed CW pitch, or `None` while it is missing or unreadable."""
        try:
            pitch = snapshot.field(
                FieldPath.global_("operator_controls", "cw_pitch")
            ).value
        except KeyError:
            return None
        return pitch if type(pitch) is int and pitch > 0 else None

    def _rtty_tones(self) -> tuple[int, int, str] | None:
        """The profile's documented ``(mark_hz, shift_hz, dial)``, or `None`."""
        try:
            profile = self._server._resolve_profile_if_identified()
        except ValueError:
            return None
        return profile.rtty_tones if profile is not None else None

    def facts(self, snapshot: StateSnapshot | None = None) -> AudioPassband:
        """The audio window the FFT is cropped to (MOR-5865, R1).

        The crop is never narrower than what the selected filter can pass:
        the outline built from observed facts plus a margin of a eighth of
        the filter width on each side. A fact that is not observed gives the
        whole audio range and no narrower crop, so no real tone is lost:
        SSB keeps the established default window around the observed width
        (its low/high cuts are not in the state), CW sits on the observed
        pitch, RTTY holds both documented tones whatever the filter width,
        and the double-sideband modes show the whole PCM range.
        """
        if snapshot is None:
            snapshot = self._server.command_state_store.snapshot()
        read = self._server._active_primary_freq_mode_value
        frequency = read(snapshot, "freq_hz")
        observed_width = read(snapshot, "filter_width")
        mode = read(snapshot, "mode")
        if type(frequency) is not int or frequency <= 0 or not isinstance(mode, str):
            raise ValueError("audio FFT requires observed frequency and mode")
        profile_mode = mode.upper().replace("_", "-")
        mode = _AUDIO_MODE_ALIASES.get(profile_mode, profile_mode)
        width: float | None = (
            observed_width
            if type(observed_width) is int and observed_width > 0
            else None
        )
        if self._sample_rate is None:
            raise ValueError("audio FFT requires a PCM sample rate")
        nyquist = self._sample_rate / 2
        if mode in _SYMMETRIC_AUDIO_MODES:
            return AudioPassband(frequency, -nyquist, nyquist, "both")
        # (audio Hz of the lowest and the highest bin the window keeps)
        audio: tuple[float, float] | None
        carrier_offset = 0.0
        if mode in _CW_MODES:
            pitch = self._cw_pitch(snapshot)
            if pitch is None and mode in _CW_SIDED_MODES:
                raise ValueError("audio FFT requires observed CW pitch")
            if pitch is not None and width is not None:
                # Polarity is not observed for the plain CW modes, and the
                # audio band around the pitch does not depend on it; only
                # the frame's RF placement follows the named side (CW-L).
                carrier_offset = pitch if mode == "CW-L" else -pitch
                audio = (pitch - width / 2 - width / 8, pitch + width / 2 + width / 8)
            else:
                audio = None
            lower = mode == "CW-L"
        elif mode in _RTTY_MODES:
            tones = self._rtty_tones()
            if tones is None:
                audio = None
            else:
                mark, shift, dial = tones
                space = mark + shift
                centre = (mark + space) / 2
                # Both tones, and the whole filter wherever it is centred on
                # them, plus the margin: a 250 Hz filter keeps 2125 and 2295.
                half = max(shift / 2, width / 2 if width is not None else 0.0)
                half += width / 8 if width is not None else shift / 4
                carrier_offset = -mark if dial == "mark" else -centre
                audio = (centre - half, centre + half)
            lower = False
        elif mode in ("USB", "LSB"):
            lower = mode == "LSB"
            audio = (-width / 8, width * 1.125) if width is not None else None
        else:
            raise ValueError(
                f"audio FFT RF mapping unavailable for mode {mode}: carrier offset is not observed"
            )
        if audio is None:
            audio = (0.0, nyquist)
        low, high = max(audio[0], 0.0), min(audio[1], nyquist)
        sign = -1 if lower else 1
        a, b = sorted((carrier_offset + sign * low, carrier_offset + sign * high))
        return AudioPassband(frequency, a, b, "lower" if lower else "upper")

    def uses_default_width(self, snapshot: StateSnapshot) -> bool:
        width = self._server._active_primary_freq_mode_value(snapshot, "filter_width")
        if type(width) is int and width > 0:
            return False
        try:
            self.facts(snapshot)
        except ValueError:
            return False
        return True

    async def acquire(self, callback: Callable[[bytes], None]) -> None:
        self.facts()
        broadcaster = self._server._audio_broadcaster
        self._handle = broadcaster.taps(STAGE_RX_POST_DSP).register(
            "scope-audio-fft", callback
        )
        await broadcaster.ensure_relay()

    async def release(self) -> None:
        broadcaster = self._server._audio_broadcaster
        if self._handle is not None:
            broadcaster.taps(STAGE_RX_POST_DSP).unregister(self._handle)
            self._handle = None
        await broadcaster.release_relay_if_idle()
