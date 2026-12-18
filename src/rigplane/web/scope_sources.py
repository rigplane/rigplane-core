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
_LEGACY_SYMMETRIC_MODES = frozenset({"CW", "CW-R", "RTTY", "RTTY-R", "DV"})
_SYMMETRIC_AUDIO_MODES = _LEGACY_SYMMETRIC_MODES | {"AM", "FM", "WFM"}
# CW names whose passband sits at the CW pitch, an audio band of
# pitch ± BW/2 around the dial. `CW-U`/`CW-L` name their side and cannot be
# mapped without the observed pitch. The plain pair (MOR-5865) uses an
# observed pitch the same way and keeps the legacy crop without one, so a
# radio that cannot report its pitch never loses its scope.
_SIDED_CW_MODES = frozenset({"CW-U", "CW-L"})
_PLAIN_CW_MODES = frozenset({"CW", "CW-R"})
_REVERSE_CW_MODES = frozenset({"CW-L", "CW-R"})
# MOR-5865: RTTY modes whose two tones the profile documents (``[rtty]``).
# A normal side (RTTY, RTTY-L) demodulates mark at ``mark_hz`` of audio above
# the dial; a reverse side (RTTY-R, RTTY-U) mirrors it. Without the tones the
# legacy dial-centred symmetric crop stays and no tone is assumed.
_RTTY_MODES = frozenset({"RTTY", "RTTY-R", "RTTY-L", "RTTY-U"})
_REVERSE_RTTY_MODES = frozenset({"RTTY-R", "RTTY-U"})


class WebScopePcmTap:
    def __init__(self, server: WebServer, *, sample_rate: int | None = None) -> None:
        if sample_rate is not None and (
            type(sample_rate) is not int or sample_rate <= 0
        ):
            raise ValueError("sample rate must be a positive integer")
        self._server = server
        self._sample_rate = sample_rate
        self._handle: TapHandle | None = None

    def _profile_width(
        self, snapshot: StateSnapshot, mode: str, *, use_mode_limit: bool
    ) -> int | None:
        try:
            profile = self._server._resolve_profile_if_identified()
        except ValueError:
            return None
        if profile is None:
            return None
        read = self._server._active_primary_freq_mode_value
        data = read(snapshot, "data_mode")
        data_mode = data if type(data) is int else 0
        if use_mode_limit:
            rule = profile.resolve_filter_rule(mode, data_mode=data_mode)
            limit: int | None = rule.max_hz if rule is not None else None
            return limit
        slot = read(snapshot, "filter_num")
        default: int | None = profile.declared_filter_width(
            mode,
            slot if type(slot) is int else None,
            data_mode=data_mode,
            allow_mode_default=True,
        )
        return default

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

    def _rtty_tones(self) -> tuple[int, int] | None:
        """The profile's documented ``(mark_hz, shift_hz)``, or `None`."""
        try:
            profile = self._server._resolve_profile_if_identified()
        except ValueError:
            return None
        return profile.rtty_tones if profile is not None else None

    def facts(self, snapshot: StateSnapshot | None = None) -> AudioPassband:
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
        cw_mode = mode in _SIDED_CW_MODES or mode in _PLAIN_CW_MODES
        pitch = self._cw_pitch(snapshot) if cw_mode else None
        if cw_mode and pitch is None and mode in _SIDED_CW_MODES:
            raise ValueError("audio FFT requires observed CW pitch")
        tones = self._rtty_tones() if mode in _RTTY_MODES else None
        # An anchored passband (CW at its pitch, RTTY on its tones) crops the
        # observed audio width directly, like SSB; the legacy mirrored crop
        # of an unanchored one cannot.
        anchored = pitch is not None or tones is not None
        width: float | None = (
            observed_width
            if type(observed_width) is int and observed_width > 0
            else None
        )
        if width is None or (mode in _LEGACY_SYMMETRIC_MODES and not anchored):
            # For the legacy mirrored mapping, an IF width cannot crop
            # the observed audio safely until its carrier offset is known.
            width = self._profile_width(
                snapshot, profile_mode, use_mode_limit=width is not None
            )
        if width is None:
            if self._sample_rate is None:
                raise ValueError(
                    "audio FFT requires a PCM sample rate for its default width"
                )
            # A symmetric mapping mirrors positive PCM bins around the dial.
            width = (
                self._sample_rate
                if mode in _SYMMETRIC_AUDIO_MODES
                else self._sample_rate / 2
            )
        if pitch is not None:
            lower = mode in _REVERSE_CW_MODES
            return AudioPassband(
                frequency,
                -width / 2,
                width / 2,
                "lower" if lower else "upper",
                pitch if lower else -pitch,
            )
        if tones is not None:
            # The RTTY filter passes the two tones: its centre is midway
            # between mark and space, `mark - shift/2` of audio from the dial.
            centre = tones[0] - tones[1] / 2
            lower = mode in _REVERSE_RTTY_MODES
            return AudioPassband(
                frequency,
                -width / 2,
                width / 2,
                "lower" if lower else "upper",
                centre if lower else -centre,
            )
        if mode in _SYMMETRIC_AUDIO_MODES:
            return AudioPassband(frequency, -width / 2, width / 2, "both")
        if mode not in ("USB", "LSB"):
            raise ValueError(
                f"audio FFT RF mapping unavailable for mode {mode}: carrier offset is not observed"
            )
        lower = mode == "LSB"
        low, high = (-width, 0) if lower else (0, width)
        return AudioPassband(frequency, low, high, "lower" if lower else "upper")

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
