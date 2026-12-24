"""The radio facts of the rigctld ``\\dump_state`` reply (MOR-3879, MOR-6248).

Hamlib clients read the reply by position, so the line order and count are
fixed by the caller's template. Three of its lines describe one particular
radio and are filled in here, from the radio's own statement or its profile,
for every backend: the Hamlib model number, the preamp list and the
attenuator list. The lists use the numbers ``l``/``L PREAMP`` and
``l``/``L ATT`` use on this wire, so a client can send back what it read.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence

from ..core.radio_protocol import attenuator_steps, provider_preamp_values
from ..profiles import RadioProfile

__all__ = [
    "attenuator_wire_steps",
    "dump_state_with_radio_facts",
    "preamp_wire_steps",
]

#: ``RIG_MODEL_DUMMY``: reported when no Hamlib number is declared, because
#: the reply needs some integer and must not name another rig (MOR-6242).
_RIG_MODEL_DUMMY = 1

#: Hamlib keeps a level list in 8 slots (``HAMLIB_MAXDBLSTSIZ``) and the
#: last one is the end marker.
_LEVEL_LIST_MAX = 7

_MODEL_LINE = 1
_PREAMP_LINE = 17
_ATTENUATOR_LINE = 18


def preamp_wire_steps(radio: object, profile: object) -> dict[int, int] | None:
    """Native preamp step -> number on the rigctld wire, "off" left out.

    A provider-owned backend names its daemon's values; otherwise the
    profile's ``[preamp] hamlib_db`` table decides, and a profile without
    that table sends its step numbers. A step missing from a declared table
    has no number on this wire. ``None`` when neither source knows.
    """
    stated = provider_preamp_values(radio)
    if stated is not None:
        return {level: value for level, value in enumerate(stated, start=1)}
    if not isinstance(profile, RadioProfile) or profile.pre_values is None:
        return None
    if profile.pre_hamlib_db is not None:
        return dict(profile.pre_hamlib_db)
    return {step: step for step in profile.pre_values if step != 0}


def attenuator_wire_steps(radio: object, profile: object) -> tuple[int, ...] | None:
    """Attenuator values of the rigctld wire, "off" included.

    The radio's published steps, else the profile's ``[attenuator] values``.
    ``None`` when neither source knows.
    """
    steps = attenuator_steps(radio)
    if steps is None and isinstance(profile, RadioProfile):
        steps = profile.att_values
    return steps


def _level_list(values: Collection[int]) -> str:
    """One zero-terminated level list, cut to the slots Hamlib has.

    A radio with more steps than slots lists its lowest seven; the higher
    ones stay settable, they are only not named (IC-7610: 3-21 dB of 3-45).
    """
    listed = sorted({value for value in values if value > 0})[:_LEVEL_LIST_MAX]
    return " ".join(str(value) for value in (*listed, 0))


def dump_state_with_radio_facts(
    template: Sequence[str],
    radio: object,
    profile: object,
    *,
    hamlib_model_id: int | None,
) -> list[str]:
    """Return *template* with this radio's model number and level lists."""
    lines = list(template)
    lines[_MODEL_LINE] = str(
        _RIG_MODEL_DUMMY if hamlib_model_id is None else hamlib_model_id
    )
    lines[_PREAMP_LINE] = _level_list(
        (preamp_wire_steps(radio, profile) or {}).values()
    )
    lines[_ATTENUATOR_LINE] = _level_list(attenuator_wire_steps(radio, profile) or ())
    return lines
