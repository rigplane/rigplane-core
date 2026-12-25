"""MOR-6189: an owed release ends while the rigctld PTT poll is running.

The production poll loop of ``RigctldClientObservationPoller`` and its PTT
read publish into a ``StateStore``; the managed composition reads the bound's
"the radio answers" from it. Only the wire is faked: ``T 0`` is answered and
``t`` still says transmit, so no release attempt is ever confirmed. Virtual
time; nothing here can key a real radio.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from rigplane.backends.rigctld_client.observations import (
    RigctldClientObservationAdapter,
)
from rigplane.backends.rigctld_client.radio import (
    RigctldClientObservationPoller,
    RigctldClientRadio,
)
from rigplane.core import state_store
from rigplane.core.state_store import StateStore
from rigplane.core.tx_observation import TxStateReading
from rigplane.runtime import managed_tx_authority, managed_tx_effect_lane
from rigplane.runtime.controller_authority import ControllerError
from rigplane.runtime.managed_tx_composition import ManagedTxComposition
from rigplane.runtime.managed_tx_state import (
    ActuationOperation,
    ActuationResult,
    ManagedTxOutcome,
)
from rigplane.testing.timing import VirtualClock

pytestmark = pytest.mark.timeout(60)


@pytest.mark.parametrize("read_time", [0.0, 2.0], ids=["2s-cycle", "4s-cycle"])
async def test_release_repeats_end_with_the_poll_running(
    virtual_clock: VirtualClock,
    read_time: float,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    for module in (managed_tx_authority, managed_tx_effect_lane, state_store):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=virtual_clock))
    radio = RigctldClientRadio(host="fake.invalid")
    keyed = False
    releases = 0

    async def actuate(token, operation, *, is_current=None) -> ActuationResult:
        nonlocal keyed, releases
        if operation is ActuationOperation.FORCE_RECEIVE:
            releases += 1
            return ActuationResult.UNCERTAIN  # ``T 0`` taken, ``t`` says TX
        keyed = True
        return ActuationResult.ACCEPTED

    async def read_transmit_state() -> TxStateReading:
        return TxStateReading(value=False)

    async def get_ptt() -> bool:
        await asyncio.sleep(read_time)
        return keyed

    monkeypatch.setattr(radio, "actuate", actuate)
    monkeypatch.setattr(radio, "read_transmit_state", read_transmit_state)
    monkeypatch.setattr(radio, "get_ptt", get_ptt)

    async def reopen_release_link() -> None:
        """Nothing listens: the shutdown's link retry must not dial."""

    monkeypatch.setattr(radio, "reopen_release_link", reopen_release_link)
    store = StateStore()
    store.begin_provider_generation()
    composition = ManagedTxComposition(
        radio, config_path=tmp_path / "tx.json", tx_readback_supported=True
    )
    await composition.transport_ready(radio)
    await composition.bind_state_store(store)

    poller = RigctldClientObservationPoller(
        radio,
        lambda observations: [store.apply(item) for item in observations],
        medium_interval=2.0,
        slow_interval=3600.0,
        clock=virtual_clock,
    )
    adapter = RigctldClientObservationAdapter(radio, clock=virtual_clock)

    async def read_ptt_cycle() -> None:
        observation = await adapter.read_ptt()
        poller._callback(
            poller._stamp_provider_generation((observation,), store.provider_generation)
        )

    async def idle() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(poller, "_poll_medium", read_ptt_cycle)
    monkeypatch.setattr(poller, "_poll_slow", idle)
    authority = composition.authority
    try:
        await poller.start()
        key = await authority.submit_ptt(True, "seat")
        assert key.outcome is ManagedTxOutcome.ACCEPTED
        await virtual_clock.elapse(10.0)
        await authority.submit_ptt(False, "seat")
        await virtual_clock.elapse(30.0)
        state = (await authority.snapshot()).state
        assert not state.release_required
        assert state.notice == "release_unconfirmed"
        assert state.last_error is None
        sent = releases
        await virtual_clock.elapse(30.0)
        assert releases == sent
        # The radio still reads transmit: shown, and the next key is refused.
        assert composition.radio_tx_since(virtual_clock() - read_time - 3.0)
        with pytest.raises(ControllerError, match="radio_tx_unowned"):
            await authority.submit_ptt(True, "next")
    finally:
        await poller.stop()
        keyed = False
        # Ended as the CLI ends it (MOR-2875): the drain's bound, then
        # termination. A cancelled waiter would leave the shutdown running
        # for the loop's final cancel (MOR-6600).
        termination = asyncio.Event()
        shutdown = asyncio.ensure_future(composition.shutdown(termination))
        await virtual_clock.elapse(10.0)
        termination.set()
        await virtual_clock.elapse(10.0)
        assert shutdown.done()
        await shutdown
        assert asyncio.all_tasks() == {asyncio.current_task()}, asyncio.all_tasks()
