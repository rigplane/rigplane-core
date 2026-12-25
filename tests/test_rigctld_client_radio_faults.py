"""Radio faults behind Hamlib that the external rigctld client must not pass on.

MOR-6250, bench FTX-1 with Hamlib 4.7.2 (model 1051).
"""

from __future__ import annotations

import pytest

from fake_rigctld import FakeRigctldServer, FakeRigctldState
from rigplane._poller_types import CommandQueue, SelectVfo, SetFreq
from rigplane.backends.rigctld_client import RigctldClientRadio
from rigplane.core.command_service import (
    CommandExecutionResult,
    CommandService,
    FrequencyRefusal,
    command_intent_from_request,
)
from rigplane.core.state_pipeline_contracts import CommandIntent, CommandLifecycleEvent
from rigplane.core.state_store import StateStore

_START = 145_500_000
_REFUSED = 175_000_000


class _Queued:
    async def execute(self, intent: CommandIntent) -> CommandExecutionResult:
        del intent
        return CommandExecutionResult()


class _Rig:
    """The production poller and command service over a fake daemon."""

    def __init__(self, server: FakeRigctldServer) -> None:
        self.radio = RigctldClientRadio(host=server.host, port=server.port)
        self.service = CommandService(executor=_Queued(), state_store=StateStore())
        self.queue = CommandQueue()
        self.poller = self.radio.create_observation_poller(
            callback=lambda _: None, command_queue=self.queue
        )

    async def set_freq(self, command_id: str, freq: int) -> None:
        await self.service.execute(
            command_intent_from_request(
                "set_freq",
                {"freq": freq, "receiver": 0},
                source="websocket",
                command_id=command_id,
                session_id="page",
            )
        )
        self.queue.put_ordered(
            SetFreq(freq),
            command_id=command_id,
            source="websocket",
            session_id="page",
            command_service=self.service,
        )

    async def poll(self) -> None:
        await self.poller._poll_medium()  # noqa: SLF001

    def failures(self) -> list[CommandLifecycleEvent]:
        return [e for e in self.service.lifecycle_events() if e.state == "failed"]


async def test_a_frequency_the_radio_refused_is_reported_to_its_sender() -> None:
    state = FakeRigctldState(
        frequency_hz=_START, silently_refused_hz=frozenset({_REFUSED})
    )
    async with FakeRigctldServer(state=state) as server:
        rig = _Rig(server)
        await rig.radio.connect()
        try:
            await rig.poll()
            await rig.set_freq("refused", _REFUSED)
            await rig.poll()
            assert rig.failures() == []  # one read may be early
            await rig.poll()
            (failure,) = rig.failures()
            assert failure.command_id == "refused"
            assert failure.details == {
                "session_id": "page",
                **FrequencyRefusal(_REFUSED, _START).to_details(),
            }
            assert failure.message == (
                "The radio did not accept 175.000000 MHz and stayed on 145.500000 MHz."
            )
            await rig.poll()
            assert len(rig.failures()) == 1
        finally:
            await rig.radio.disconnect()


async def test_a_refusal_right_after_an_accepted_frequency_is_reported() -> None:
    state = FakeRigctldState(
        frequency_hz=_START, silently_refused_hz=frozenset({_REFUSED})
    )
    async with FakeRigctldServer(state=state) as server:
        rig = _Rig(server)
        await rig.radio.connect()
        try:
            await rig.poll()
            await rig.set_freq("accepted", 146_000_000)
            await rig.set_freq("refused", _REFUSED)
            await rig.poll()
            await rig.poll()
            assert [item.command_id for item in rig.failures()] == ["refused"]
        finally:
            await rig.radio.disconnect()


