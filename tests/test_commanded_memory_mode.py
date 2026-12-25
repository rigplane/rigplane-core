"""A memory recall and the way back on radios that report less than they do.

MOR-5861: Icom CI-V has no read of the VFO/memory mode, so Core keeps what it
commanded and withdraws it on a change made at the radio. MOR-6430: the FTX-1
stays on the memory's settings when a command returns it to the VFO. Simulated
radios only.
"""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from rigplane.backends.yaesu_cat.observations import YaesuObservationAdapter
from rigplane.backends.yaesu_cat.poller import YaesuCatPoller
from rigplane.backends.yaesu_cat.transport import CatCommandRejected, CatTimeoutError
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.core.exceptions import VfoNotRestoredError
from rigplane.core.radio_protocol import (
    RadioIdentity,
    RadioIdentityStatus,
    TuningSource,
)
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.types import CivFrame, bcd_encode
from rigplane.profiles import get_radio_profile
from rigplane.runtime.radio import IcomRadio
from rigplane.web.radio_poller import CommandQueue, RadioPoller, SetMemoryMode
from test_ftx1_memory_read import _radio as _ftx1_answers_radio
from test_memory_recall import _ack_each, _radio
from test_radio import MockTransport

pytestmark = pytest.mark.timeout(30)

_ICOM = [("IC-705", 0xA4, 3), ("IC-7300", 0x94, 2)]
_CHANNEL_HZ = 145_250_000
_PANEL_HZ = 7_100_000
_FM = b"\x05\x01"
_LSB = b"\x00\x01"


def _claim(radio: IcomRadio) -> tuple[object, object, object]:
    fields = {field.path: field.value for field in radio.state_store.snapshot().fields}
    return tuple(  # type: ignore[return-value]
        fields.get(FieldPath.global_("vfo", name))
        for name in (
            "last_commanded_source",
            "last_recalled_group",
            "last_recalled_channel",
        )
    )


def _value(radio: IcomRadio, path: FieldPath) -> object:
    fields = {field.path: field.value for field in radio.state_store.snapshot().fields}
    return fields.get(path)


def _receive(
    radio: IcomRadio, addr: int, command: int, data: bytes, *, broadcast: bool = False
) -> None:
    to_addr = 0x00 if broadcast else CONTROLLER_ADDR
    radio._civ_runtime._apply_state_store_observations(
        parse_civ_frame(build_civ_frame(to_addr, addr, command, data=data))
    )


