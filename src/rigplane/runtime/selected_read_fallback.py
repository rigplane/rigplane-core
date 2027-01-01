"""Selected-VFO read fallback: the plain 03/04 read when 25 00/26 00 stay silent.

MOR-5004. Some firmware never answers the selected-VFO reads: the IC-9700
before firmware 1.10 does not answer CI-V 25 00 (frequency) or 26 00 (mode),
so Core start-up stopped on those reads. A profile that documents this
declares ``[vfo.selected_vfo_read_fallback]``
(:class:`~rigplane.profiles.SelectedVfoReadFallback`); this module is the one
owner of what Core does with that declaration.

What it does, for MAIN's frequency and mode reads only:

* **Only for firmware that never answers.** A path may use the plain read
  only while its selected-VFO read has never answered in the current CI-V
  generation. After the first reply to it, that path never falls back again
  in that generation, so a healthy radio that loses one 25 00 frame keeps
  reading 25 00.
* **When.** After a selected-VFO read went unanswered (nothing answered the
  path between that read and the next one), the next read of that path is
  the plain read the profile names (25 00 -> 03, 26 00 -> 04). While the
  plain read's own reply keeps arriving it stays; after one plain read
  without its reply the next read is the selected-VFO read again
  (non-sticky).
* **Only when the answer can only be MAIN's.** A plain read answers for the
  receiver the operator selected and, in split, can carry the TX side. It is
  sent only while the profile has one receiver or the radio's own 07 D2
  answer says MAIN is selected (the radio-layer selection of MOR-3591 and a
  FRESH ``global.slow_state.active`` of ``"MAIN"``), and split is observed
  OFF (FRESH ``global.tx_state.split`` False). Otherwise the selected-VFO read
  is sent as before. Where the answer is filed is still decided by the CI-V
  decoder (``CivRuntime._receiver_context`` / ``_operating_frequency_path``).
* **Refusals.** A refused plain read belongs to the path only while that
  path's last read was the plain read (:meth:`refusal_query`); otherwise a
  refused 03/04 stays unmapped (MOR-4384).
* **Labels.** The answering command is recorded only from a reply addressed
  to Core (``to_addr`` is the controller) for a path whose last read was the
  plain read; transceive frames (00/01, broadcast) never count.

Every record is per CI-V generation (:meth:`reset`).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from rigplane.commands import CONTROLLER_ADDR
from rigplane.core.acquisition_scheduler import (
    AcquisitionQuery,
    derive_active_receiver_value,
)
from rigplane.core.state_pipeline_contracts import FieldPath, Observation
from rigplane.core.state_store import FreshnessState, StateStore
from rigplane.core.types import CivFrame
from rigplane.profiles import RadioProfile
from rigplane.runtime._state_queries import acquisition_query_from_wire_tuple

__all__ = ["SelectedReadFallback", "SelectedReadFallbackHost", "query_wire_text"]

logger = logging.getLogger(__name__)

_SPLIT_PATH = FieldPath.global_("tx_state", "split")
#: The plain frequency (03) and mode (04) replies; 00/01 are transceive.
_PLAIN_REPLY_COMMANDS = frozenset((0x03, 0x04))
#: The selected-VFO frequency (25) and mode (26) reads; selector 00.
_SELECTED_REPLY_COMMANDS = frozenset((0x25, 0x26))
_MAIN = 0
#: A direct read asks a radio that did not answer the selected-VFO read again
#: after this: satellite mode ends, a lost answer was only one.
_ASK_AGAIN_S = 10.0


class SelectedReadFallbackHost(Protocol):
    """What the fallback reads from its radio (``CoreRadio``)."""

    _profile: RadioProfile
    _state_store: StateStore

    def _selected_receiver(self) -> int | None: ...


@dataclass(slots=True)
class _Attempt:
    """The last read sent for one path and what came of it."""

    #: The plain query sent, or ``None`` when the selected-VFO read went out.
    fallback: AcquisitionQuery | None
    #: ``time.monotonic()`` when it was chosen for sending.
    sent_at: float
    #: A plain read's own reply arrived (``note_reply``).
    answered: bool = False


def query_wire_text(query: AcquisitionQuery) -> str:
    """The CI-V bytes of *query* as spaced hex (``"25 00"``, ``"29 01 03"``)."""

    parts = []
    if query.receiver is not None:
        parts.append(f"29 {query.receiver:02X}")
    parts.append(f"{query.command:02X}")
    if query.sub is not None:
        parts.append(f"{query.sub:02X}")
    parts.extend(f"{byte:02X}" for byte in query.data)
    return " ".join(parts)


class SelectedReadFallback:
    """Owner of the MOR-5004 selected-VFO read fallback for one radio."""

    def __init__(self, host: SelectedReadFallbackHost) -> None:
        self._host = host
        self._attempts: dict[FieldPath, _Attempt] = {}
        #: Paths whose plain read was sent at least once in this generation.
        self._used: dict[FieldPath, AcquisitionQuery] = {}
        self._answered_by: dict[FieldPath, str] = {}
        #: Selected-VFO commands (25, 26) the radio answered with selector 00
        #: in this generation: their paths never fall back again.
        self._selected_answered: set[int] = set()
        #: When the selected-VFO commands (25, 26) were last asked.
        self._asked_at: dict[int, float] = {}

    def reset(self) -> None:
        """A new CI-V generation: forget every attempt and label."""

        self._attempts.clear()
        self._used.clear()
        self._answered_by.clear()
        self._selected_answered.clear()
        self._asked_at.clear()

    # -- profile data ---------------------------------------------------------

    def fallback_for(self, primary: AcquisitionQuery | None) -> AcquisitionQuery | None:
        """The plain query the profile lets stand in for *primary*, or ``None``."""

        profile = self._host._profile
        spec = profile.selected_vfo_read_fallback
        cmd_map = profile.command_map
        if primary is None or spec is None or cmd_map is None:
            return None
        for selected, plain in spec.reads:
            if not (cmd_map.has(selected) and cmd_map.has(plain)):
                continue
            if acquisition_query_from_wire_tuple(cmd_map.get(selected)) == primary:
                return acquisition_query_from_wire_tuple(cmd_map.get(plain))
        return None

    def firmware_note(self, primary: AcquisitionQuery | None) -> str:
        """The profile's firmware hint when *primary* is a declared fallback read."""

        spec = self._host._profile.selected_vfo_read_fallback
        if spec is None or self.fallback_for(primary) is None:
            return ""
        return spec.firmware_note

    # -- sending --------------------------------------------------------------

    def query_to_send(
        self, path: FieldPath, primary: AcquisitionQuery | None
    ) -> AcquisitionQuery | None:
        """The query to send for *path* now: *primary* or its plain fallback.

        Called by the acquisition executor right before it sends a read; the
        choice is recorded so the answer, a refusal and the start-up abort
        can name the command that really went out.
        """

        fallback = self.fallback_for(primary)
        if fallback is None or primary is None:
            return primary
        if primary.command in self._selected_answered:
            # The firmware answers this read: no fallback in this generation.
            self._attempts.pop(path, None)
            return primary
        now = time.monotonic()
        previous = self._attempts.get(path)
        if previous is None:
            use = False
        elif previous.fallback is not None:
            # Non-sticky: the plain read stays only while it answers.
            use = previous.answered
        else:
            # The selected-VFO read failed: nothing answered the path since.
            use = not self._observed_since(path, previous.sent_at)
        use = use and self._answer_is_mains()
        self._attempts[path] = _Attempt(fallback if use else None, sent_at=now)
        if not use:
            self.note_asked(primary)
            return primary
        if path not in self._used:
            logger.info(
                "selected-VFO read %s unanswered for %s; reading %s instead "
                "(MAIN selected, split off)",
                query_wire_text(primary),
                path,
                query_wire_text(fallback),
            )
        self._used[path] = fallback
        return fallback

    def read_query(self, command_name: str) -> AcquisitionQuery | None:
        """The declared read *command_name* as a query, or ``None``."""

        cmd_map = self._host._profile.command_map
        if cmd_map is None or not cmd_map.has(command_name):
            return None
        return acquisition_query_from_wire_tuple(cmd_map.get(command_name))

    def answers(self, command_name: str) -> bool:
        """Whether the radio can be asked *command_name* and waited for.

        True where the profile declares no fallback for it, or once this
        radio answered it in this generation. Otherwise the firmware may be
        one that never answers, and nothing should wait for it.
        """

        query = self.read_query(command_name)
        return query is not None and (
            self.fallback_for(query) is None or query.command in self._selected_answered
        )

    def note_asked(self, query: AcquisitionQuery) -> None:
        """Record a declared selected-VFO read that went out, whoever sent it."""

        if self.fallback_for(query) is not None:
            self._asked_at[query.command] = time.monotonic()

    def asked(self, command_name: str) -> bool:
        """Whether *command_name* was asked in this generation, or cannot be."""

        query = self.read_query(command_name)
        return query is None or query.command in self._asked_at

    def ask_due(self, command_name: str) -> bool:
        """Whether an unanswered *command_name* is worth asking again."""

        query = self.read_query(command_name)
        if query is None:
            return False
        asked_at = self._asked_at.get(query.command)
        return asked_at is None or time.monotonic() - asked_at >= _ASK_AGAIN_S

    def _observed_since(self, path: FieldPath, since: float) -> bool:
        snapshot = self._host._state_store.snapshot()
        for candidate in (path, path.receiver_alias()):
            if candidate is None:
                continue
            try:
                field = snapshot.field(candidate)
            except KeyError:
                continue
            return field.last_observed_monotonic >= since
        return False

    def _answer_is_mains(self) -> bool:
        """Whether a plain read's answer can only be MAIN's receive side now."""

        host = self._host
        store = host._state_store
        if host._profile.receiver_count > 1 and (
            host._selected_receiver() != _MAIN
            or derive_active_receiver_value(store) != "MAIN"
        ):
            return False
        try:
            split = store.field(_SPLIT_PATH)
        except KeyError:
            return False
        return split.freshness is FreshnessState.FRESH and split.value is False

    # -- answers --------------------------------------------------------------

    def refusal_query(self, path: FieldPath) -> AcquisitionQuery | None:
        """The plain query a refusal may belong to: only while it is *path*'s last read."""

        attempt = self._attempts.get(path)
        return None if attempt is None else attempt.fallback

    def note_reply(
        self,
        frame: CivFrame,
        observations: tuple[Observation, ...],
        *,
        matches: Callable[[FieldPath, FieldPath], bool],
    ) -> None:
        """Record the answering command for paths whose last read was the plain read.

        Only a reply addressed to Core counts; a transceive frame (00/01,
        broadcast) answers no request of ours. ``matches(path, observed)`` is
        the decoder's own path match (receiver aliases included).
        """

        if frame.to_addr != CONTROLLER_ADDR:
            return
        if frame.command in _SELECTED_REPLY_COMMANDS:
            selector = frame.sub if frame.sub is not None else frame.data[:1]
            if selector in (0x00, b"\x00"):
                self._selected_answered.add(frame.command)
            return
        if frame.command not in _PLAIN_REPLY_COMMANDS:
            return
        for path, attempt in self._attempts.items():
            fallback = attempt.fallback
            if fallback is None or fallback.command != frame.command:
                continue
            if any(matches(path, observation.path) for observation in observations):
                attempt.answered = True
                command = query_wire_text(fallback)
                if path not in self._answered_by:
                    logger.info("%s answered by the plain read %s", path, command)
                self._answered_by[path] = command

    def answered_by(self, path: FieldPath) -> str | None:
        """The plain command that answered *path* in this generation, if any."""

        return self._answered_by.get(path)

    def used_for(self, path: FieldPath) -> AcquisitionQuery | None:
        """The plain query sent for *path* in this generation, if one was."""

        return self._used.get(path)
