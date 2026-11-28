"""Scoped raw CI-V transaction ownership and poller quiesce coverage."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from test_radio import MockTransport

from rigplane import IC_7610_ADDR
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import StateStore
from rigplane.radio import IcomRadio
from rigplane.radio_state import RadioState
from rigplane.rigctld.state_cache import StateCache
from rigplane.web.radio_poller import CommandQueue, RadioPoller, SetFreq
from rigplane.testing.timing import VirtualClock, await_until


@pytest.fixture
def transport() -> MockTransport:
    return MockTransport()


@pytest.fixture
def radio(transport: MockTransport):
    r = IcomRadio("192.168.1.100", timeout=0.05, model="IC-7610")
    r._civ_transport = transport
    r._ctrl_transport = transport
    r._connected = True
    r._radio_addr = IC_7610_ADDR
    yield r
    r._connected = False
    r._civ_transport = None
    r._ctrl_transport = None


def _seed_fresh_rx(store: StateStore) -> None:
    store.apply(
        Observation(
            path=FieldPath.global_("tx_state", "ptt"),
            value=False,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=store.snapshot().generated_at_monotonic,
            max_age=5.0,
            provider_generation=store.provider_generation,
        )
    )


async def test_raw_transaction_holding_owner_blocks_competing_external_owner(
    radio: IcomRadio,
) -> None:
    task = asyncio.create_task(
        radio.send_civ_transaction(0x03, expect="data", timeout=1.0)
    )
    try:
        await await_until(lambda: radio.external_cat_session_active is True)

        with pytest.raises(RuntimeError, match="CI-V stream is already owned"):
            radio.begin_external_cat_session()
    finally:
        task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert radio.external_cat_session_active is False


@pytest.mark.timeout(30)
async def test_legacy_end_does_not_release_active_raw_transaction_owner(
    radio: IcomRadio,
    virtual_clock: VirtualClock,
) -> None:
    queue = CommandQueue()
    queue.put_ordered(SetFreq(7_074_000))
    poller = RadioPoller(radio, StateCache(), queue, radio_state=RadioState())
    poller._execute = AsyncMock()  # noqa: SLF001
    poller._send_query = AsyncMock()  # noqa: SLF001

    task = asyncio.create_task(
        radio.send_civ_transaction(0x03, expect="data", timeout=1.0)
    )
    poller_started = False
    try:
        await await_until(lambda: radio.external_cat_session_active is True)

        radio.end_external_cat_session()

        poller.start()
        poller_started = True
        # The poller loop parks on virtual timers while the raw transaction
        # holds the wire, so wall-clock sleep would hang here. Advance past
        # the startup fetches and several quiesce-loop turns instead: the
        # 1.0 s transaction answer window still holds, so a poller that
        # mistakes the legacy end for a release would execute the queued
        # SetFreq and fail the assertions below.
        await virtual_clock.elapse(0.5)

        assert radio.external_cat_session_active is True
        poller._execute.assert_not_awaited()  # noqa: SLF001
        assert queue.has_commands is True
        with pytest.raises(RuntimeError, match="CI-V stream is already owned"):
            radio.begin_external_cat_session()
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        if poller_started:
            poller.stop()
            await asyncio.sleep(0)

    assert radio.external_cat_session_active is False


@pytest.mark.timeout(30)
async def test_raw_transaction_quiesces_web_poller_and_defers_queue_until_release(
    radio: IcomRadio,
    virtual_clock: VirtualClock,
) -> None:
    queue = CommandQueue()
    queue.put_ordered(SetFreq(7_074_000))
    store = StateStore()
    poller = RadioPoller(
        radio, StateCache(), queue, radio_state=RadioState(), state_store=store
    )
    _seed_fresh_rx(store)
    poller._execute = AsyncMock()  # noqa: SLF001
    poller._send_query = AsyncMock()  # noqa: SLF001

    task = asyncio.create_task(
        radio.send_civ_transaction(0x03, expect="data", timeout=1.0)
    )
    poller_started = False
    try:
        await await_until(lambda: radio.external_cat_session_active is True)

        poller.start()
        poller_started = True
        # Same virtual advance as above: the held wire must survive several
        # quiesce-loop turns with the queued SetFreq untouched.
        await virtual_clock.elapse(0.5)

        poller._execute.assert_not_awaited()  # noqa: SLF001
        assert queue.has_commands is True

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert radio.external_cat_session_active is False

        # The released poller loop is parked on a virtual gap timer that no
        # wall-clock wait can fire. Elapse past it so the loop wakes, drains
        # the deferred SetFreq, and only then assert the single execution.
        await virtual_clock.elapse(0.5)
        await await_until(lambda: poller._execute.await_count == 1)  # noqa: SLF001
        assert queue.has_commands is False
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        if poller_started:
            poller.stop()
            await asyncio.sleep(0)