async def _recalled(
    model: str, addr: int, frames: int, *, later_acks: int = 0
) -> IcomRadio:
    transport = MockTransport()
    _ack_each(transport, frames + later_acks, addr)
    radio = _radio(model, transport)
    group = 12 if model == "IC-705" else 0
    await radio.set_memory_mode(4, group=group)
    assert _claim(radio) == ("memory", group, 4)
    return radio


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "addr", "frames"), _ICOM)
@pytest.mark.parametrize(
    ("command", "data"), [(0x00, bcd_encode(_PANEL_HZ)), (0x01, _LSB)]
)
async def test_a_change_made_at_the_radio_withdraws_the_claim(
    model: str, addr: int, frames: int, command: int, data: bytes
) -> None:
    radio = await _recalled(model, addr, frames)
    try:
        _receive(radio, addr, 0x25, b"\x00" + bcd_encode(_CHANNEL_HZ))
        _receive(radio, addr, 0x26, b"\x00" + _FM[:1] + b"\x00\x01")
        # The radio announcing the channel itself is no change.
        _receive(radio, addr, 0x00, bcd_encode(_CHANNEL_HZ), broadcast=True)
        _receive(radio, addr, 0x01, _FM, broadcast=True)
        assert _claim(radio)[0] == "memory"

        _receive(radio, addr, command, data, broadcast=True)
        assert _claim(radio) == (None, None, None)
    finally:
        radio._connected = False


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "addr", "frames"), _ICOM)
async def test_tuning_from_rigplane_keeps_the_claim(
    model: str, addr: int, frames: int
) -> None:
    radio = await _recalled(model, addr, frames)
    try:
        _receive(radio, addr, 0x25, b"\x00" + bcd_encode(_CHANNEL_HZ))
        await radio._send_civ_raw(
            build_civ_frame(addr, CONTROLLER_ADDR, 0x05, data=bcd_encode(_PANEL_HZ)),
            wait_response=False,
        )
        _receive(radio, addr, 0x00, bcd_encode(_PANEL_HZ), broadcast=True)
        assert _claim(radio)[0] == "memory"
    finally:
        radio._connected = False


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "addr", "frames"), _ICOM)
async def test_a_new_provider_generation_starts_without_a_claim(
    model: str, addr: int, frames: int
) -> None:
    radio = await _recalled(model, addr, frames)
    try:
        radio._civ_runtime.advance_generation("test")
        assert _claim(radio) == (None, None, None)
        assert not radio._commanded_memory.active
    finally:
        radio._connected = False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "addr", "frames", "readable"),
    [
        ("IC-705", 0xA4, 3, False),
        ("IC-7300", 0x94, 2, False),
        ("IC-7300MK2", 0xB6, 2, True),
    ],
)
async def test_the_other_vfo_is_not_shown_where_its_read_is_wrong(
    model: str, addr: int, frames: int, readable: bool
) -> None:
    """The fact is profile data: a radio nobody measured keeps its reading."""
    memory = get_radio_profile(model).memory
    assert memory is not None and memory.other_vfo_readable is readable
    other = FieldPath.unselected("0", "freq_mode", "freq_hz")
    transport = MockTransport()
    _ack_each(transport, frames + 1, addr)
    radio = _radio(model, transport)
    try:
        _receive(radio, addr, 0x25, b"\x01" + bcd_encode(7_050_000))
        assert _value(radio, other) == 7_050_000
        await radio.set_memory_mode(4, group=0)
        _receive(radio, addr, 0x25, b"\x01" + bcd_encode(_CHANNEL_HZ))
        assert _value(radio, other) == (_CHANNEL_HZ if readable else None)

        await radio.select_tuning_source(TuningSource.VFO)
        _receive(radio, addr, 0x25, b"\x01" + bcd_encode(7_050_000))
        assert _value(radio, other) == 7_050_000
    finally:
        radio._connected = False


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "addr", "frames"), _ICOM)
async def test_choosing_a_vfo_ends_the_claim(
    model: str, addr: int, frames: int
) -> None:
    radio = await _recalled(model, addr, frames, later_acks=1)
    try:
        await radio._set_vfo_slot_confirmed("B")
        assert _claim(radio) == ("vfo", None, None)
    finally:
        radio._connected = False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "addr"), [("IC-705", 0xA4), ("IC-7300", 0x94), ("IC-7300MK2", 0xB6)]
)
@pytest.mark.parametrize("slot", ["A", "B", None])
async def test_the_return_leaves_the_choice_of_vfo_to_the_radio(
    model: str, addr: int, slot: str | None
) -> None:
    """Core's A/B slot is what it selected, not what the operator pressed.

    ``07 00`` / ``07 01`` would move an operator who chose the other VFO at
    the radio, so the return is the bare ``07`` whatever slot Core believes in.
    """
    radio = _radio(model, MockTransport())
    sent: list[bytes] = []

    async def expect(civ: bytes, **_: object) -> CivFrame:
        sent.append(civ)
        return CivFrame(CONTROLLER_ADDR, addr, 0xFB, None, b"", None)

    radio._send_civ_expect = expect  # type: ignore[method-assign]
    store = radio.state_store
    poller = RadioPoller(radio, CommandQueue(), state_store=store)
    for path, value in (
        (FieldPath.global_("tx_state", "ptt"), False),  # else nothing is sent
        (FieldPath.active_slot("0"), slot),
    ):
        if value is not None:
            store.apply_current(
                Observation(
                    path=path,
                    value=value,
                    source=SourceMetadata(source="test", provider="tests"),
                    timestamp_monotonic=store._freshness_clock.now(),
                    max_age=60,
                )
            )
    try:
        await poller._execute(SetMemoryMode(TuningSource.VFO))
    finally:
        radio._connected = False
    assert [frame.hex() for frame in sent] == [f"fefe{addr:02x}e007fd"]
    assert _claim(radio)[0] == "vfo"