@pytest.mark.parametrize("landed", (146_000_000, 145_999_990))
async def test_an_accepted_or_rounded_frequency_is_not_a_refusal(landed: int) -> None:
    state = FakeRigctldState(frequency_hz=_START)
    async with FakeRigctldServer(state=state) as server:
        rig = _Rig(server)
        await rig.radio.connect()
        try:
            await rig.poll()
            await rig.set_freq("tuned", 146_000_000)
            await rig.poll()
            state.frequency_hz = landed
            await rig.poll()
            await rig.poll()
            assert rig.failures() == []
        finally:
            await rig.radio.disconnect()


async def test_a_radio_that_moves_after_the_first_read_is_not_a_refusal() -> None:
    state = FakeRigctldState(
        frequency_hz=_START, silently_refused_hz=frozenset({146_000_000})
    )
    async with FakeRigctldServer(state=state) as server:
        rig = _Rig(server)
        await rig.radio.connect()
        try:
            await rig.poll()
            await rig.set_freq("slow", 146_000_000)
            await rig.poll()
            state.frequency_hz = 146_000_000
            await rig.poll()
            await rig.poll()
            assert rig.failures() == []
        finally:
            await rig.radio.disconnect()


async def test_a_sub_100_hz_change_that_goes_nowhere_is_not_a_refusal() -> None:
    """MOR-6471: +1 Hz on a radio that stays put says nothing, +100 Hz reports.

    No radio we serve resolves coarser than 100 Hz in any mode, so a
    requested change smaller than that leaves the radio where it stood
    and is never a refusal — while a 100 Hz change the radio cannot move
    is genuinely stuck and still reports.
    """
    stuck = _START + 100
    state = FakeRigctldState(
        frequency_hz=_START,
        silently_refused_hz=frozenset({_START + 1, stuck}),
    )
    async with FakeRigctldServer(state=state) as server:
        rig = _Rig(server)
        await rig.radio.connect()
        try:
            await rig.poll()
            await rig.set_freq("nudge", _START + 1)
            await rig.poll()
            await rig.poll()
            assert rig.failures() == []
            await rig.set_freq("stuck", stuck)
            await rig.poll()
            assert rig.failures() == []  # one read may be early
            await rig.poll()
            (failure,) = rig.failures()
            assert failure.command_id == "stuck"
        finally:
            await rig.radio.disconnect()


async def test_switching_the_vfo_drops_the_frequency_check() -> None:
    state = FakeRigctldState(
        frequency_hz=_START, silently_refused_hz=frozenset({_REFUSED})
    )
    async with FakeRigctldServer(state=state) as server:
        rig = _Rig(server)
        await rig.radio.connect()
        try:
            await rig.poll()
            await rig.set_freq("refused", _REFUSED)
            rig.queue.put_ordered(SelectVfo("B"))
            await rig.poll()
            await rig.poll()
            assert rig.failures() == []
        finally:
            await rig.radio.disconnect()


# What Hamlib 4.7.2 gets wrong on model 1051: tone and shift go to the wrong
# side, tone squelch and DCS touch the other side's tone, FAST AGC selects MID,
# "compressor off" switches the speech processor on. The daemon's masks still
# list every one of them, so a change that starts to offer one of these controls
# from the masks alone fails here and has to carry the fault as data first.
_FAULTY_CAPABILITIES = {
    "repeater_tone",
    "tsql",
    "dtcs",
    "csql",
    "sql_type",
    "repeater_shift",
    "repeater_offset",
    "repeater_shift_ars",
    "agc",
    "compressor",
}
_FAULTY_COMMANDS = (
    "set_repeater_tone",
    "set_repeater_tsql",
    "set_tone_freq",
    "set_tsql_freq",
    "set_repeater_shift",
    "set_agc",
    "set_compressor",
    "get_compressor",
)


async def test_controls_hamlib_gets_wrong_on_the_radio_are_not_offered() -> None:
    state = FakeRigctldState(dump_state_model_id=1051)
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert "nb" in radio.capabilities  # the masks were read
            assert not radio.capabilities & _FAULTY_CAPABILITIES
            assert [c for c in _FAULTY_COMMANDS if radio.supports_command(c)] == []
        finally:
            await radio.disconnect()
