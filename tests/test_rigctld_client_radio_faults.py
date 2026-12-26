"""Radio faults behind Hamlib that the external rigctld client must not pass on.

MOR-6250, bench FTX-1 with Hamlib 4.7.2 (model 1051).
"""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from fake_rigctld import FakeRigctldBehavior, FakeRigctldServer, FakeRigctldState
from rigplane._poller_types import CommandQueue, SelectVfo, SetFreq
from rigplane.backends.rigctld_client import RigctldClientRadio
from rigplane.backends.rigctld_client.radio import RigctldClientObservationPoller
from rigplane.core.command_service import (
    CommandExecutionResult,
    CommandService,
    FrequencyRefusal,
    command_intent_from_request,
)
from rigplane.core.state_pipeline_contracts import (
    CommandIntent,
    CommandLifecycleEvent,
    Observation,
)
from rigplane.core.state_store import StateStore
from rigplane.testing.timing import ManualClock

_START = 145_500_000
_REFUSED = 175_000_000


class _Rig:
    """The production poller and command service over a fake daemon."""

    def __init__(
        self, server: FakeRigctldServer, clock: ManualClock | None = None
    ) -> None:
        self.radio = RigctldClientRadio(host=server.host, port=server.port)
        clock = clock if clock is not None else ManualClock()
        self.store = StateStore()
        self.service = CommandService(
            executor=self, state_store=self.store, clock=clock
        )
        self.queue = CommandQueue()
        self.frequency_observations: list[Observation] = []
        self.poller = RigctldClientObservationPoller(
            self.radio,
            callback=self._apply_observations,
            command_queue=self.queue,
            medium_interval=2.0,
            slow_interval=30.0,
            clock=lambda: clock.advance(0.001),
        )
        self.poller.bind_provider_generation(
            capture=lambda: self.store.provider_generation,
            advance=self.store.begin_provider_generation,
        )

    async def execute(self, intent: CommandIntent) -> CommandExecutionResult:
        self.queue.put(
            SetFreq(intent.params["freq"], receiver=intent.params["receiver"]),
            command_id=intent.id,
            source=intent.source,
            session_id=intent.params["session_id"],
            command_service=self.service,
        )
        return CommandExecutionResult()

    def _apply_observations(self, observations: Sequence[Observation]) -> None:
        for observation in observations:
            self.service.apply_observation(observation)
            if observation.path.name == "freq_hz":
                self.frequency_observations.append(observation)

    @property
    def frequencies(self) -> list[int]:
        return [item.value for item in self.frequency_observations]

    def assert_early_echo(self, requested: int) -> None:
        echo = self.frequency_observations[-1]
        assert echo.value == requested
        assert echo.correlation_id is None
        assert echo.provider_generation == self.store.provider_generation
        assert self.store.field(echo.path).value == requested
        assert self.radio.radio_state.main.freq == _START
        assert self.reconciled() == []
        assert self.failures() == []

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

    async def poll(self) -> float | None:
        return await self.poller._poll_medium()  # noqa: SLF001

    def failures(self) -> list[CommandLifecycleEvent]:
        return [e for e in self.service.lifecycle_events() if e.state == "failed"]

    def reconciled(self) -> list[str]:
        return [
            event.command_id
            for event in self.service.lifecycle_events()
            if event.state == "reconciled"
        ]


@pytest.mark.parametrize("echo_s", (0.0, 0.75), ids=("direct", "daemon-echo"))
async def test_a_frequency_the_radio_refused_is_reported_to_its_sender(
    echo_s: float,
) -> None:
    state = FakeRigctldState(
        frequency_hz=_START, silently_refused_hz=frozenset({_REFUSED})
    )
    clock = ManualClock()
    behavior = FakeRigctldBehavior(frequency_echo_s=echo_s)
    async with FakeRigctldServer(state=state, behavior=behavior, clock=clock) as server:
        rig = _Rig(server, clock)
        await rig.radio.connect()
        try:
            await rig.poll()
            await rig.set_freq("refused", _REFUSED)
            expected = [_START]
            if echo_s:
                await rig.poll()
                rig.assert_early_echo(_REFUSED)
                expected.append(_REFUSED)
                clock.advance(1.125)
            await rig.poll()
            assert rig.frequencies == [*expected, _START]
            assert rig.failures() == []  # one read may be early
            await rig.poll()
            assert rig.frequencies == [*expected, _START, _START]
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
            assert rig.reconciled() == []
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
            await rig.poller._drain_commands()  # noqa: SLF001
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


