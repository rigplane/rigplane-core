"""Which receiver a simulated radio transmits on.

The rule is a setting the test states, with its source; the simulator does not
derive it from the capability profile. A test that passes therefore shows that
Core matches the stated setting, not what the real radio transmits on.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

__all__ = ["TransmitRule", "TransmitSide", "VfoRecord"]

# "MAIN_UNSELECTED": the other VFO of the one receiver, on a radio without SUB.
TransmitSide = Literal["MAIN", "SUB", "MAIN_UNSELECTED"]


@dataclass(frozen=True)
class TransmitRule:
    """The receiver or VFO a key-down uses with Split off and with Split on."""

    split_off: TransmitSide
    split_on: TransmitSide

    def side(self, split: bool) -> TransmitSide:
        return self.split_on if split else self.split_off


@dataclass(frozen=True)
class VfoRecord:
    """A simulator's own values for one receiver, now or at a key-down."""

    receiver: TransmitSide
    frequency_hz: int
    mode: str