class _Ftx1:
    """An FTX-1 that keeps the memory's settings when VM000; leaves it."""

    def __init__(self, *, refuse: str = "") -> None:
        self.vfo = {
            "FA": "444450000",
            "MD0": "4",
            "CT0": "1",
            "CN00": "003",
            "OS0": "3",
        }
        self.stored = {
            "FA": "007000000",
            "MD0": "1",
            "CT0": "0",
            "CN00": "012",
            "OS0": "0",
        }
        self.memory = "0"
        self.refuse = refuse
        self.lose_confirmation = False
        self.poll_before_recall = False
        self.comes_back_to: dict[str, str] | None = None
        self.press_before = ""  # the query the V/M key on the radio beats
        self.writes: list[str] = []
        self.radio = _ftx1_answers_radio({})
        self.radio._transport.query.side_effect = self._query
        self.radio._transport.write = self._write  # type: ignore[method-assign]

    def reconnect(self) -> None:
        self.radio._advance_identity_generation()
        self.radio._connection_identity = RadioIdentity(RadioIdentityStatus.VERIFIED)

    async def poll(self) -> None:
        """One slow cycle as the server runs it: CT0, CN00, OS0, then IF."""
        await YaesuObservationAdapter.from_radio(self.radio).poll_slow_controls()

    async def _query(self, command: str, **_: object) -> str:
        if command == self.press_before:
            self.press_before = ""
            self.vfo, self.memory = dict(self.stored), "1"
        if command == "MC0;":
            return "MC000019"
        if command == "IF;":
            return f"IF00001{self.vfo['FA']}+000000{self.vfo['MD0']}{self.memory}2000"
        if command == "VM0;":
            if self.lose_confirmation:
                self.lose_confirmation = False
                raise CatTimeoutError("no answer", command=command)
            return "VM011" if self.memory == "1" else "VM000"
        key = command.rstrip(";")
        if key not in self.vfo:
            raise CatCommandRejected("?;", command=command)
        return key + self.vfo[key]

    async def _write(self, command: str, **_: object) -> None:
        body = command.rstrip(";")
        self.writes.append(body)
        if self.refuse and body.startswith(self.refuse):
            raise CatCommandRejected("?;", command=command)
        if body.startswith("MC0"):
            if self.poll_before_recall:
                await self.radio.read_tuning_state()
            self.vfo, self.memory = dict(self.stored), "1"
        elif body == "VM000":
            self.memory = "0"
            if self.comes_back_to is not None:
                self.vfo = dict(self.comes_back_to)
        else:
            key = next(key for key in self.vfo if body.startswith(key))
            self.vfo[key] = body[len(key) :]


@pytest.mark.asyncio
async def test_ftx1_return_puts_back_what_the_vfo_held_before_the_recall() -> None:
    sim = _Ftx1()
    before = dict(sim.vfo)
    await sim.radio.set_memory_mode(1, group=0)
    await sim.radio.set_memory_mode(2, group=0)  # memory to memory keeps the VFO
    assert sim.vfo == sim.stored
    await sim.radio.select_tuning_source(TuningSource.VFO)
    assert sim.memory == "0"
    assert sim.vfo == before


@pytest.mark.asyncio
async def test_ftx1_return_leaves_a_vfo_chosen_at_the_radio_alone() -> None:
    sim = _Ftx1()
    await sim.radio.set_memory_mode(1, group=0)
    sim.memory = "0"
    sim.vfo["FA"] = "014200000"
    sim.writes.clear()
    await sim.radio.select_tuning_source(TuningSource.VFO)
    assert sim.writes == ["VM000"]
    assert sim.vfo["FA"] == "014200000"


@pytest.mark.asyncio
async def test_ftx1_return_names_what_the_radio_did_not_take_back() -> None:
    sim = _Ftx1(refuse="CN00")
    await sim.radio.set_memory_mode(1, group=0)
    with pytest.raises(VfoNotRestoredError, match="not restored: tone$") as error:
        await sim.radio.select_tuning_source(TuningSource.VFO)
    assert error.value.reason_code == "vfo_not_restored"
    assert (sim.vfo["FA"], sim.vfo["MD0"], sim.vfo["CT0"]) == ("444450000", "4", "1")


@pytest.mark.asyncio
@pytest.mark.parametrize("poll_before_recall", [False, True])
async def test_ftx1_return_restores_after_a_recall_nobody_confirmed(
    poll_before_recall: bool,
) -> None:
    """The radio took the recall; only its confirmation was lost.

    A state poll that still sees the VFO just before the switch must not
    throw the saved settings away either.
    """
    sim = _Ftx1()
    before = dict(sim.vfo)
    sim.lose_confirmation = True
    sim.poll_before_recall = poll_before_recall
    with pytest.raises(CatTimeoutError):
        await sim.radio.set_memory_mode(1, group=0)
    assert sim.memory == "1"
    await sim.radio.select_tuning_source(TuningSource.VFO)
    assert sim.vfo == before


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["entered at the radio", "reconnected", "next recall"])
async def test_ftx1_return_says_so_when_the_earlier_vfo_is_not_known(case: str) -> None:
    """Seen on a real FTX-1 (2026-12-24 14:35): the VFO stays on the channel."""
    sim = _Ftx1()
    if case == "reconnected":
        await sim.radio.set_memory_mode(1, group=0)
        sim.reconnect()
    else:
        sim.vfo, sim.memory = dict(sim.stored), "1"
        if case == "next recall":
            await sim.radio.set_memory_mode(2, group=0)
    sim.writes.clear()
    with pytest.raises(VfoNotRestoredError):
        await sim.radio.select_tuning_source(TuningSource.VFO)
    assert (sim.writes, sim.memory) == (["VM000"], "0")


