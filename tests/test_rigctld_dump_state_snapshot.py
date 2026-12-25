"""Golden ``dump_state`` replies of real radio classes, one file per radio.

Hamlib's netrigctl client reads the reply by position, so a drift in line
count or order breaks every Hamlib client at once. The replies are the full
wire lines of a handler serving the radio's shipped profile (MOR-3879,
MOR-6248): the frame is shared, the model number, the mode masks and the
preamp/attenuator lists are the radio's own.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.hamlib_identity import is_no_hamlib_model_placeholder
from rigplane.profiles import resolve_radio_profile
from rigplane.radio import IcomRadio
from rigplane.rigctld.contract import RigctldCommand, RigctldConfig
from rigplane.rigctld.dump_state import dump_state_with_radio_facts
from rigplane.rigctld.handler import RigctldHandler

GOLDEN_DIR = Path(__file__).parent / "golden"

_PREAMP_LINE = 17
_ATTENUATOR_LINE = 18


def _radio(model: str) -> IcomRadio | YaesuCatRadio:
    if resolve_radio_profile(model=model).protocol_type == "civ":
        return IcomRadio("127.0.0.1", model=model)
    return YaesuCatRadio("/dev/null", profile=model)


async def _query(model: str, command: str) -> list[str]:
    handler = RigctldHandler(_radio(model), RigctldConfig())
    response = await handler.execute(
        RigctldCommand(short_cmd="", long_cmd=command, args=(), is_set=False)
    )
    assert response.ok
    return response.values


async def _dump_state(model: str) -> list[str]:
    return await _query(model, "dump_state")


@pytest.mark.parametrize(
    ("model", "golden"),
    [
        ("IC-7610", "dump_state_ic7610.txt"),
        ("IC-7300", "dump_state_ic7300.txt"),
        ("IC-705", "dump_state_ic705.txt"),
        ("FTX-1", "dump_state_ftx1.txt"),
    ],
)
async def test_reply_matches_golden(model: str, golden: str) -> None:
    lines = await _dump_state(model)
    assert lines == (GOLDEN_DIR / golden).read_text().splitlines()


@pytest.mark.parametrize(
    ("model", "number", "preamp", "attenuator"),
    [
        # Step 3 (both amplifiers) has no number on this wire.
        ("IC-9700", "3081", "12 20 0", "10 0"),
        ("IC-905", "3090", "12 0", "10 0"),
        # An on/off attenuator lists the number ``L ATT`` takes for "on".
        ("X6200", "3091", "12 0", "1 0"),
        # Hamlib has no G7250 entry: Dummy, never another rig's number.
        ("G7250", "1", "12 20 0", "20 0"),
        ("FT-991A", "1035", "1 2 0", "1 0"),
    ],
)
async def test_radio_facts_come_from_the_profile(
    model: str, number: str, preamp: str, attenuator: str
) -> None:
    lines = await _dump_state(model)
    assert len(lines) == 27
    assert lines[1] == number
    assert lines[_PREAMP_LINE] == preamp
    assert lines[_ATTENUATOR_LINE] == attenuator


@pytest.mark.parametrize(("model", "unknown"), [("G7250", True), ("IC-7300", False)])
async def test_civ_replies_mark_a_radio_hamlib_does_not_know(
    model: str, unknown: bool
) -> None:
    """Discovery must not take the placeholder for Hamlib's real Dummy rig."""
    (info,) = await _query(model, "get_info")
    number = int((await _dump_state(model))[1])
    assert is_no_hamlib_model_placeholder(info, number) is unknown


@pytest.mark.parametrize("count", [7, 8])
def test_a_list_keeps_the_lowest_seven_steps(count: int) -> None:
    """Hamlib has 8 slots and the last one is the end marker."""
    profile = replace(
        resolve_radio_profile(model="IC-7610"),
        att_values=tuple(range(0, 3 * count + 1, 3)),
    )
    lines = dump_state_with_radio_facts(
        ["0"] * 25, object(), profile, hamlib_model_id=None
    )
    assert lines[_ATTENUATOR_LINE] == "3 6 9 12 15 18 21 0"


def test_a_radio_nobody_describes_lists_nothing() -> None:
    lines = dump_state_with_radio_facts(
        ["x"] * 25, object(), None, hamlib_model_id=None
    )
    assert (lines[1], lines[_PREAMP_LINE], lines[_ATTENUATOR_LINE]) == ("1", "0", "0")
