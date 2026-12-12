"""MOR-5647: recovery ownership, pump generations and release-before-fetch."""

from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.core.civ import PttReplyLedger
from rigplane.core.exceptions import ConnectionError as RigplaneConnectionError
from rigplane.core.tx_observation import TxStateReading
from rigplane.core.types import CivFrame
from rigplane.runtime import (
    _civ_rx,
    _control_phase,
    managed_tx_authority,
    managed_tx_effect_lane,
    radio as radio_module,
    radio_reconnect,
    session_lifecycle,
)
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.runtime.managed_tx_composition import ManagedTxComposition
from rigplane.runtime.radio import CoreRadio
from rigplane.runtime.session_lifecycle import CoreRadioSessionLifecycle, LifecycleState
from rigplane.testing.timing import VirtualClock
from rigplane import transport as transport_module
from _helpers import wrap_civ_in_udp
from test_icom7610_serial_radio import _elapse_until
from test_radio import MockTransport
from test_radio_connect import ConnectMockTransport, _FakeSocket, _build_login_response
from test_session_lifecycle import FakeMechanism

pytestmark = pytest.mark.timeout(30)


@pytest.fixture(autouse=True)
def _module_clocks(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    for module in (
        _civ_rx,
        _control_phase,
        managed_tx_authority,
        managed_tx_effect_lane,
        radio_module,
        radio_reconnect,
        session_lifecycle,
    ):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=virtual_clock))