@pytest.mark.asyncio
@pytest.mark.parametrize("press_before", ["CT0;", "CN00;", "OS0;", "IF;"])
async def test_ftx1_return_restores_the_vfo_seen_before_a_press_on_the_radio(
    press_before: str,
) -> None:
    """The order of a real FTX-1, 2026-12-24 14:49.

    Settings of the channel are read before IF first says memory; none of
    them may pass for the VFO's.
    """
    sim = _Ftx1()
    before = dict(sim.vfo)
    await sim.poll()
    await sim.poll()
    sim.press_before = press_before
    await sim.poll()
    await sim.poll()
    assert (sim.memory, sim.vfo) == ("1", sim.stored)
    await sim.radio.select_tuning_source(TuningSource.VFO)
    assert (sim.memory, sim.vfo) == ("0", before)

    # What the restored VFO holds is what the next press is measured against.
    await sim.poll()
    sim.vfo["FA"] = "146550000"
    await sim.poll()
    sim.vfo, sim.memory = dict(sim.stored), "1"
    await sim.radio.select_tuning_source(TuningSource.VFO)
    assert sim.vfo == {**before, "FA": "146550000"}


@pytest.mark.asyncio
async def test_ftx1_return_says_which_observed_setting_it_never_read() -> None:
    sim = _Ftx1()
    before = dict(sim.vfo)
    await sim.poll()  # one IF: nothing yet says the tones were the VFO's
    sim.vfo, sim.memory = dict(sim.stored), "1"
    with pytest.raises(
        VfoNotRestoredError, match="repeater shift, tone, tone squelch$"
    ):
        await sim.radio.select_tuning_source(TuningSource.VFO)
    assert (sim.vfo["FA"], sim.vfo["MD0"]) == (before["FA"], before["MD0"])


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["reconnected", "source unknown since"])
async def test_ftx1_return_does_not_use_an_outdated_observation(case: str) -> None:
    sim = _Ftx1()
    await sim.poll()
    await sim.poll()
    if case == "reconnected":
        sim.reconnect()
    else:  # Split on: IF answers "P", which says neither VFO nor memory
        sim.memory = "P"
        await sim.poll()
    sim.vfo, sim.memory = dict(sim.stored), "1"
    sim.writes.clear()
    with pytest.raises(VfoNotRestoredError):
        await sim.radio.select_tuning_source(TuningSource.VFO)
    assert sim.writes == ["VM000"]


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["FA", "MD0"])
async def test_ftx1_return_is_silent_when_frequency_or_mode_differs_from_the_channel(
    setting: str,
) -> None:
    sim = _Ftx1()
    sim.comes_back_to = {**sim.stored, setting: sim.vfo[setting]}
    sim.vfo, sim.memory = dict(sim.stored), "1"
    await sim.radio.select_tuning_source(TuningSource.VFO)
    assert (sim.writes, sim.vfo) == (["VM000"], sim.comes_back_to)


@pytest.mark.asyncio
async def test_ftx1_return_warns_when_only_tone_differs_from_the_channel() -> None:
    sim = _Ftx1()
    sim.comes_back_to = {**sim.stored, "CN00": sim.vfo["CN00"]}
    sim.vfo, sim.memory = dict(sim.stored), "1"
    with pytest.raises(VfoNotRestoredError, match="may still match the memory channel"):
        await sim.radio.select_tuning_source(TuningSource.VFO)
    assert (sim.writes, sim.vfo) == (["VM000"], sim.comes_back_to)


@pytest.mark.asyncio
async def test_ftx1_reports_the_vfo_before_it_reports_an_incomplete_return() -> None:
    """The notice "back on the VFO" must not stand beside a memory tag."""
    sim = _Ftx1(refuse="CN00")
    source = FieldPath.global_("vfo", "tuning_source")
    channel = FieldPath.global_("vfo", "memory_channel")
    shown: dict[FieldPath, object] = {}

    def publish(observations: Sequence[Observation]) -> None:
        shown.update({item.path: item.value for item in observations})

    poller = YaesuCatPoller(sim.radio, observation_callback=publish)
    await poller._execute_command(SetMemoryMode(1, group=0))
    shown.update({source: "memory", channel: 1})

    with pytest.raises(VfoNotRestoredError):
        await poller._execute_command(SetMemoryMode(TuningSource.VFO))
    assert (shown[source], shown[channel]) == ("vfo", None)