@pytest.mark.parametrize("requested", (146_000_000, _START), ids=("new", "current"))
async def test_an_accepted_frequency_with_an_echo_is_confirmed_after_one_second(
    requested: int,
) -> None:
    state = FakeRigctldState(frequency_hz=_START)
    clock = ManualClock()
    behavior = FakeRigctldBehavior(frequency_echo_s=0.75)
    async with FakeRigctldServer(state=state, behavior=behavior, clock=clock) as server:
        rig = _Rig(server, clock)
        rig.store.begin_provider_generation()
        await rig.radio.connect()
        try:
            await rig.poll()
            await rig.set_freq("accepted", requested)
            next_poll_at = await rig.poll()
            assert rig.frequencies == [_START, requested]
            rig.assert_early_echo(requested)
            assert next_poll_at is not None
            assert 0.75 < next_poll_at - clock() <= 1.0
            clock.advance(next_poll_at - clock())
            await rig.poll()
            assert rig.frequencies == [_START, requested, requested]
            assert rig.frequency_observations[-1].correlation_id == "accepted"
            assert rig.reconciled() == ["accepted"]
            assert rig.failures() == []
            assert rig.radio.radio_state.main.freq == requested
            # A later tune on the radio must not be attributed to the write.
            state.frequency_hz = _START
            await rig.poll()
            await rig.poll()
            assert rig.failures() == []
            assert rig.reconciled() == ["accepted"]
        finally:
            await rig.radio.disconnect()


async def test_a_newer_write_restarts_the_echo_window() -> None:
    newer = _REFUSED + 1_000
    state = FakeRigctldState(
        frequency_hz=_START, silently_refused_hz=frozenset({_REFUSED, newer})
    )
    clock = ManualClock()
    behavior = FakeRigctldBehavior(frequency_echo_s=0.75)
    async with FakeRigctldServer(state=state, behavior=behavior, clock=clock) as server:
        rig = _Rig(server, clock)
        await rig.radio.connect()
        try:
            await rig.poll()
            await rig.set_freq("first", _REFUSED)
            await rig.poll()
            rig.assert_early_echo(_REFUSED)
            clock.advance(0.625)
            await rig.set_freq("newer", newer)
            await rig.poll()
            rig.assert_early_echo(newer)
            clock.advance(0.5)  # Past the first window, inside the newer one.
            await rig.poll()
            rig.assert_early_echo(newer)
            assert rig.frequencies == [_START, _REFUSED, newer, newer]
            clock.advance(0.625)
            await rig.poll()
            assert rig.radio.radio_state.main.freq == _START
            assert rig.failures() == []
            await rig.poll()
            await rig.poll()
            (failure,) = rig.failures()
            assert failure.command_id == "newer"
            assert failure.details == {
                "session_id": "page",
                **FrequencyRefusal(newer, _START).to_details(),
            }
            assert rig.reconciled() == []
        finally:
            await rig.radio.disconnect()


async def test_continuous_tuning_never_publishes_an_older_frequency() -> None:
    steps = (
        ("wheel-1", 145_501_000),
        ("wheel-2", 145_502_000),
        ("wheel-3", 145_503_000),
    )
    last_command_id, last_frequency = steps[-1]
    state = FakeRigctldState(frequency_hz=_START)
    clock = ManualClock()
    behavior = FakeRigctldBehavior(frequency_echo_s=0.75)
    async with FakeRigctldServer(state=state, behavior=behavior, clock=clock) as server:
        rig = _Rig(server, clock)
        await rig.radio.connect()
        try:
            await rig.poll()
            assert rig.frequencies == [_START]
            for command_id, frequency in steps:
                clock.advance(0.25)
                before_poll = len(rig.frequency_observations)
                await rig.set_freq(command_id, frequency)
                await rig.poll()
                assert state.frequency_hz == frequency
                assert len(rig.frequency_observations) > before_poll
                rig.assert_early_echo(frequency)

            clock.advance(0.375)  # The daemon is still echoing the last write.
            await rig.poll()
            clock.advance(0.5)  # Past the daemon cache, inside the guard window.
            await rig.poll()
            assert rig.reconciled() == []

            clock.advance(0.25)  # Past the guard for the last write.
            await rig.poll()
            assert rig.frequency_observations[-1].correlation_id == last_command_id
            await rig.poll()

            assert set(rig.frequencies[before_poll:]) == {last_frequency}
            assert rig.reconciled() == [last_command_id]
            assert rig.failures() == []
            assert rig.radio.radio_state.main.freq == last_frequency
        finally:
            await rig.radio.disconnect()


async def test_a_new_provider_generation_does_not_inherit_the_echo_window() -> None:
    requested = 146_000_000
    state = FakeRigctldState(frequency_hz=_START)
    async with FakeRigctldServer(state=state) as server:
        rig = _Rig(server)
        await rig.radio.connect()
        try:
            await rig.poll()
            await rig.set_freq("old-provider", requested)
            await rig.poll()
            rig.assert_early_echo(requested)
            generation = rig.store.provider_generation
            await rig.radio.disconnect()
            assert rig.store.provider_generation != generation
            await rig.radio.connect()

            await rig.poll()
            assert rig.frequencies == [_START, requested, requested]
            assert rig.radio.radio_state.main.freq == requested
            assert rig.reconciled() == []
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


async def test_a_sub_10_hz_change_that_goes_nowhere_is_not_a_refusal() -> None:
    """MOR-6471: +1 Hz on a radio that stays put says nothing, +10 Hz reports.

    No radio we serve resolves coarser than 10 Hz in any mode, so a
    requested change smaller than that leaves the radio where it stood
    and is never a refusal — while a 10 Hz change the radio cannot move
    is genuinely stuck and still reports.
    """
    stuck = _START + 10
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
