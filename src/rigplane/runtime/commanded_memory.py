"""What ends the memory-mode claim of a radio that cannot report its mode.

MOR-5861. Icom CI-V 07/08 select VFO or memory and have no read, so after an
acknowledged recall Core retains only what it commanded
(``global.vfo.last_commanded_source`` and its siblings). An operator can leave
the channel on the radio's own panel; the visible trace is a transceive
frequency (``00``) or mode (``01``) frame that is neither the channel's nor
one Core wrote. This module recognises that trace for every CI-V profile.

The channel's own values are the first frequency and mode seen after the
recall, whether a poll reply or a transceive frame carried them. Values Core
writes afterwards are added, so tuning from RigPlane keeps the claim. Poll
replies never end it: only a transceive frame says something was changed at
the radio.

Not visible here: a panel change that lands on the same frequency and mode,
and any panel change while the radio's CI-V Transceive setting is off.
"""

from __future__ import annotations

from rigplane.core.types import CivFrame

__all__ = ["CommandedMemoryWatch"]

_FREQUENCY_BYTES = 5
_TRANSCEIVE_COMMANDS = frozenset((0x00, 0x01))
_SELECTED = 0x00


def _tuning_value(frame: CivFrame) -> tuple[str, bytes] | None:
    """The selected frequency or mode ``frame`` carries, as raw wire bytes.

    ``None`` for a read request, the unselected VFO and every other command.
    """

    data = bytes(frame.data)
    if frame.command in (0x25, 0x26):
        if not data or data[0] != _SELECTED:
            return None
        data = data[1:]
    if frame.command in (0x00, 0x03, 0x05, 0x25):
        if len(data) != _FREQUENCY_BYTES:
            return None
        return "frequency", data
    if frame.command in (0x01, 0x04, 0x06, 0x26) and data:
        return "mode", data[:1]
    return None


class CommandedMemoryWatch:
    """Tells a change made at the radio from the recalled channel itself."""

    def __init__(self) -> None:
        self._accepted: dict[str, set[bytes]] | None = None

    @property
    def active(self) -> bool:
        """Whether a memory claim is standing."""

        return self._accepted is not None

    def start(self) -> None:
        """A recall was acknowledged: learn the channel's values anew."""

        self._accepted = {"frequency": set(), "mode": set()}

    def stop(self) -> None:
        self._accepted = None

    def note_sent(self, frame: CivFrame) -> None:
        """Accept a frequency or mode Core itself is writing."""

        if self._accepted is None:
            return
        value = _tuning_value(frame)
        if value is not None:
            self._accepted[value[0]].add(value[1])

    def left_the_channel(self, frame: CivFrame) -> bool:
        """Whether this received frame shows a change made at the radio."""

        if self._accepted is None:
            return False
        value = _tuning_value(frame)
        if value is None:
            return False
        accepted = self._accepted[value[0]]
        if not accepted:
            accepted.add(value[1])
            return False
        return frame.command in _TRANSCEIVE_COMMANDS and value[1] not in accepted
