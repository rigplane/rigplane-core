"""The Xiegu G7250 as the absolute A/B link of MOR-5291: a synthetic profile.

Shared by ``tests/test_g7250_local_api.py`` and
``scripts/gen_state_wire_goldens.py`` so both build the same radio.
"""

from __future__ import annotations

from dataclasses import replace

from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.profiles import RadioProfile, VfoReadbackByTransport, get_radio_profile


def absolute_g7250() -> RadioProfile:
    """The G7250 with the declaration it had in MOR-5291.

    MOR-4565: no transport of the shipped G7250 reads VFO A/B any more
    (LAN is ``none``, USB serial selected/unselected), so the absolute code
    path has no shipped profile left. The tests keep covering it on this
    radio with the declaration it had then: absolute on every transport
    (so both the serial-wire fake behind a LAN-declared backend and the
    plain serial station take the path), the two A/B slot leaves polled,
    and no unselected pair.
    """
    shipped = get_radio_profile("G7250")
    acquisition = shipped.state_acquisition
    assert acquisition is not None
    # A slot leaf is polled exactly like the profile polls the unselected one.
    unselected = acquisition.capability_for(
        FieldPath.unselected("main", "freq_mode", "freq_hz")
    )
    slots = tuple(
        replace(
            unselected, path=FieldPath.vfo_slot("main", slot, "freq_mode", "freq_hz")
        )
        for slot in "AB"
    )
    base = acquisition.without_paths(
        FieldPath.unselected("main", "freq_mode", name) for name in ("freq_hz", "mode")
    )
    return replace(
        shipped,
        vfo_readback="absolute",
        vfo_readback_by_transport=VfoReadbackByTransport(),
        state_acquisition=replace(base, capabilities=(*base.capabilities, *slots)),
    )
