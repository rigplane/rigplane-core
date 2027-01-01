"""Advise the keying session when USB voice cannot reach the radio MOD input."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Protocol, runtime_checkable

from rigplane.audio.route import (
    TxAudioSource,
    mod_input_source_named,
    resolve_audio_route,
)
from rigplane.core.radio_protocol import Radio
from rigplane.core.state_store import StateStore
from rigplane.profiles import RadioProfile
from rigplane.runtime.computer_sound_data import VOICE_MODES, tx_voice_facts

__all__ = [
    "MOD_INPUT_NOT_USB_CODE",
    "MOD_INPUT_UNREADABLE_CODE",
    "warn_when_mod_input_blocks_voice",
]

logger = logging.getLogger(__name__)

#: Stable reason codes the frontend resolves via ``core.toast.<code>``.
MOD_INPUT_NOT_USB_CODE = "modInputNotUsb"
MOD_INPUT_UNREADABLE_CODE = "modInputUnreadable"

_NOT_USB_MESSAGE = "MOD input is not USB: your voice will not go out"
_UNREADABLE_MESSAGE = "MOD input could not be read: your voice may not go out"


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


async def warn_when_mod_input_blocks_voice(
    server: ModInputWarningHost, radio: Radio, session_id: str
) -> None:
    """Read the DATA-OFF MOD input once and warn when voice cannot pass."""
    try:
        await _check(server, radio, session_id)
    except Exception:
        logger.warning(
            "mod-input: the USB voice check itself failed and was skipped "
            "(this is a Core bug, not a radio condition)",
            exc_info=True,
        )


async def _check(server: ModInputWarningHost, radio: Radio, session_id: str) -> None:
    if not isinstance(radio, ModInputReadable):
        return
    profile = radio.profile
    if resolve_audio_route(radio).tx_audio_source is not TxAudioSource.USB:
        return
    usb_value = mod_input_source_named(profile, "USB")
    if usb_value is None:
        return
    facts = tx_voice_facts(server.command_state_store, profile)
    if facts is None or facts.mode not in VOICE_MODES or facts.data_mode != 0:
        return
    model = profile.model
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
