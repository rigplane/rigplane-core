"""Managed-TX computer-sound DATA switch rows (MOR-4822)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from rigplane.core.exceptions import CommandError
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import FreshnessClock, StateStore
from rigplane.profiles import resolve_radio_profile
from rigplane.runtime.computer_sound_data import ComputerSoundDataMode
from rigplane.runtime.controller_authority import ControllerError
from rigplane.runtime.managed_tx_authority import (
    ManagedTxAuthority,
    ShutdownResult,
)
from rigplane.runtime.managed_tx_fence import TxAbortFence
from rigplane.runtime.managed_tx_state import (
    COMPUTER_SOUND_NEEDS_DATA_ON_NOTICE,
    ActuationOperation,
    ManagedTxOutcome,
    ManagedTxRefusalReason,
)
from test_managed_tx_authority import (
    FakeClock,
    FakeConfigStore,
    FakeLane,
    FakeWakeup,
)


def _store(
    *,
    mode: str | None = "USB",
    data_mode: int | None = 0,
    split: bool | None = False,
) -> StateStore:
    clock = FreshnessClock(start=10.0)
    store = StateStore(freshness_clock=clock)

    def apply(path: FieldPath, value: object) -> None:
        store.apply(
            Observation(
                path=path,
                value=value,
                source=SourceMetadata(source="poll_response", provider="test"),
                timestamp_monotonic=clock.now(),
                max_age=60.0,
            )
        )

    facts = {
        FieldPath.active_slot("0"): "A",
        FieldPath.active("0", "freq_mode", "mode"): mode,
        FieldPath.active("0", "freq_mode", "data_mode"): data_mode,
        FieldPath.global_("tx_state", "split"): split,
    }
    for path, value in facts.items():
        if value is not None:
            apply(path, value)
    return store


def _observe_data(store: StateStore, value: int) -> None:
    store.apply(
        Observation(
            path=FieldPath.active("0", "freq_mode", "data_mode"),
            value=value,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=10.0,
            max_age=60.0,
        )
    )


class _Radio:
    """A G7250-shaped radio: serial claim, DATA writes on a shared order log.

    The store learns DATA the way Core does: from a read, never from an ACK.
    """

    def __init__(
        self,
        order: list[tuple[Any, ...]],
        store: StateStore,
        *,
        tx_demand: int | None = 1,
    ) -> None:
        self._store = store
        self.profile = resolve_radio_profile(model="G7250")
        self.backend_id = "icom_serial"
        self._audio_session = (
            None if tx_demand is None else SimpleNamespace(tx_demand=tx_demand)
        )
        self._order = order
        self.data_mode: int = 0
        self.fail_set: Exception | None = None
        self.set_gate: asyncio.Event | None = None

    async def get_data_mode(self) -> int:
        _observe_data(self._store, self.data_mode)
        return self.data_mode

    async def set_data_mode(self, on: int | bool, receiver: int = 0) -> None:
        self._order.append(("data", int(on)))
        if self.set_gate is not None:
            await self.set_gate.wait()
        if self.fail_set is not None:
            raise self.fail_set
        self.data_mode = int(on)


class _Transmitting:
    """A radio that reports TX by itself (a hand microphone, MOR-3537)."""

    def radio_tx_since(self, since: float) -> bool:
        return True

    def radio_rx_since(self, since: float) -> bool:
        return False


class _HandMicrophone:
    """A radio whose own transmission starts when the test says so."""

    transmitting = False

    def radio_tx_since(self, since: float) -> bool:
        return self.transmitting

    def radio_rx_since(self, since: float) -> bool:
        return not self.transmitting


def _rig(
    *,
    radio_tx: Any | None = None,
) -> tuple[
    ManagedTxAuthority,
    FakeClock,
    FakeWakeup,
    FakeLane,
    _Radio,
    list[tuple[Any, ...]],
]:
    clock, wakeup = FakeClock(), FakeWakeup()
    order: list[tuple[Any, ...]] = []
    lane = FakeLane(order)
    store = _store()
    radio = _Radio(order, store)
    managed = ManagedTxAuthority(
        lane,
        FakeConfigStore(None),
        TxAbortFence(),
        provider_generation=7,
        clock=clock,
        wakeup=wakeup,
        attempt_timeout_seconds=1.0,
        retry_delay_seconds=2.0,
        radio_tx=radio_tx,
        computer_sound=ComputerSoundDataMode(radio, lambda: store),
    )
    return managed, clock, wakeup, lane, radio, order


async def _until(cond: Any, message: str) -> None:
    for _ in range(500):
        if cond():
            return
        await asyncio.sleep(0)
    raise AssertionError(message)


async def _key(managed: ManagedTxAuthority, owner: str = "page") -> None:
    submission = await managed.submit_ptt(True, owner)
    assert submission.outcome is ManagedTxOutcome.ACCEPTED
    await submission.wait_settlement()


async def _unkey(managed: ManagedTxAuthority, owner: str = "page") -> None:
    submission = await managed.submit_ptt(False, owner)
    assert submission.outcome is ManagedTxOutcome.ACCEPTED
    await submission.wait_settlement()


async def _fire_due(
    managed: ManagedTxAuthority, clock: FakeClock, wakeup: FakeWakeup
) -> None:
    """Advance past the restore due and drain every pending due.

    The supervisor handles one due per wake, so one wake is never
    enough when the key also armed its TX-state and release dues.
    """
    clock.now += 2.0
    for _ in range(6):
        revision = wakeup.revision
        wakeup.wake()
        await wakeup.wait_after(revision)


def _effects(order: list[tuple[Any, ...]]) -> list[ActuationOperation]:
    return [entry[1] for entry in order if entry[0] == "effect"]


async def test_data_write_precedes_ptt_on_and_restore_follows_off() -> None:
    managed, clock, wakeup, _lane, _radio, order = _rig()
    try:
        await _key(managed)
        assert order[0] == ("data", 1)
        assert _effects(order)[0] is ActuationOperation.PTT_ON
        assert (await managed.snapshot()).state.notice is None
        await _unkey(managed)
        off_at = len(order) - 1
        assert _effects(order)[-1] is ActuationOperation.FORCE_RECEIVE
        await _fire_due(managed, clock, wakeup)
        await _until(lambda: ("data", 0) in order, "no DATA restore ran")
        assert order.index(("data", 0)) > off_at
        assert order[-1] == ("data", 0)
    finally:
        await managed.close()


async def test_release_during_prepare_keys_nothing_and_restores() -> None:
    managed, clock, wakeup, _lane, radio, order = _rig()
    try:
        radio.set_gate = asyncio.Event()
        keyed = asyncio.create_task(managed.submit_ptt(True, "page"))
        await _until(lambda: ("data", 1) in order, "prepare never reached the radio")
        await _unkey(managed)
        radio.set_gate.set()
        with pytest.raises(asyncio.CancelledError):
            await keyed
        assert ActuationOperation.PTT_ON not in _effects(order)
        radio.data_mode = 1  # the write may have landed before the cancel
        await _fire_due(managed, clock, wakeup)
        await _until(lambda: ("data", 0) in order, "no DATA restore ran")
    finally:
        await managed.close()


async def test_cancelled_key_during_prepare_keys_nothing_and_restores() -> None:
    managed, clock, wakeup, _lane, radio, order = _rig()
    try:
        radio.set_gate = asyncio.Event()
        keyed = managed.start_ptt_submission(True, "page")
        await _until(lambda: ("data", 1) in order, "prepare never reached the radio")
        keyed.cancel()
        with pytest.raises(asyncio.CancelledError):
            await keyed
        assert ActuationOperation.PTT_ON not in _effects(order)
        radio.data_mode = 1  # the write may have landed before the cancel
        radio.set_gate = None
        state = (await managed.snapshot()).state
        assert state.intent.kind.value == "rx"
        await _fire_due(managed, clock, wakeup)
        await _until(lambda: ("data", 0) in order, "no DATA restore ran")
    finally:
        await managed.close()


async def test_failed_prepare_keys_with_notice_next_key_clears() -> None:
    managed, _clock, _wakeup, _lane, radio, order = _rig()
    try:
        radio.fail_set = CommandError("NAK")
        await _key(managed)
        assert ("data", 1) in order
        state = (await managed.snapshot()).state
        assert state.notice == COMPUTER_SOUND_NEEDS_DATA_ON_NOTICE
        await _unkey(managed)
        assert (await managed.snapshot()).state.notice == (
            COMPUTER_SOUND_NEEDS_DATA_ON_NOTICE
        )
        radio.fail_set = None
        await _key(managed)
        assert (await managed.snapshot()).state.notice is None
        await _unkey(managed)
    finally:
        await managed.close()


async def test_release_completes_while_restore_hangs() -> None:
    managed, clock, wakeup, _lane, radio, order = _rig()
    try:
        await _key(managed)
        await _unkey(managed)
        radio.set_gate = asyncio.Event()
        await _fire_due(managed, clock, wakeup)
        await _until(
            lambda: managed._computer_sound_restore_task is not None,
            "no restore task started",
        )
        await _until(
            lambda: managed._tx_admission_lock.locked(),
            "the restore never took the admission lock",
        )
        keyed = managed.start_ptt_submission(True, "other")
        await asyncio.sleep(0)
        # The release never waits on the restore: it completes with the
        # gate still closed.
        release = await asyncio.wait_for(
            managed.submit_ptt(False, "other"), timeout=2.0
        )
        await release.wait_settlement()
        with pytest.raises(asyncio.CancelledError):
            await keyed
        assert _effects(order).count(ActuationOperation.PTT_ON) == 1
        radio.set_gate.set()
        await _until(lambda: ("data", 0) in order, "no DATA restore ran")
    finally:
        await managed.close()


async def test_new_key_before_restore_writes_once_and_restores_once() -> None:
    managed, clock, wakeup, _lane, radio, order = _rig()
    try:
        await _key(managed, "first")
        await _unkey(managed, "first")
        await radio.get_data_mode()  # Core's own poll
        await _key(managed, "second")
        await _unkey(managed, "second")
        assert [entry for entry in order if entry[0] == "data"] == [("data", 1)]
        await _fire_due(managed, clock, wakeup)
        await _until(lambda: ("data", 0) in order, "no DATA restore ran")
        assert [entry for entry in order if entry[0] == "data"] == [
            ("data", 1),
            ("data", 0),
        ]
    finally:
        await managed.close()


async def test_key_right_after_the_restore_switches_again() -> None:
    """The restore leaves the state saying DATA off, not the value of the key."""
    managed, clock, wakeup, _lane, radio, order = _rig()
    try:
        await _key(managed)
        await radio.get_data_mode()  # Core's own poll: the state says on
        await _unkey(managed)
        await _fire_due(managed, clock, wakeup)
        await _until(lambda: ("data", 0) in order, "no DATA restore ran")
        await _key(managed)
        assert [entry for entry in order if entry[0] == "data"] == [
            ("data", 1),
            ("data", 0),
            ("data", 1),
        ]
        await _unkey(managed)
    finally:
        await managed.close()


async def test_key_refused_over_another_owner_writes_no_data() -> None:
    managed, _clock, _wakeup, _lane, _radio, order = _rig()
    try:
        await _key(managed, "holder")
        submission = await managed.submit_ptt(True, "other")
        assert submission.outcome is ManagedTxOutcome.REJECTED
        assert submission.transition.reason is ManagedTxRefusalReason.TX_HELD_BY_OTHER
        assert [entry for entry in order if entry[0] == "data"] == [("data", 1)]
        await _unkey(managed, "holder")
    finally:
        await managed.close()


async def test_key_refused_over_a_hand_microphone_writes_no_data() -> None:
    managed, _clock, _wakeup, _lane, _radio, order = _rig(radio_tx=_Transmitting())
    try:
        with pytest.raises(ControllerError):
            await managed.submit_ptt(True, "page")
        assert [entry for entry in order if entry[0] == "data"] == []
    finally:
        await managed.close()


async def test_shutdown_while_keyed_sends_off_first_then_data_back() -> None:
    managed, _clock, _wakeup, _lane, _radio, order = _rig()
    retired: list[int] = []
    try:
        await _key(managed)
        assert order[0] == ("data", 1)

        async def retire(generation: int) -> None:
            retired.append(generation)

        result = await managed.shutdown(
            retire_provider=retire, termination=asyncio.Event()
        )
        assert result is ShutdownResult.DRAINED
        assert retired == [7]
        effects = _effects(order)
        assert effects[0] is ActuationOperation.PTT_ON
        assert ActuationOperation.FORCE_RECEIVE in effects
        assert order[-1] == ("data", 0)
        assert order.index(("data", 0)) > order.index(
            ("effect", ActuationOperation.FORCE_RECEIVE)
        )
    finally:
        await managed.close()


async def test_shutdown_writes_no_data_while_the_radio_transmits_by_itself() -> None:
    """The operator keyed the hand microphone before the restore came due."""
    probe = _HandMicrophone()
    managed, _clock, _wakeup, _lane, _radio, order = _rig(radio_tx=probe)
    try:
        await _key(managed)
        await _unkey(managed)
        probe.transmitting = True

        async def retire(generation: int) -> None:
            return None

        result = await managed.shutdown(
            retire_provider=retire, termination=asyncio.Event()
        )
        assert result is ShutdownResult.DRAINED
        assert [entry for entry in order if entry[0] == "data"] == [("data", 1)]
    finally:
        await managed.close()


async def test_provider_lost_while_keyed_sends_off_first_then_data_back() -> None:
    managed, clock, wakeup, _lane, _radio, order = _rig()
    try:
        await _key(managed)
        assert order[0] == ("data", 1)
        await managed.start_provider_unavailable()
        await managed.provider_available(8)
        await _fire_due(managed, clock, wakeup)
        await _until(lambda: ("data", 0) in order, "no DATA restore ran")
        effects = _effects(order)
        assert ActuationOperation.FORCE_RECEIVE in effects
        assert order.index(("data", 0)) > order.index(
            ("effect", ActuationOperation.FORCE_RECEIVE)
        )
    finally:
        await managed.close()


async def test_three_failed_restores_then_quiet(
    caplog: pytest.LogCaptureFixture,
) -> None:
    managed, clock, wakeup, _lane, radio, order = _rig()
    try:
        await _key(managed)
        await _unkey(managed)
        radio.fail_set = CommandError("NAK")
        radio.data_mode = 1
        for attempt in range(1, 4):
            await _fire_due(managed, clock, wakeup)
            await _until(
                lambda: (
                    len([entry for entry in order if entry == ("data", 0)]) >= attempt
                ),
                f"restore attempt {attempt} never ran",
            )
        # The debt is dropped after the third failure: a fourth due stays quiet.
        await _fire_due(managed, clock, wakeup)
        for _ in range(50):
            await asyncio.sleep(0)
        assert len([entry for entry in order if entry == ("data", 0)]) == 3
        assert any("3 times" in record.message for record in caplog.records)
    finally:
        await managed.close()
