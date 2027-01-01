"""Turn DATA on for a key that carries the computer's sound (MOR-4822).

Some firmware puts the computer's TX sound on the air only with DATA on
(the Xiegu G7250 over USB; the profile claims it per control transport in
``[data_mode].computer_voice_by_transport``). When RigPlane keys, the key
carries the computer's sound, the link claims ``data_on`` and the mode is
a voice mode with DATA off, this layer turns DATA on before the key,
silently, and puts DATA back as it was after the release. A key without
computer sound leaves DATA alone; only a failed switch is ever reported.

The voice facts below moved down from ``web/mod_input_warning.py`` so the
managed-TX authority (which must not import web) and the page warning
share one rule. The MOD-input warning itself stays in web.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from rigplane.core.exceptions import CommandError
from rigplane.core.radio_protocol import Radio
from rigplane.core.radio_transport import RadioTransport, control_transport_of
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.state_store import FreshnessState, StateSnapshot, StateStore
from rigplane.profiles import RadioProfile, selector_one_is_sub

__all__ = [
    "COMPUTER_SOUND_PREPARE_BOUND_S",
    "COMPUTER_SOUND_RESTORE_BOUND_S",
    "VOICE_MODES",
    "ComputerSoundData",
    "ComputerSoundDataMode",
    "primary_receiver_snapshot_ids",
    "tx_voice_facts",
]

logger = logging.getLogger(__name__)

#: A DATA switch (one write) or restore (read, write, read) never holds a
#: key more than this.
COMPUTER_SOUND_PREPARE_BOUND_S = 1.0
COMPUTER_SOUND_RESTORE_BOUND_S = 1.5

#: Modes whose TX audio is the operator's voice, not data or CW.
VOICE_MODES: frozenset[str] = frozenset({"USB", "LSB", "AM", "FM"})

_SNAPSHOT_RECEIVER_IDS = {
    "0": "main",
    "1": "sub",
    "main": "main",
    "sub": "sub",
}


def _snapshot_receiver_key(receiver_id: str | None) -> str | None:
    if receiver_id is None:
        return None
    return _SNAPSHOT_RECEIVER_IDS.get(receiver_id)


def primary_receiver_snapshot_ids() -> tuple[str, ...]:
    """Return the backend-native receiver-ids for the primary receiver.

    Snapshots key the primary receiver under different ids depending on the
    backend: the legacy Icom state poller uses ``"0"`` while Yaesu CAT and
    rigctld backends use ``"main"``. Both normalize to the canonical public
    key ``"main"`` via :data:`_SNAPSHOT_RECEIVER_IDS`.

    Consumers that need a single freq/mode (e.g. the audio FFT scope center
    frequency) should try these ids in order and use the first one present in
    the snapshot, rather than hardcoding a scheme-specific id.

    The order is significant: ``"0"`` precedes ``"main"`` to preserve the
    historical Icom-first lookup behavior.
    """
    return tuple(
        receiver_id
        for receiver_id, canonical in _SNAPSHOT_RECEIVER_IDS.items()
        if canonical == "main"
    )


@dataclass(frozen=True, slots=True)
class _TxFacts:
    mode: str
    data_mode: int
    #: Fresh filter number (1-3) on the same path, when observed; the DATA
    #: switch carries it so the passband the operator hears stays put.
    filter: int | None = None


def _fresh(snapshot: StateSnapshot, path: FieldPath) -> object:
    """One snapshot field's value when FRESH, else ``None``."""
    try:
        field = snapshot.field(path)
    except KeyError:
        return None
    if field.freshness is not FreshnessState.FRESH:
        return None
    return field.value


def _split_on(store: StateStore, profile: RadioProfile) -> bool | None:
    """Whether split TX is on, judged the way a DATA write must judge it.

    ``set_data_mode`` writes the selected VFO only, so an unknown split
    refuses the judgement when the profile can report split — and a radio
    that cannot report split (no ``get_split`` command) is judged by its
    selected VFO.
    """
    split = _fresh(store.snapshot(), FieldPath.global_("tx_state", "split"))
    if isinstance(split, bool):
        return split
    if profile.supports_command("get_split"):
        return None
    return False