async def test_poll_inside_resident_release_waits_for_its_owner(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7610")
    ctrl = ConnectMockTransport()
    ctrl._udp_transport = object()
    radio._ctrl_transport = ctrl
    radio._conn_state = RadioConnectionState.RECONNECTING
    lifecycle = radio._session_lifecycle
    lifecycle._state = LifecycleState.CONNECTED
    lifecycle._claimed = True
    entered, finish = asyncio.Event(), asyncio.Event()
    disconnect = ctrl.disconnect

    async def widened_disconnect() -> None:
        entered.set()
        await finish.wait()
        await disconnect()

    async def restore() -> None:
        radio._ctrl_transport._udp_transport = object()
        radio._civ_transport = MockTransport()
        radio._conn_state = RadioConnectionState.CONNECTED

    monkeypatch.setattr(ctrl, "disconnect", widened_disconnect)
    monkeypatch.setattr(radio_reconnect, "IcomTransport", ConnectMockTransport)
    soft = AsyncMock()
    connect = AsyncMock(side_effect=restore)
    monkeypatch.setattr(radio, "soft_reconnect", soft)
    monkeypatch.setattr(radio, "connect", connect)
    owner = asyncio.create_task(radio._reconnect_loop())
    radio._reconnect_task = owner
    poll = None
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set(), "resident recovery did not enter control teardown"
        poll = asyncio.create_task(
            radio._civ_runtime._wait_for_civ_transport_recovery(timeout=2.0)
        )
        await virtual_clock.elapse(0.15)
        assert not poll.done()
        soft.assert_not_awaited()
        connect.assert_not_awaited()
        finish.set()
        await virtual_clock.elapse(0.2)
        await owner
        await poll
        connect.assert_awaited_once()
        soft.assert_not_awaited()
    finally:
        finish.set()
        tasks = [task for task in (owner, poll) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        radio._conn_state = RadioConnectionState.DISCONNECTED


async def test_connect_joins_in_flight_lifecycle_recovery(
    virtual_clock: VirtualClock,
) -> None:
    mechanism = FakeMechanism()
    mechanism.queue_ok()
    lifecycle = CoreRadioSessionLifecycle(mechanism)
    await lifecycle.connect()
    entered, finish = asyncio.Event(), asyncio.Event()

    async def recover() -> None:
        entered.set()
        await finish.wait()

    mechanism.soft_reconnect_once = recover
    recovery = asyncio.create_task(lifecycle.soft_reconnect())
    connect = None
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set()
        connect = asyncio.create_task(lifecycle.connect())
        await virtual_clock.elapse(0.15)
        assert not connect.done(), (
            "connect must join recovery before starting a session"
        )
        assert mechanism.connect_calls == 1
        finish.set()
        await virtual_clock.elapse(0)
        await recovery
        await connect
        assert mechanism.connect_calls == 1
        assert lifecycle.state is LifecycleState.CONNECTED
    finally:
        finish.set()
        tasks = [task for task in (recovery, connect) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await lifecycle.disconnect()


async def test_soft_reconnect_joins_a_connect_already_in_flight(
    virtual_clock: VirtualClock,
) -> None:
    mechanism = FakeMechanism()
    mechanism.queue_ok()
    lifecycle = CoreRadioSessionLifecycle(mechanism)
    entered, finish = asyncio.Event(), asyncio.Event()
    attempt = mechanism.connect_attempt

    async def widened_connect():
        entered.set()
        await finish.wait()
        return await attempt()

    mechanism.connect_attempt = widened_connect
    connect = asyncio.create_task(lifecycle.connect())
    recovery = None
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set()
        recovery = asyncio.create_task(lifecycle.soft_reconnect())
        await virtual_clock.elapse(0.15)
        assert not recovery.done()
        assert mechanism.soft_reconnect_calls == 0
        finish.set()
        await virtual_clock.elapse(0)
        await connect
        await recovery
        assert mechanism.connect_calls == 1
        assert mechanism.soft_reconnect_calls == 0
        assert lifecycle.state is LifecycleState.CONNECTED
    finally:
        finish.set()
        tasks = [task for task in (connect, recovery) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await lifecycle.disconnect()


async def test_detached_cleanup_defers_a_failed_connect(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7610", auto_reconnect=False)
    mechanism = FakeMechanism()
    mechanism.queue_exception(RigplaneConnectionError("connect failed"))
    mechanism.set_soft_reconnect_failures(1)
    lifecycle = CoreRadioSessionLifecycle(mechanism, max_recovery_attempts=1)
    radio._session_lifecycle = lifecycle
    runtime = radio._civ_runtime
    entered, finish = asyncio.Event(), asyncio.Event()

    async def cleanup() -> None:
        entered.set()
        await finish.wait()

    released = mechanism.release

    async def release() -> None:
        await runtime.stop_data_watchdog()
        await released()

    monkeypatch.setattr(radio, "_force_cleanup_civ", cleanup)
    mechanism.release = release
    owner = runtime._spawn_recovery_task()
    connect = None
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set()
        connect = asyncio.create_task(radio.connect())
        await virtual_clock.elapse(0)
        assert mechanism.connect_calls == 0, "connect ran inside detached cleanup"
        assert radio._connect_lock.locked()
        assert not connect.done()
        finish.set()
        await virtual_clock.elapse(0)
        assert owner.done() and not owner.cancelled()
        assert connect.done(), "the failed connect and detached owner did not settle"
        with pytest.raises(RigplaneConnectionError, match="connect failed"):
            await connect
        await owner
        assert not radio._connect_lock.locked()
        assert not runtime._handoff_in_progress()
        assert lifecycle.state is LifecycleState.DISCONNECTED
        assert mechanism.release_calls == 2
        assert not mechanism.claimed
        await lifecycle.soft_reconnect()
        assert mechanism.soft_reconnect_calls == 2
        assert lifecycle.state is LifecycleState.CONNECTED
        assert not runtime._handoff_in_progress()
    finally:
        finish.set()
        tasks = [task for task in (owner, connect) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await lifecycle.disconnect()


async def test_failed_connect_release_does_not_join_its_recovery_waiter(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7610", auto_reconnect=False)
    mechanism = FakeMechanism()
    mechanism.queue_exception(RigplaneConnectionError("connect failed"))
    lifecycle = CoreRadioSessionLifecycle(mechanism)
    radio._session_lifecycle = lifecycle
    runtime = radio._civ_runtime
    entered, fail = asyncio.Event(), asyncio.Event()
    releasing, finish_release = asyncio.Event(), asyncio.Event()
    attempt = mechanism.connect_attempt
    dependency: list[bool] = []
    owner = None
    released = mechanism.release

    async def connect_attempt():
        entered.set()
        await fail.wait()
        return await attempt()

    async def release() -> None:
        assert owner is not None
        dependent = lifecycle.is_current_recovery_awaited_by(owner)
        dependency.append(dependent)
        releasing.set()
        await finish_release.wait()
        # On the old head, stop before constructing the recursive cancel graph.
        # The assertion below still fails on its missing dependency tracking.
        if dependent:
            await runtime.stop_data_watchdog()
        await released()

    mechanism.connect_attempt = connect_attempt
    mechanism.release = release
    monkeypatch.setattr(radio, "_force_cleanup_civ", AsyncMock())
    connect = asyncio.create_task(radio.connect())
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set()
        owner = runtime._spawn_recovery_task()
        await virtual_clock.elapse(0)
        assert not owner.done()
        fail.set()
        await virtual_clock.elapse(0)
        assert releasing.is_set()
        assert dependency == [True], "release cannot recognize its dependent watchdog"
        finish_release.set()
        await virtual_clock.elapse(0)
        assert connect.done() and owner.done(), "reciprocal waits did not settle"
        with pytest.raises(RigplaneConnectionError, match="connect failed"):
            await connect
        await owner
        assert not owner.cancelled()
        assert not radio._connect_lock.locked()
        assert lifecycle.state is LifecycleState.DISCONNECTED
        assert not runtime._handoff_in_progress()
        assert mechanism.release_calls == 1
        assert not mechanism.claimed
        await lifecycle.soft_reconnect()
        assert mechanism.soft_reconnect_calls == 1
        assert not runtime._handoff_in_progress()
    finally:
        fail.set()
        finish_release.set()
        await virtual_clock.elapse(0)
        tasks = [task for task in (connect, owner) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await lifecycle.disconnect()


@pytest.mark.parametrize("join_method", ["connect", "soft_reconnect"])
async def test_cancelled_joiner_does_not_abort_recovery_release(
    virtual_clock: VirtualClock,
    join_method: str,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7610")
    mechanism = FakeMechanism()
    mechanism.queue_ok()
    lifecycle = CoreRadioSessionLifecycle(mechanism, max_recovery_attempts=1)
    radio._session_lifecycle = lifecycle
    await lifecycle.connect()
    mechanism.set_soft_reconnect_failures(1)
    entered, finish = asyncio.Event(), asyncio.Event()
    released = mechanism.release

    async def release() -> None:
        entered.set()
        await finish.wait()
        await released()

    mechanism.release = release
    recovery = asyncio.create_task(lifecycle.soft_reconnect())
    joiner = None
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set()
        assert lifecycle.state is LifecycleState.CLOSING
        owner = lifecycle._recover_task
        assert owner is not None
        joiner = asyncio.create_task(getattr(lifecycle, join_method)())
        await virtual_clock.elapse(0)
        assert not joiner.done()
        joiner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await joiner
        assert owner.cancelling() == 0, "joiner cancellation reached the recovery owner"
        assert not owner.done()
        assert not recovery.done()
        finish.set()
        await virtual_clock.elapse(0)
        assert recovery.done()
        with pytest.raises(RigplaneConnectionError, match="exhausted"):
            await recovery
        assert not owner.cancelled()
        assert mechanism.release_calls == 1
        assert lifecycle.state is LifecycleState.DISCONNECTED
        assert not radio._civ_runtime._handoff_in_progress()
        await lifecycle.soft_reconnect()
        assert mechanism.soft_reconnect_calls == 2
        assert lifecycle.state is LifecycleState.CONNECTED
        assert not radio._civ_runtime._handoff_in_progress()
    finally:
        finish.set()
        tasks = [task for task in (recovery, joiner) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await lifecycle.disconnect()


async def test_cancelled_soft_reconnect_joiner_does_not_abort_connect(
    virtual_clock: VirtualClock,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7610")
    mechanism = FakeMechanism()
    mechanism.queue_ok()
    lifecycle = CoreRadioSessionLifecycle(mechanism)
    radio._session_lifecycle = lifecycle
    entered, finish = asyncio.Event(), asyncio.Event()
    attempt = mechanism.connect_attempt

    async def connect_attempt():
        entered.set()
        await finish.wait()
        return await attempt()

    mechanism.connect_attempt = connect_attempt
    connecting = asyncio.create_task(lifecycle.connect())
    joiner = None
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set()
        owner = lifecycle._connect_task
        assert owner is not None
        assert lifecycle.state is LifecycleState.CONNECTING
        joiner = asyncio.create_task(lifecycle.soft_reconnect())
        await virtual_clock.elapse(0)
        assert not joiner.done()
        joiner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await joiner
        assert owner.cancelling() == 0, "joiner cancellation reached the connect owner"
        assert not owner.done()
        finish.set()
        await virtual_clock.elapse(0)
        assert connecting.done()
        await connecting
        assert not owner.cancelled()
        assert lifecycle.state is LifecycleState.CONNECTED
        assert not radio._civ_runtime._handoff_in_progress()
        await lifecycle.soft_reconnect()
        assert mechanism.soft_reconnect_calls == 1
        assert not radio._civ_runtime._handoff_in_progress()
    finally:
        finish.set()
        tasks = [task for task in (connecting, joiner) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await lifecycle.disconnect()


@pytest.mark.parametrize("join_method", ["connect", "soft_reconnect"])
async def test_cancelled_handoff_joiner_leaves_detached_owner_running(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
    join_method: str,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7610", auto_reconnect=False)
    mechanism = FakeMechanism()
    lifecycle = CoreRadioSessionLifecycle(mechanism)
    radio._session_lifecycle = lifecycle
    runtime = radio._civ_runtime
    entered, finish = asyncio.Event(), asyncio.Event()

    async def cleanup() -> None:
        entered.set()
        await finish.wait()

    monkeypatch.setattr(radio, "_force_cleanup_civ", cleanup)
    owner = runtime._spawn_recovery_task()
    joiner = None
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set()
        joiner = asyncio.create_task(getattr(radio, join_method)())
        await virtual_clock.elapse(0)
        assert not joiner.done()
        joiner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await joiner
        assert owner.cancelling() == 0
        assert not owner.done()
        assert not radio._connect_lock.locked()
        finish.set()
        await virtual_clock.elapse(0)
        assert owner.done() and not owner.cancelled()
        await owner
        assert lifecycle.state is LifecycleState.CONNECTED
        assert not runtime._handoff_in_progress()
        await radio.soft_reconnect()
        assert mechanism.soft_reconnect_calls == 2
        assert not runtime._handoff_in_progress()
    finally:
        finish.set()
        tasks = [task for task in (owner, joiner) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await lifecycle.disconnect()


async def test_connect_joiner_observes_superseded_recovery_and_cleared_closing(
    virtual_clock: VirtualClock,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7610")
    mechanism = FakeMechanism()
    mechanism.queue_ok()
    lifecycle = CoreRadioSessionLifecycle(mechanism, max_recovery_attempts=1)
    radio._session_lifecycle = lifecycle
    await lifecycle.connect()
    mechanism.set_soft_reconnect_failures(1)
    entered, finish = asyncio.Event(), asyncio.Event()

    async def release() -> None:
        entered.set()
        await finish.wait()

    mechanism.release = release
    recovery = asyncio.create_task(lifecycle.soft_reconnect())
    joiner = None
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set()
        assert lifecycle.state is LifecycleState.CLOSING
        joiner = asyncio.create_task(lifecycle.connect())
        await virtual_clock.elapse(0)
        assert not joiner.done()
        lifecycle.supersede_recovery()
        await virtual_clock.elapse(0)
        assert recovery.done() and joiner.done()
        for task in (recovery, joiner):
            with pytest.raises(RigplaneConnectionError, match="superseded"):
                await task
        assert lifecycle.state is LifecycleState.DISCONNECTED
        assert not radio._civ_runtime._handoff_in_progress()
        await lifecycle.soft_reconnect()
        assert mechanism.soft_reconnect_calls == 2
        assert lifecycle.state is LifecycleState.CONNECTED
        assert not radio._civ_runtime._handoff_in_progress()
    finally:
        finish.set()
        tasks = [task for task in (recovery, joiner) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await lifecycle.disconnect()


@pytest.mark.parametrize("join_method", ["connect", "soft_reconnect"])
async def test_handoff_joiner_observes_supersession_even_if_predecessor_returns(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
    join_method: str,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7610", auto_reconnect=False)
    mechanism = FakeMechanism()
    lifecycle = CoreRadioSessionLifecycle(mechanism)
    radio._session_lifecycle = lifecycle
    runtime = radio._civ_runtime
    entered, never = asyncio.Event(), asyncio.Event()
    calls = 0

    async def recover() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await never.wait()

    mechanism.soft_reconnect_once = recover
    monkeypatch.setattr(radio, "_force_cleanup_civ", AsyncMock())
    first = runtime._spawn_recovery_task()
    second = joiner = None
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set()
        joiner = asyncio.create_task(getattr(lifecycle, join_method)())
        await virtual_clock.elapse(0)
        assert not joiner.done()
        second = runtime._spawn_recovery_task(preempt=first)
        await virtual_clock.elapse(0)
        assert first.done() and second.done() and joiner.done()
        assert not first.cancelled(), (
            "the predecessor should have consumed supersession"
        )
        assert first.exception() is None
        with pytest.raises(RigplaneConnectionError, match="superseded"):
            await joiner
        await second
        assert calls == 2
        assert lifecycle.state is LifecycleState.CONNECTED
        assert not runtime._handoff_in_progress()
    finally:
        never.set()
        tasks = [task for task in (first, second, joiner) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await lifecycle.disconnect()


async def test_cancelled_connect_owner_clears_connecting(
    virtual_clock: VirtualClock,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7610")
    mechanism = FakeMechanism()
    lifecycle = CoreRadioSessionLifecycle(mechanism)
    radio._session_lifecycle = lifecycle
    entered, finish = asyncio.Event(), asyncio.Event()

    async def connect_attempt():
        entered.set()
        await finish.wait()
        raise AssertionError("the cancelled connect must not finish its attempt")

    mechanism.connect_attempt = connect_attempt
    connecting = asyncio.create_task(lifecycle.connect())
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set()
        assert lifecycle.state is LifecycleState.CONNECTING
        owner = lifecycle._connect_task
        assert owner is not None
        owner.cancel()
        await virtual_clock.elapse(0)
        assert connecting.done()
        with pytest.raises(asyncio.CancelledError):
            await connecting
        assert mechanism.release_calls == 1
        assert lifecycle.state is LifecycleState.DISCONNECTED
        assert not radio._civ_runtime._handoff_in_progress()
        await lifecycle.soft_reconnect()
        assert mechanism.soft_reconnect_calls == 1
        assert not radio._civ_runtime._handoff_in_progress()
    finally:
        connecting.cancel()
        await asyncio.gather(connecting, return_exceptions=True)
        await lifecycle.disconnect()


@pytest.mark.parametrize("owner_kind", ["recovery", "connect"])
async def test_preemption_waits_for_the_shielded_owner_to_finish_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
    owner_kind: str,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7610", auto_reconnect=False)
    radio._conn_state = RadioConnectionState.CONNECTED
    mechanism = FakeMechanism()
    lifecycle = CoreRadioSessionLifecycle(mechanism)
    radio._session_lifecycle = lifecycle
    runtime = radio._civ_runtime
    entered, releasing = asyncio.Event(), asyncio.Event()
    finish, never = asyncio.Event(), asyncio.Event()
    calls = 0
    cleanup = AsyncMock()
    dependency: list[bool] = []
    first = None

    async def parked_owner() -> None:
        entered.set()
        try:
            await never.wait()
        finally:
            assert first is not None
            dependency.append(lifecycle.is_current_recovery_awaited_by(first))
            releasing.set()
            await finish.wait()
            await runtime.stop_data_watchdog()

    async def recover() -> None:
        nonlocal calls
        calls += 1
        if owner_kind == "recovery" and calls == 1:
            await parked_owner()

    attempt = mechanism.connect_attempt

    async def connect_attempt():
        await parked_owner()
        return await attempt()

    mechanism.soft_reconnect_once = recover
    monkeypatch.setattr(radio, "_force_cleanup_civ", cleanup)
    connecting = None
    if owner_kind == "connect":
        mechanism.connect_attempt = connect_attempt
        connecting = asyncio.create_task(lifecycle.connect())
        await virtual_clock.elapse(0)
    first = runtime._spawn_recovery_task()
    second = None
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set()
        superseded = (
            lifecycle._recover_task
            if owner_kind == "recovery"
            else lifecycle._connect_task
        )
        assert superseded is not None
        second = runtime._spawn_recovery_task(preempt=first)
        await virtual_clock.elapse(0)
        assert releasing.is_set()
        assert dependency == [True], "preempted owner lost its teardown dependency"
        assert superseded.cancelling() == 1, (
            "preemption forwarded a second owner cancellation"
        )
        assert not first.done()
        assert not second.done()
        assert cleanup.await_count == 1, (
            "replacement cleanup overlapped its predecessor"
        )
        finish.set()
        await virtual_clock.elapse(0)
        assert first.done() and second.done()
        await asyncio.gather(first, second, return_exceptions=True)
        assert not second.cancelled()
        assert second.exception() is None
        assert calls == (2 if owner_kind == "recovery" else 1)
        assert cleanup.await_count == 2
        assert lifecycle.state is LifecycleState.CONNECTED
        assert not runtime._handoff_in_progress()
    finally:
        finish.set()
        never.set()
        tasks = [task for task in (first, second, connecting) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await lifecycle.disconnect()
        radio._conn_state = RadioConnectionState.DISCONNECTED


async def test_transport_watchdog_retains_stall_until_recovery_finishes(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-705", watchdog_timeout=0.5)
    radio._ctrl_transport = MockTransport()
    radio._conn_state = RadioConnectionState.CONNECTED
    finish = asyncio.Event()
    owner = asyncio.create_task(finish.wait())
    radio._civ_runtime._reconnect_task = owner
    reconnect = AsyncMock()
    monkeypatch.setattr(radio, "_reconnect_loop", reconnect)
    watcher = asyncio.create_task(radio_reconnect.watchdog_loop(radio))
    try:
        await virtual_clock.elapse(1.5)
        reconnect.assert_not_awaited()
        assert radio._reconnect_task is None
        finish.set()
        await virtual_clock.elapse(0.5)
        await owner
        await watcher
        reconnect.assert_awaited_once()
        assert radio._reconnect_task is not None
        await radio._reconnect_task
    finally:
        finish.set()
        for task in (owner, watcher, radio._reconnect_task):
            if task is not None:
                task.cancel()
        await asyncio.gather(owner, watcher, return_exceptions=True)
        if radio._reconnect_task is not None:
            await asyncio.gather(radio._reconnect_task, return_exceptions=True)
        radio._conn_state = RadioConnectionState.DISCONNECTED


async def test_data_watchdog_retains_stall_until_recovery_finishes(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7300")
    radio._civ_transport = MockTransport()
    radio._conn_state = RadioConnectionState.CONNECTED
    radio._last_civ_data_received = virtual_clock() - 2
    runtime = radio._civ_runtime
    finish = asyncio.Event()
    owner = asyncio.create_task(finish.wait())
    runtime._reconnect_task = owner
    recovery = AsyncMock()
    monkeypatch.setattr(runtime, "_watchdog_recover", recovery)
    monkeypatch.setattr(radio, "_send_open_close", AsyncMock())
    monkeypatch.setattr(_civ_rx, "_CIV_DATA_WATCHDOG_TIMEOUT", 0.5)
    monkeypatch.setattr(_civ_rx, "_CIV_DATA_WATCHDOG_RETRY", 0.1)
    monkeypatch.setattr(_civ_rx, "_SILENT_OPENCLOSE_DEADLINE", 0.2)
    watcher = asyncio.create_task(runtime._civ_data_watchdog_loop())
    try:
        await virtual_clock.elapse(2.0)
        recovery.assert_not_awaited()
        assert runtime._reconnect_task is owner
        finish.set()
        await _elapse_until(
            virtual_clock,
            lambda: recovery.await_count == 1,
            total=2.0,
            step=0.05,
            description="the retained CI-V stall after its owner finished",
        )
        await owner
        await watcher
        recovery.assert_awaited_once()
    finally:
        finish.set()
        tasks = [owner, watcher, runtime._reconnect_task]
        for task in tasks:
            if task is not None:
                task.cancel()
        await asyncio.gather(
            *(task for task in tasks if task is not None), return_exceptions=True
        )
        radio._conn_state = RadioConnectionState.DISCONNECTED
        radio._civ_transport = None


@pytest.mark.parametrize("interruption", ["owner", "epoch"])
async def test_data_watchdog_rechecks_ownership_after_control_probe(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
    interruption: str,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7610")
    radio._civ_transport = MockTransport()
    radio._conn_state = RadioConnectionState.CONNECTED
    radio._last_civ_data_received = virtual_clock() - 2
    radio._last_civ_send_monotonic = virtual_clock() - 1
    runtime = radio._civ_runtime
    entered, finish = asyncio.Event(), asyncio.Event()
    owner_finish = asyncio.Event()
    owner = None

    async def probe() -> None:
        entered.set()
        await finish.wait()

    monkeypatch.setattr(runtime, "_probe_control_session", probe)
    send = AsyncMock()
    monkeypatch.setattr(radio, "_send_open_close", send)
    monkeypatch.setattr(_civ_rx, "_CIV_DATA_WATCHDOG_TIMEOUT", 0.5)
    watcher = asyncio.create_task(runtime._civ_data_watchdog_loop())
    try:
        await virtual_clock.elapse(0.25)
        assert entered.is_set()
        if interruption == "owner":
            owner = asyncio.create_task(owner_finish.wait())
            runtime._reconnect_task = owner
        else:
            runtime.advance_generation("test owner replaced session during probe")
        finish.set()
        await virtual_clock.elapse(0)
        send.assert_not_awaited()
        assert not radio._civ_recovering
    finally:
        finish.set()
        owner_finish.set()
        tasks = [task for task in (watcher, owner) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        runtime._reconnect_task = None
        radio._civ_transport = None
        radio._conn_state = RadioConnectionState.DISCONNECTED


@pytest.mark.parametrize("retire_before_start", [False, True])
async def test_retired_pump_cannot_stamp_liveness_or_readiness(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
    retire_before_start: bool,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7610")
    transport = MockTransport()
    radio._civ_transport = transport
    radio._conn_state = RadioConnectionState.CONNECTED
    runtime = radio._civ_runtime
    runtime._ptt_ledger = PttReplyLedger(
        clock=virtual_clock,
        answer_window=radio._civ_get_timeout,
    )
    request = parse_civ_frame(
        build_civ_frame(radio._radio_addr, CONTROLLER_ADDR, 0x1C, 0)
    )
    owed = runtime._ptt_reply_ledger.note_dispatch(request)
    assert owed is not None
    runtime._ptt_reply_ledger.note_written(owed)
    generation = radio._civ_epoch
    provider_generation = radio._state_store.provider_generation
    if retire_before_start:
        runtime.advance_generation("test retirement before pump scheduling")
    radio._last_civ_data_received = virtual_clock() - 10
    if not retire_before_start:
        runtime.start_pump()
        await virtual_clock.elapse(0)
        runtime.advance_generation("test retirement during receive")
    else:
        radio._civ_rx_task = asyncio.create_task(
            runtime._civ_rx_loop(
                source_generation=generation,
                store_provider_generation=provider_generation,
            )
        )
    stamp = radio._last_civ_data_received
    radio._civ_stream_ready = False
    radio._civ_recovering = True
    runtime._soft_recovery_epoch = radio._civ_epoch
    routed = asyncio.Event()
    route = runtime._route_civ_frame

    async def observe_route(*args, **kwargs) -> None:
        await route(*args, **kwargs)
        routed.set()

    monkeypatch.setattr(runtime, "_route_civ_frame", observe_route)
    await virtual_clock.elapse(0.05)
    transport.queue_response(
        wrap_civ_in_udp(
            build_civ_frame(CONTROLLER_ADDR, radio._radio_addr, 0x1C, 0, b"\x00")
        )
    )
    try:
        await virtual_clock.elapse(0.05)
        assert routed.is_set(), "the retired pump did not consume the injected frame"
        assert radio._last_civ_data_received == stamp
        assert not radio._civ_stream_ready
        assert not radio.radio_ready
        assert radio._civ_recovering
        assert runtime._soft_recovery_epoch == radio._civ_epoch
        assert radio.last_valid_frame_monotonic is None
        assert owed.answered_by is not None
    finally:
        await runtime.stop_pump()
        radio._civ_transport = None
        radio._conn_state = RadioConnectionState.DISCONNECTED


@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("tail_pending", [False, True])
async def test_full_connect_sends_owed_off_before_a_stuck_initial_fetch(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
    confirmed: bool,
    tail_pending: bool,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7610")
    radio._civ_transport = MockTransport()
    radio._conn_state = RadioConnectionState.CONNECTED
    wire: list[bytes] = []
    answer = confirmed

    async def send(frame, **kwargs):
        assert kwargs["is_current"]()
        wire.append(frame)
        return CivFrame(CONTROLLER_ADDR, radio._radio_addr, 0xFB) if answer else None

    monkeypatch.setattr(radio, "_send_civ_raw", send)
    monkeypatch.setattr(
        radio,
        "read_transmit_state",
        AsyncMock(return_value=TxStateReading(value=None, failure="timeout")),
    )
    # The authority reads ``time.monotonic()`` for its retry deadline: put it on
    # the virtual clock so the OFF retry follows the same time as the loop.
    virtual_clock.scope_to(monkeypatch, managed_tx_authority)
    # Start from a whole second and step by a binary fraction: ``retry_due - now``
    # is then exact, so a due retry is never a few ulps short of due while the
    # loop's own timer already counts as expired.
    start = virtual_clock()
    await virtual_clock.elapse(math.ceil(start) - start)
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    radio._managed_tx_composition = composition
    await composition.bind_state_store(radio._state_store)
    forced = await composition.authority.submit_force_off()
    await forced.wait_settlement()
    assert composition.authority.snapshot_nowait().state.release_required
    assert wire == []
    entered, finish = asyncio.Event(), asyncio.Event()
    off_at_fetch: list[bytes] = []

    async def stuck_fetch() -> None:
        off_at_fetch.extend(wire)
        entered.set()
        await finish.wait()

    monkeypatch.setattr(radio, "_fetch_initial_state", stuck_fetch)
    monkeypatch.setattr(radio, "_scope_session_ready", AsyncMock())
    radio._connect_tail_pending = tail_pending
    completion = asyncio.create_task(radio._complete_connect())
    try:
        await _elapse_until(
            virtual_clock,
            completion.done if tail_pending else entered.is_set,
            total=2.0,
            step=0.0625,
            description="full-connect initial fetch",
        )
        off = radio._commands.ptt_off(to_addr=radio._radio_addr)
        if tail_pending:
            await completion
            assert not entered.is_set()
            assert off in wire, "waiting for initial readiness must not defer the OFF"
        else:
            assert not completion.done()
            assert off in off_at_fetch, "the owed OFF was not sent before the fetch"
        assert all(parse_civ_frame(frame).data != b"\x01" for frame in wire)
        assert (
            composition.authority.snapshot_nowait().state.release_required
            is not confirmed
        )
        if not confirmed:
            before = wire.count(off)
            await _elapse_until(
                virtual_clock,
                lambda: wire.count(off) > before,
                total=3.0,
                step=0.0625,
                description="retry of the unconfirmed OFF",
            )
            assert composition.authority.snapshot_nowait().state.release_required
        finish.set()
        await completion
    finally:
        completion.cancel()
        await asyncio.gather(completion, return_exceptions=True)
        answer = True
        await radio._arm_managed_tx()
        cleanup = await composition.authority.submit_force_off()
        await cleanup.wait_settlement()
        await composition.authority.close()
        radio._conn_state = RadioConnectionState.DISCONNECTED


async def test_full_connect_replaces_the_retired_pump(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-705", auto_reconnect=False)
    runtime = radio._civ_runtime
    radio._civ_transport = MockTransport()
    runtime.start_pump()
    await virtual_clock.elapse(0)
    retired = radio._civ_rx_task
    assert retired is not None and not retired.done()
    radio._ctrl_transport = ConnectMockTransport()
    replacement = ConnectMockTransport()
    phase = radio._control_phase
    sockets = [_FakeSocket(("127.0.0.1", port)) for port in (50002, 50003)]
    allocated = iter(sockets)
    monkeypatch.setattr(
        _control_phase,
        "_socket",
        SimpleNamespace(AF_INET=2, SOCK_DGRAM=2, socket=lambda *_: next(allocated)),
    )
    monkeypatch.setattr(phase, "_resolve_local_bind_host", lambda: "127.0.0.1")
    monkeypatch.setattr(
        phase, "_wait_for_packet", AsyncMock(return_value=_build_login_response())
    )
    monkeypatch.setattr(phase, "_receive_guid", AsyncMock(return_value=None))
    monkeypatch.setattr(phase, "_receive_civ_port", AsyncMock(return_value=50002))
    for name in (
        "_send_token_ack",
        "_send_conninfo",
        "_send_open_close",
        "_flush_queue",
    ):
        monkeypatch.setattr(phase, name, AsyncMock())
    monkeypatch.setattr(phase, "_start_token_renewal", lambda: None)
    monkeypatch.setattr(
        radio, "probe_connection_identity", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(runtime, "start_worker", lambda: None)
    monkeypatch.setattr(runtime, "start_data_watchdog", lambda: None)
    monkeypatch.setattr(transport_module, "IcomCivTransport", lambda: replacement)
    task = asyncio.create_task(phase._connect_once())
    try:
        await _elapse_until(
            virtual_clock,
            task.done,
            total=2.0,
            step=0.05,
            description="full connect",
        )
        await task
        assert retired.done()
        assert radio._civ_rx_task is not retired
        assert runtime._active_rx_source_generation == radio._civ_epoch
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runtime.stop_pump()
        for sock in sockets:
            sock.close()
        radio._civ_transport = None
        radio._conn_state = RadioConnectionState.DISCONNECTED
