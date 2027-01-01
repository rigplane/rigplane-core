"""Web adapters for existing scope producer and ordered control contracts."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from rigplane.audio.scope_source import AudioPassband
from rigplane.audio.bus import STAGE_RX_POST_DSP
from rigplane.dsp.tap_registry import TapHandle
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.state_store import StateSnapshot
from rigplane.profiles import RTTY_MODE_NAMES
from .runtime_helpers import primary_receiver_snapshot_ids  # noqa: TID251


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
# MOR-5865: RTTY modes (``RTTY_MODE_NAMES`` in rigplane.profiles). Their tones
# and dial reference come from the profile (``[rtty]``); the sideband they
# demodulate on is not observed, so nothing is mirrored and the frame is
# placed by its audio frequencies alone.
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

    def _if_shift(self, snapshot: StateSnapshot) -> float:
        """The primary receiver's observed native IF shift in Hz, else 0.

        Twin PBT needs no term here: on its measured lattice each edge stays
        inside the filter's own width, so a window holding the whole filter
        holds the narrowed passband too.
        """
        for receiver_id in primary_receiver_snapshot_ids():
            try:
                value = snapshot.field(
                    FieldPath.receiver(receiver_id, "operator_controls", "if_shift")
                ).value
            except KeyError:
                continue
            if type(value) is int:
                return float(value)
        return 0.0

    def facts(self, snapshot: StateSnapshot | None = None) -> AudioPassband:
        """The audio window the FFT is cropped to (MOR-5865, R1).

        The crop is never narrower than what the selected filter can pass.
        It is built from observed facts only — the filter width, the CW
        pitch, the native IF shift — plus a margin
        of an eighth of the filter width on each side. Where a fact is
        missing nothing is guessed: the window is the whole audio range and
        no narrower crop is made. SSB has no low/high cuts in the state, so
        it keeps the whole range; a CW passband sits on the observed pitch
        whatever the side; RTTY is never cropped to its profile's tones
        (documented defaults, not observed settings); the double-sideband
        modes show the whole PCM range.

        ``low_offset_hz``/``high_offset_hz`` place the window relative to the
        dial and ``carrier_offset_hz`` places audio 0 Hz relative to it. A
        side the radio has not observed (plain ``CW``/``CW-R``, every RTTY
        name) is not mirrored: the window is placed by its audio frequencies
        alone.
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
        # (audio Hz of the lowest and the highest bin the window keeps); None
        # is the whole audio range.
        audio: tuple[float, float] | None
        carrier_offset = 0.0
        usable: tuple[float, float] | None = None
        if mode in _CW_MODES:
            pitch = self._cw_pitch(snapshot)
            if pitch is None and mode in _CW_SIDED_MODES:
                raise ValueError("audio FFT requires observed CW pitch")
            if pitch is not None and width is not None:
                # The passband is the pitch plus any observed IF shift, the
                # audio band does not depend on the side; only a named side
                # (CW-L) mirrors the frame's RF placement.
                shift = self._if_shift(snapshot)
                centre = pitch + shift
                carrier_offset = centre if mode == "CW-L" else -centre
                audio = (centre - width * 0.625, centre + width * 0.625)
                usable = (centre - width / 2, centre + width / 2)
            else:
                audio = None
            lower = mode == "CW-L"
        elif mode in RTTY_MODE_NAMES:
            # MOR-5865: nothing is cropped or zoomed to the profile's RTTY
            # tones. They are the manual's documented defaults, not observed
            # settings: an operator may run another mark tone (1275 Hz on an
            # IC-7300), and both of their tones must stay in the data. The
            # documented pair only places the frame (the dial reference).
            lower = False
            carrier_offset = 0.0
            tones = self._rtty_tones()
            if tones is not None:
                mark, tone_shift, dial = tones
                shift = self._if_shift(snapshot)
                dial_tone = mark if dial == "mark" else mark + tone_shift / 2
                carrier_offset = -(dial_tone + shift)
            audio = None
        elif mode in ("USB", "LSB"):
            lower = mode == "LSB"
            audio = None
        else:
            raise ValueError(
                f"audio FFT RF mapping unavailable for mode {mode}: carrier offset is not observed"
            )
        if audio is None:
            audio = (0.0, nyquist)
        low, high = max(audio[0], 0.0), min(audio[1], nyquist)
        sign = -1 if lower else 1
        a, b = sorted((carrier_offset + sign * low, carrier_offset + sign * high))
        return AudioPassband(
            frequency, a, b, "lower" if lower else "upper", carrier_offset, usable
        )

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
        # MOR-5865: the FFT reads mono and its view stays on the PRIMARY
        # receiver, so it names MAIN's channel of the stereo stream.
        self._handle = broadcaster.taps(STAGE_RX_POST_DSP).register(
            "scope-audio-fft", callback, channel="left"
        )
        await broadcaster.ensure_relay()

    async def release(self) -> None:
        broadcaster = self._server._audio_broadcaster
        if self._handle is not None:
            broadcaster.taps(STAGE_RX_POST_DSP).unregister(self._handle)
            self._handle = None
        await broadcaster.release_relay_if_idle()