def tx_voice_facts(
    store: StateStore,
    profile: RadioProfile,
    transport: RadioTransport = RadioTransport.UNKNOWN,
) -> _TxFacts | None:
    """Read fresh TX mode and DATA from the profile's active or split path."""
    split = _split_on(store, profile)
    if split is None:
        return None
    snapshot = store.snapshot()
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
            raw_filter = _fresh(
                snapshot, mode_path(receiver_id, "freq_mode", "filter_num")
            )
            return _TxFacts(
                mode=mode,
                data_mode=data_mode,
                filter=raw_filter if type(raw_filter) is int else None,
            )
    return None


class ComputerSoundData(Protocol):
    """The DATA switch the managed-TX authority drives around a key."""

    @property
    def restore_owed(self) -> bool: ...

    @property
    def restore_ready(self) -> bool: ...

    async def prepare(self) -> bool: ...

    async def restore(self) -> bool: ...

    def drop_debt(self) -> None: ...


class ComputerSoundDataMode:
    """Turn DATA on for a key carrying the computer's sound (MOR-4822).

    ``radio`` is the live radio (profile, transport, audio session and
    DATA commands all read off it); ``store_provider`` hands the current
    web StateStore, or ``None`` before it is bound. The debt (DATA was 0
    and this layer turned it on) is recorded before the write, so a key
    refused after the switch still restores. It belongs to the VFO that was
    selected then, because a DATA write reaches the selected VFO only.
    """

    def __init__(
        self,
        radio: Radio,
        store_provider: Callable[[], StateStore | None],
    ) -> None:
        self._radio = radio
        self._store_provider = store_provider
        # DATA owed on the VFO selected now and on the other one: ``None`` =
        # nothing, otherwise whether an OFF went out that no read confirmed
        # (then the store may still say on).
        self._here: bool | None = None
        self._there: bool | None = None
        self._vfos: tuple[int | None, int | None] = (None, None)

    @property
    def restore_owed(self) -> bool:
        """Whether DATA was switched on and still has to be put back."""
        return self._here is not None or self._there is not None

    @property
    def restore_ready(self) -> bool:
        """Whether the VFO selected now is one whose DATA is owed."""
        return self._follow() and self._here is not None

    def drop_debt(self) -> None:
        """Forget the selected VFO's debt; the radio keeps whatever it has."""
        self._here = None

    def _frequency(self, path: Callable[..., FieldPath]) -> int | None:
        store = self._store_provider()
        if store is None:
            return None
        snapshot = store.snapshot()
        for receiver_id in primary_receiver_snapshot_ids():
            value = _fresh(snapshot, path(receiver_id, "freq_mode", "freq_hz"))
            if type(value) is int:
                return value
        return None

    def _follow(self) -> bool:
        """Keep the debts with their VFOs; False while that cannot be told.

        The radio need not say which letter is selected (MOR-6630), so its
        two frequencies tell: both changed and one took the other's place
        means another VFO was selected; one changed means it was tuned. After
        a selection the unselected one is unknown for some seconds, and the
        two are read one after the other, so a pair that has just become
        equal may be half of a selection.
        """
        selected = self._frequency(FieldPath.active)
        unselected = self._frequency(FieldPath.unselected)
        was_selected, was_unselected = self._vfos
        if self.restore_owed and was_selected is not None:
            if selected is None:
                return False
            if unselected is None:
                if selected == was_selected:
                    return True
                if selected != was_unselected:
                    return False
                unselected = was_selected
            elif selected == unselected and was_selected != was_unselected:
                return False
            if (
                selected != was_selected
                and unselected != was_unselected
                and (selected == was_unselected or unselected == was_selected)
            ):
                self._here, self._there = self._there, self._here
        self._vfos = (selected, unselected)
        return True

    def needs_switch(self) -> bool:
        """Whether this key must turn DATA on. Sync, no I/O."""
        profile = getattr(self._radio, "profile", None)
        if not isinstance(profile, RadioProfile):
            return False
        transport = control_transport_of(self._radio)
        if not profile.computer_voice_needs_data_on(transport):
            return False
        session = getattr(self._radio, "_audio_session", None)
        tx_demand = getattr(session, "tx_demand", 0)
        if not isinstance(tx_demand, int) or tx_demand <= 0:
            return False
        store = self._store_provider()
        if store is None:
            return False
        if _split_on(store, profile) is not False:
            return False
        facts = tx_voice_facts(store, profile, transport)
        if facts is None:
            return False
        return facts.mode in VOICE_MODES and (
            facts.data_mode == 0 or (self._follow() and self._here is True)
        )

    async def prepare(self) -> bool:
        """Turn DATA on when the coming key needs it; never refuse the key.

        True means switched or nothing to do. False means the switch failed
        and the caller must report it; cancellation propagates and the
        recorded debt stays. An older debt does not skip the write: its
        restore may have reached the radio already.
        """
        if not self.needs_switch():
            return True
        if not self._follow():
            # Only a selection leaves it untold this long: an older debt
            # stays with the VFO that was left.
            self._here, self._there = self._there, self._here
            self._vfos = (self._frequency(FieldPath.active), None)
        self._here = self._here is True
        try:
            async with asyncio.timeout(COMPUTER_SOUND_PREPARE_BOUND_S):
                await self._write_data_on()
            self._here = False
        except Exception as exc:
            logger.warning(
                "computer-sound: DATA on failed (%s: %s); the key goes out without it",
                type(exc).__name__,
                exc,
            )
            return False
        logger.info("computer-sound: DATA on for a key carrying the sound")
        return True

    async def restore(self) -> bool:
        """Put the selected VFO's DATA back. True when nothing is owed on it."""
        if not self.restore_ready:
            return True
        try:
            async with asyncio.timeout(COMPUTER_SOUND_RESTORE_BOUND_S):
                if await self._radio.get_data_mode() != 1:
                    # Somebody else changed DATA meanwhile: theirs stands.
                    self._here = None
                    return True
                self._here = True
                await self._radio.set_data_mode(0)
                # The ACK does not refresh the state; the read does. Without it
                # the next key could still see DATA on and go out silent.
                if await self._radio.get_data_mode():
                    raise CommandError("DATA still reads on")
        except Exception as exc:
            logger.warning(
                "computer-sound: DATA restore failed (%s: %s); the debt is kept",
                type(exc).__name__,
                exc,
            )
            return False
        self._here = None
        logger.info("computer-sound: DATA back off after the key")
        return True

    async def _write_data_on(self) -> None:
        """Write DATA on, carrying the current filter when variants exist.

        The ``set_data_mode_with_filter`` choice repeats
        ``rigctld/handler.py: _apply_packet_data_mode`` by hand: the
        runtime tier sits below rigctld, so it cannot import the handler.
        Some Icom DATA variants carry a filter byte, and a plain write
        would reset the passband the operator is hearing.
        """
        radio = self._radio
        profile = getattr(radio, "profile", None)
        store = self._store_provider()
        raw_filter: object = None
        if isinstance(profile, RadioProfile) and store is not None:
            facts = tx_voice_facts(store, profile, control_transport_of(radio))
            if facts is not None:
                raw_filter = facts.filter
        cmd_map = getattr(profile, "command_map", None)
        setter = getattr(radio, "set_data_mode_with_filter", None)
        if (
            callable(setter)
            and cmd_map is not None
            and cmd_map._has_value_variants("set_data_mode")
            and type(raw_filter) is int
            and raw_filter in (1, 2, 3)
        ):
            await setter(1, filter_width=raw_filter)
        else:
            await radio.set_data_mode(1)
