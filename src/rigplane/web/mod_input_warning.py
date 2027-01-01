"""Advise the keying session when the computer's USB voice cannot go out.

Two independent profile facts can silence it: the radio's DATA OFF MOD
input pointing at another source (``modInputNotUsb``/``modInputUnreadable``),
or — on a link whose computer sound goes on the air only with DATA on —
DATA itself being off (``voiceNeedsDataOn``, MOR-4822).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from rigplane.audio.route import (
    TxAudioSource,
    mod_input_source_named,
    resolve_audio_route,
)
from rigplane.core.radio_protocol import Radio
from rigplane.core.radio_transport import RadioTransport, control_transport_of
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.state_store import FreshnessState, StateSnapshot, StateStore
from rigplane.profiles import RadioProfile, selector_one_is_sub

from .runtime_helpers import primary_receiver_snapshot_ids  # noqa: TID251

__all__ = [
    "MOD_INPUT_NOT_USB_CODE",
    "MOD_INPUT_UNREADABLE_CODE",
    "VOICE_MODES",
    "VOICE_NEEDS_DATA_ON_CODE",
    "warn_when_mod_input_blocks_voice",
]

logger = logging.getLogger(__name__)

#: Stable reason codes the frontend resolves via ``core.toast.<code>``.
MOD_INPUT_NOT_USB_CODE = "modInputNotUsb"
MOD_INPUT_UNREADABLE_CODE = "modInputUnreadable"
VOICE_NEEDS_DATA_ON_CODE = "voiceNeedsDataOn"

_NOT_USB_MESSAGE = "MOD input is not USB: your voice will not go out"
_UNREADABLE_MESSAGE = "MOD input could not be read: your voice may not go out"
_VOICE_NEEDS_DATA_ON_MESSAGE = "DATA is off: the computer's voice will not go out"

VOICE_MODES: frozenset[str] = frozenset({"USB", "LSB", "AM", "FM"})


@runtime_checkable
class ModInputReadable(Protocol):
    @property
    def profile(self) -> RadioProfile: ...

    async def get_data_off_mod_input(self) -> int: ...


@runtime_checkable
class ModInputWarningHost(Protocol):
    @property
    def command_state_store(self) -> StateStore: ...

    def _spawn(self, coro: Coroutine[object, object, None]) -> asyncio.Task[None]: ...

    def send_notification_to_session(
        self,
        session_id: str,
        level: str,
        message: str,
        category: str,
        *,
        code: str,
        params: dict[str, str],
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class _TxFacts:
    mode: str
    data_mode: int


def _fresh(snapshot: StateSnapshot, path: FieldPath) -> object:
    """One snapshot field's value when FRESH, else ``None``."""
    try:
        field = snapshot.field(path)
    except KeyError:
        return None
    if field.freshness is not FreshnessState.FRESH:
        return None
    return field.value


def tx_voice_facts(
    store: StateStore,
    profile: RadioProfile,
    transport: RadioTransport = RadioTransport.UNKNOWN,
) -> _TxFacts | None:
    """Read fresh TX mode and DATA from the profile's active or split path."""
    snapshot = store.snapshot()
    split = _fresh(snapshot, FieldPath.global_("tx_state", "split"))
    if not isinstance(split, bool):
        if profile.supports_command("get_split"):
            return None
        # This radio cannot report split, so the selected VFO is the best answer.
        split = False
    receiver_ids = primary_receiver_snapshot_ids()
    mode_path = FieldPath.unselected if split else FieldPath.active
    uses_ab = (
        profile.vfo_scheme == "ab"
        and profile.vfo_readback_for_transport(transport) != "selected_unselected"
    )
    if split and profile.vfo_scheme == "main_sub":
        if selector_one_is_sub(profile.receiver_count, profile.split_tx_target):
            receiver_ids = ("1", "sub")
            mode_path = FieldPath.active
        elif profile.split_tx_target != "main_unselected":
            return None
    for receiver_id in receiver_ids:
        if uses_ab and _fresh(snapshot, FieldPath.active_slot(receiver_id)) not in (
            "A",
            "B",
        ):
            continue
        mode = _fresh(snapshot, mode_path(receiver_id, "freq_mode", "mode"))
        data_mode = _fresh(snapshot, mode_path(receiver_id, "freq_mode", "data_mode"))
        if isinstance(mode, str) and type(data_mode) is int:
            return _TxFacts(mode=mode, data_mode=data_mode)
    return None


