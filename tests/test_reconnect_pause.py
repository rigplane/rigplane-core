import asyncio

import pytest

from rigplane.runtime.reconnect_pause import ReconnectPause
from rigplane.testing.timing import VirtualClock

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(10)]


async def test_try_now_ends_active_pauses(virtual_clock: VirtualClock) -> None:
    pause = ReconnectPause()
    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(pause.wait(30.0))
        second = tasks.create_task(pause.wait(60.0))
        busy = tasks.create_task(pause.wait(60.0, busy_cooldown=True))
        await virtual_clock.elapse(0)
        assert not first.done() and not second.done()

        pause.try_now()
        await virtual_clock.elapse(0)
        assert first.result() is None
        assert second.result() is None
        assert not busy.done()

        await virtual_clock.elapse(60.0)
        assert busy.result() is None


async def test_try_now_skips_only_the_next_pause(virtual_clock: VirtualClock) -> None:
    pause = ReconnectPause()
    pause.try_now()
    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(pause.wait(30.0))
        second = tasks.create_task(pause.wait(30.0))
        await virtual_clock.elapse(0)
        assert first.result() is None
        assert not second.done()

        await virtual_clock.elapse(30.0)
        assert second.result() is None


async def test_busy_cooldown_survives_try_now_but_cut_ends_it(
    virtual_clock: VirtualClock,
) -> None:
    pause = ReconnectPause()
    async with asyncio.TaskGroup() as tasks:
        busy = tasks.create_task(pause.wait(60.0, busy_cooldown=True))
        await virtual_clock.elapse(0)
        pause.try_now()
        next_pause = tasks.create_task(pause.wait(30.0))
        await virtual_clock.elapse(0)
        assert not busy.done()
        assert next_pause.result() is None

        pause.cut()
        await virtual_clock.elapse(0)
        assert busy.result() is None


@pytest.mark.parametrize("delay", [0.0, -1.0])
async def test_nonpositive_delay_does_not_consume_skip(
    virtual_clock: VirtualClock, delay: float
) -> None:
    pause = ReconnectPause()
    pause.try_now()
    async with asyncio.TaskGroup() as tasks:
        no_pause = tasks.create_task(pause.wait(delay))
        await virtual_clock.elapse(0)
        assert no_pause.result() is None

        next_pause = tasks.create_task(pause.wait(30.0))
        await virtual_clock.elapse(0)
        assert next_pause.result() is None


async def test_clear_pending_skip_restores_the_next_pause(
    virtual_clock: VirtualClock,
) -> None:
    pause = ReconnectPause()
    pause.try_now()
    pause.clear_pending_skip()
    async with asyncio.TaskGroup() as tasks:
        next_pause = tasks.create_task(pause.wait(30.0))
        await virtual_clock.elapse(0)
        assert not next_pause.done()

        await virtual_clock.elapse(30.0)
        assert next_pause.result() is None
