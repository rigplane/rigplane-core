"""Local transmit-adjacent work shares the runtime's abort fence."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from rigplane.core.exceptions import CommandError
from rigplane.runtime._poller_types import (
    CommandQueue,
    SetTunerStatus,
    execute_command_queue_entry,
    validate_command_queue_entry_currency,
)
from rigplane.runtime.local_tx_work import (
    LocalTxWorkRunner,
    received_work_is_current,
)
from rigplane.runtime.managed_tx_fence import TxAbortFence
from rigplane.testing.timing import await_until


@pytest.mark.asyncio
async def test_force_off_is_immediate_and_registered_cleanup_cancels_work() -> None:
    fence = TxAbortFence()
    runner = LocalTxWorkRunner(fence)
    started = asyncio.Event()
    held = asyncio.Event()

    async def work(_is_current: Callable[[], bool]) -> None:
        started.set()
        await held.wait()

    task = asyncio.create_task(runner.run(work))
    await started.wait()

    cleanup = fence.force_off()
    assert fence.epoch == 1
    assert not task.done()

    result = await cleanup
    assert result.failures == ()
    await await_until(
        task.done, timeout=5.0, description="cancelled runner task to finish"
    )
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_work_currency_tracks_the_externally_owned_fence() -> None:
    fence = TxAbortFence()
    runner = LocalTxWorkRunner(fence)
    started = asyncio.Event()
    release = asyncio.Event()
    observed: list[bool] = []

    async def work(is_current: Callable[[], bool]) -> None:
        observed.append(is_current())
        started.set()
        await release.wait()
        observed.append(is_current())

    task = asyncio.create_task(runner.run(work))
    await started.wait()
    cleanup = fence.force_off()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await cleanup

    assert observed == [True, False]


@pytest.mark.asyncio
async def test_poisoned_operation_cannot_return_stale_success_before_cleanup() -> None:
    fence = TxAbortFence()
    runner = LocalTxWorkRunner(fence)
    started = asyncio.Event()
    release = asyncio.Event()

    async def work(is_current: Callable[[], bool]) -> str:
        assert is_current()
        started.set()
        await release.wait()
        return "stale success"

    task = asyncio.create_task(runner.run(work))
    await started.wait()
    cleanup = fence.force_off()
    try:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        result = await cleanup

    assert result.failures == ()


@pytest.mark.asyncio
async def test_force_off_reports_provider_cancellation_cleanup_failure() -> None:
    fence = TxAbortFence()
    runner = LocalTxWorkRunner(fence)
    started = asyncio.Event()

    async def work(_is_current: Callable[[], bool]) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("provider cancellation cleanup failed")

    task = asyncio.create_task(runner.run(work))
    await started.wait()
    result = await fence.force_off()

    assert len(result.failures) == 1
    assert result.failures[0].error.args == ("provider cancellation cleanup failed",)
    with pytest.raises(RuntimeError, match="provider cancellation cleanup failed"):
        await task


@pytest.mark.asyncio
async def test_external_task_cancellation_propagates_and_unregisters() -> None:
    fence = TxAbortFence()
    runner = LocalTxWorkRunner(fence)
    started = asyncio.Event()

    async def work(_is_current: Callable[[], bool]) -> None:
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(runner.run(work))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    result = await fence.force_off()
    assert result.failures == ()


@pytest.mark.asyncio
async def test_a_forced_release_stops_work_received_before_it() -> None:
    """MOR-6862: in the command queue, and between the queue and the radio."""
    fence, queue, sent = TxAbortFence(), CommandQueue(), []
    runner = LocalTxWorkRunner(fence)
    token = fence.issue()
    scope = received_work_is_current.set(lambda: fence.is_current(token))
    try:
        queue.put_ordered(SetTunerStatus(2))
    finally:
        received_work_is_current.reset(scope)
    entry = queue.take_entry()
    assert entry is not None

    async def work(_is_current: Callable[[], bool]) -> None:
        sent.append("cw")

    async def execute(_entry: object) -> None:
        await runner.run(work)

    def validate() -> None:
        validate_command_queue_entry_currency(
            entry,
            now=0.0,
            provider_generation=None,
            connection_generation=None,
            session_is_live=lambda _session: True,
        )

    validate()
    await execute_command_queue_entry(entry, execute)
    assert sent == ["cw"]

    await fence.force_off()
    with pytest.raises(CommandError, match="forced release"):
        validate()
    await execute_command_queue_entry(entry, execute)
    assert sent == ["cw"]
    await runner.run(work)
    assert sent == ["cw", "cw"]


@pytest.mark.asyncio
async def test_a_write_still_in_the_transport_stays_current_until_a_cancel() -> None:
    """Tune returns before its bytes are written: finishing is not cancelling."""
    fence = TxAbortFence()
    runner = LocalTxWorkRunner(fence)
    waiting: list[Callable[[], bool]] = []

    async def hand_over(is_current: Callable[[], bool]) -> None:
        waiting.append(is_current)

    await runner.run(hand_over)
    assert waiting[0]()
    await fence.cancel_scope("another-owner")
    assert waiting[0]()
    await fence.cancel_work()
    assert not waiting[0]()

    await runner.run(hand_over)
    assert waiting[1]()
    await fence.force_off()
    assert not waiting[1]()