async def warn_when_mod_input_blocks_voice(
    server: ModInputWarningHost, radio: Radio, session_id: str
) -> None:
    """Warn once when the computer's USB voice cannot go out (MOR-4822).

    DATA off on a link whose computer sound needs DATA on, or a DATA OFF
    MOD input pointing at another source — both stay silent otherwise.
    """
    try:
        await _check(server, radio, session_id)
    except Exception:
        logger.warning(
            "mod-input: the USB voice check itself failed and was skipped "
            "(this is a Core bug, not a radio condition)",
            exc_info=True,
        )


async def _check(server: ModInputWarningHost, radio: Radio, session_id: str) -> None:
    profile = getattr(radio, "profile", None)
    if not isinstance(profile, RadioProfile):
        return
    tx_audio = resolve_audio_route(radio).tx_audio_source
    transport = control_transport_of(radio)
    needs_data = profile.computer_voice_needs_data_on(transport)
    if tx_audio is not TxAudioSource.USB and not (
        needs_data and tx_audio is TxAudioSource.LAN
    ):
        return
    facts = tx_voice_facts(server.command_state_store, profile, transport)
    if facts is None or facts.mode not in VOICE_MODES or facts.data_mode != 0:
        return
    model = profile.model
    if needs_data:
        logger.warning(
            "mod-input: %s voice TX with DATA off, but the "
            "computer's sound goes out on this link only with DATA on — "
            "the voice will not go out; turn DATA on (session=%s)",
            model,
            session_id,
        )
        server.send_notification_to_session(
            session_id,
            "warning",
            _VOICE_NEEDS_DATA_ON_MESSAGE,
            "audio",
            code=VOICE_NEEDS_DATA_ON_CODE,
            params={},
        )
        return
    if not isinstance(radio, ModInputReadable):
        return
    usb_value = mod_input_source_named(profile, "USB")
    if usb_value is None:
        return
    names = dict(profile.data_mode_inputs or ())
    try:
        source = await radio.get_data_off_mod_input()
    except Exception as exc:
        reason = type(exc).__name__
        logger.warning(
            "mod-input: %s voice TX over USB but the DATA OFF MOD input could "
            "not be read (%s: %s) — the voice may not go out; check the "
            "radio's MOD input (session=%s)",
            model,
            reason,
            exc,
            session_id,
        )
        server.send_notification_to_session(
            session_id,
            "warning",
            _UNREADABLE_MESSAGE,
            "audio",
            code=MOD_INPUT_UNREADABLE_CODE,
            params={"reason": reason},
        )
        return
    if source == usb_value:
        logger.debug(
            "mod-input: %s DATA OFF MOD is USB (%d); the USB voice path is "
            "clear (session=%s)",
            model,
            source,
            session_id,
        )
        return
    logger.warning(
        "mod-input: %s voice TX over USB but DATA OFF MOD is %s (%d), not USB "
        "(%d) — the voice will not go out; set the radio's MOD input to USB "
        "(session=%s)",
        model,
        names.get(source, "unknown"),
        source,
        usb_value,
        session_id,
    )
    server.send_notification_to_session(
        session_id,
        "warning",
        _NOT_USB_MESSAGE,
        "audio",
        code=MOD_INPUT_NOT_USB_CODE,
        params={"source": names.get(source, str(source)), "expected": "USB"},
    )
