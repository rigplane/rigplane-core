# mypy: disable-error-code=untyped-decorator
"""Tests for the external Hamlib ``rigctld`` client backend."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import fake_rigctld
import rigplane.core.radio_protocol as canonical_radio_protocol
from fake_rigctld import FakeRigctldBehavior, FakeRigctldServer, FakeRigctldState
from rigplane.core.radio_protocol import (
    provider_meter_calibrations,
    provider_preamp_values,
)
from rigplane.backends.config import RigctldBackendConfig
from rigplane.backends.factory import create_radio
from rigplane.backends.rigctld_client import RigctldClientRadio, RigctldTransport
from rigplane.backends.rigctld_client.radio import (
    RigctldClientObservationPoller,
    _float_to_level_255,
    _level_255_to_float,
    _parse_swr,
    _preamp_db_to_level,
    _preamp_level_to_db,
)
from rigplane.backends.rigctld_client.observations import (
    RigctldClientObservationAdapter,
    build_external_rigctld_acquisition_profile,
)
from rigplane.backends.rigctld_client.transport import (
    DumpStateBlock,
    RigctldControlSupport,
    RigctldLevelSupport,
    parse_dump_state_control_support,
    parse_dump_state_level_support,
    parse_dump_state_preamp_values,
)
from rigplane.core.capabilities import CAP_FILTER_WIDTH_READBACK
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.exceptions import CommandError
from rigplane.exceptions import ConnectionError as RadioConnectionError
from rigplane.exceptions import TimeoutError as RadioTimeoutError
from rigplane.runtime.managed_tx_authority import ManagedTxAuthority
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.runtime.managed_tx_config import ManagedTxTotConfigStore
from rigplane.runtime.managed_tx_effect_lane import ManagedTxEffectLane, WriteCheck
from rigplane.runtime.managed_tx_fence import TxAbortFence
from rigplane.runtime.managed_tx_state import (
    AbortOperation,
    ActuationOperation,
    ActuationResult,
    EffectToken,
    ManagedTxEffect,
)
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web.server import WebConfig, WebServer
from testkit.test_sim_ftx1_send_cw_text import _request


def test_supports_command_gates_vfo_operations_on_observed_provider_support() -> None:
    radio = RigctldClientRadio(host="127.0.0.1", port=4532)

    assert radio.supports_command("get_freq")
    assert not radio.supports_command("get_vfo_slot")
    assert not radio.supports_command("set_vfo_slot")
    assert not radio.supports_command("unknown_operation")

    radio._vfo_supported = True
    assert radio.supports_command("get_vfo_slot")
    assert radio.supports_command("set_vfo_slot")


async def test_transport_connect_query_and_close() -> None:
    async with FakeRigctldServer() as server:
        transport = RigctldTransport(host=server.host, port=server.port)

        await transport.connect()
        try:
            assert transport.connected
            assert await transport.query("f", response_lines=1) == ["14074000"]
            assert transport.connected
        finally:
            await transport.close()

        assert not transport.connected


async def test_transport_serializes_requests() -> None:
    behavior = FakeRigctldBehavior(command_delays={"f": 0.02})

    async with FakeRigctldServer(behavior=behavior) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        await transport.connect()
        try:
            results = await asyncio.gather(
                transport.query("f", response_lines=1),
                transport.query("t", response_lines=1),
            )
        finally:
            await transport.close()

    assert results == [["14074000"], ["0"]]
    assert server.commands_seen == ["f", "t"]


async def test_transport_timeout_eof_malformed_and_negative_rprt() -> None:
    timeout_behavior = FakeRigctldBehavior(command_delays={"f": 0.2})
    async with FakeRigctldServer(behavior=timeout_behavior) as server:
        transport = RigctldTransport(
            host=server.host,
            port=server.port,
        )
        await transport.connect()
        # Shorten only the read budget; the connect above must use the
        # default timeout so a loaded runner cannot fail the handshake.
        transport.timeout = 0.01
        try:
            with pytest.raises(RadioTimeoutError, match="timed out"):
                await transport.query("f", response_lines=1)
        finally:
            await transport.close()

    eof_behavior = FakeRigctldBehavior(disconnect_commands={"f"})
    async with FakeRigctldServer(behavior=eof_behavior) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        await transport.connect()
        try:
            with pytest.raises(RadioConnectionError, match="closed"):
                await transport.query("f", response_lines=1)
        finally:
            await transport.close()

    malformed_behavior = FakeRigctldBehavior(malformed_responses={"F": b"nope\n"})
    async with FakeRigctldServer(behavior=malformed_behavior) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        await transport.connect()
        try:
            with pytest.raises(CommandError, match="malformed"):
                await transport.command("F 14074000")
        finally:
            await transport.close()

    unsupported_behavior = FakeRigctldBehavior(unsupported_commands={"F"})
    async with FakeRigctldServer(behavior=unsupported_behavior) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        await transport.connect()
        try:
            with pytest.raises(CommandError, match="unsupported"):
                await transport.command("F 14074000")
        finally:
            await transport.close()

    unsupported_query = FakeRigctldBehavior(unsupported_commands={"m"})
    async with FakeRigctldServer(behavior=unsupported_query) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        await transport.connect()
        try:
            with pytest.raises(CommandError, match="unsupported"):
                await transport.query("m", response_lines=2)
        finally:
            await transport.close()


@pytest.mark.parametrize("code", [0, -1, -5, -6, -8, -37, 1])
async def test_transport_command_accepts_only_rprt_zero_and_preserves_failure_code(
    code: int,
) -> None:
    behavior = FakeRigctldBehavior(
        malformed_responses={"F": f"RPRT {code}\n".encode("ascii")}
    )
    async with FakeRigctldServer(behavior=behavior) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        await transport.connect()
        try:
            if code == 0:
                await transport.command("F 14074000")
            else:
                with pytest.raises(CommandError) as exc_info:
                    await transport.command("F 14074000")
                assert exc_info.value.command == "F 14074000"
                assert exc_info.value.code == code
            assert transport.connected
        finally:
            await transport.close()


class _ExchangeStream:
    def __init__(self, phase: str = "read", *, hold_close: bool = False) -> None:
        self.phase = phase
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.close_entered = asyncio.Event()
        self.close_release = asyncio.Event()
        if not hold_close:
            self.close_release.set()
        self.responses: asyncio.Queue[bytes | Exception] = asyncio.Queue()
        self.cancel_on_entry: asyncio.Task | None = None
        self.writes: list[bytes] = []
        self.written: asyncio.Queue[bytes] = asyncio.Queue()
        self.closes = 0
        self.reads = 0
        self.stale_reads = 0

    def _enter(self) -> None:
        self.entered.set()
        if self.cancel_on_entry is not None:
            self.cancel_on_entry.cancel("cancel exchange")

    async def read(self, size: int) -> bytes:
        self.stale_reads += 1
        if self.phase == "stale":
            self._enter()
            await self.release.wait()
        raise TimeoutError

    async def readline(self) -> bytes:
        self.reads += 1
        if self.phase == "resync" and self.reads == 1:
            return b"stray\n"
        self._enter()
        response = await self.responses.get()
        if isinstance(response, Exception):
            raise response
        return response

    def write(self, data: bytes) -> None:
        self.writes.append(data)
        self.written.put_nowait(data)

    async def drain(self) -> None:
        if self.phase == "write":
            self._enter()
            await self.release.wait()

    def is_closing(self) -> bool:
        return bool(self.closes)

    def close(self) -> None:
        self.closes += 1

    async def wait_closed(self) -> None:
        self.close_entered.set()
        await self.close_release.wait()


async def _connect_exchange(
    monkeypatch: pytest.MonkeyPatch, *streams: _ExchangeStream
) -> RigctldTransport:
    available = iter(streams)

    async def connect(*args: object) -> tuple[_ExchangeStream, _ExchangeStream]:
        stream = next(available)
        return stream, stream

    monkeypatch.setattr(asyncio, "open_connection", connect)
    transport = RigctldTransport(host="127.0.0.1")
    await transport.connect()
    return transport


async def _finish_exchanges(
    transport: RigctldTransport,
    streams: tuple[_ExchangeStream, ...],
    tasks: list[asyncio.Task],
) -> None:
    for stream in streams:
        stream.release.set()
        stream.close_release.set()
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 1)
    await asyncio.wait_for(transport.close(), 1)


def _stale_drain_cell(transport: RigctldTransport) -> dict[str, int]:
    """In-flight ``_drain_stale`` counter for one transport (MOR-4075).

    The shared ``VirtualClock`` freezes this loop's timers, so the 1 ms
    ``wait_for`` inside ``_drain_stale`` only expires via ``elapse``. The
    counter observes readiness: the driver steps time only while a drain is
    genuinely parked. The wrapper calls the real drain; nothing is bypassed.
    """
    cell = getattr(transport, "_rt_stale_drain_cell", None)
    if cell is not None:
        return cell
    real_drain = transport._drain_stale
    cell = {"depth": 0}

    async def tracked_drain(*args: Any, **kwargs: Any) -> None:
        cell["depth"] += 1
        try:
            await real_drain(*args, **kwargs)
        finally:
            cell["depth"] -= 1

    transport._drain_stale = tracked_drain  # type: ignore[method-assign]
    transport._rt_stale_drain_cell = cell  # type: ignore[attr-defined]
    return cell


async def _drain_driven_await(
    task: asyncio.Task,
    transport: RigctldTransport,
    virtual_clock: VirtualClock,
    *,
    description: str,
) -> Any:
    """Await *task* on a frozen loop, firing each parked stale-drain timer.

    One ``elapse`` step per parked drain; response reads carry multi-second
    bounds a 0.01 step cannot fire, and pure event waits need no step at all.
    The shared ``await_until`` real deadline is the fail-fast bound, and the
    task's own result or exception propagates unchanged.
    """
    cell = _stale_drain_cell(transport)
    while not task.done():
        await await_until(
            lambda: task.done() or cell["depth"] > 0,
            description=description,
        )
        if not task.done():
            await virtual_clock.elapse(0.01)
    return await task


async def _drain_driven_until(
    condition: Callable[[], bool],
    transport: RigctldTransport,
    virtual_clock: VirtualClock,
    *,
    description: str,
) -> None:
    """Wait for a real event on a frozen loop, same drain driving as above."""
    cell = _stale_drain_cell(transport)
    while not condition():
        await await_until(
            lambda: condition() or cell["depth"] > 0,
            description=description,
        )
        if not condition():
            await virtual_clock.elapse(0.01)


async def _exchange_progress(task: asyncio.Task, entered: asyncio.Event) -> None:
    waiter = asyncio.create_task(entered.wait())
    try:
        await asyncio.wait(
            (task, waiter), timeout=1, return_when=asyncio.FIRST_COMPLETED
        )
        if task.done():
            await task
        assert entered.is_set(), "request did not reach the intended exchange boundary"
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.timeout(30)
@pytest.mark.parametrize("active_kind", ["query", "command"])
async def test_urgent_exchange_preserves_active_frame_and_each_fifo(
    active_kind: str, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    stream = _ExchangeStream()
    transport = await _connect_exchange(monkeypatch, stream)
    radio = RigctldClientRadio(host="127.0.0.1", transport=transport)
    active = (
        transport.query("f", response_lines=1)
        if active_kind == "query"
        else transport.command("F 1")
    )
    tasks = [asyncio.create_task(active)]
    try:
        await _exchange_progress(tasks[0], stream.entered)
        first = b"f\n" if active_kind == "query" else b"F 1\n"
        assert await stream.written.get() == first
        tasks.extend(
            asyncio.create_task(transport.command(command))
            for command in ("F 2", "F 3")
        )
        tasks.append(
            asyncio.create_task(
                radio.actuate(
                    EffectToken(7, 3, "off"),
                    ActuationOperation.FORCE_RECEIVE,
                    is_current=lambda: True,
                )
            )
        )
        tasks.append(asyncio.create_task(transport.command("F 9", urgent=True)))
        await asyncio.sleep(0)
        for task in tasks[1:]:
            if task.done():
                await task
        assert stream.writes == [first], "urgent interleaved an active exchange"
        stream.responses.put_nowait(
            b"14074000\n" if active_kind == "query" else b"RPRT 0\n"
        )
        await asyncio.wait_for(tasks[0], 1)
        tasks.append(asyncio.create_task(transport.command("F 4")))
        # MOR-2862: the confirmed unkey reads ``t`` back within its own
        # urgent admission class. ``F 9`` queued at FORCE_RELEASE before
        # the read arrived, so it keeps its boundary; ordinary ``F 2``/
        # ``F 3``/``F 4`` still wait behind both.
        expected_order = [
            b"T 0\n",
            b"F 9\n",
            b"t\n",
            b"F 2\n",
            b"F 3\n",
            b"F 4\n",
        ]
        expected_replies = [
            b"RPRT 0\n",
            b"RPRT 0\n",
            b"0\n",
            b"RPRT 0\n",
            b"RPRT 0\n",
            b"RPRT 0\n",
        ]
        actual_order = []
        for expected_write, expected_reply in zip(
            expected_order, expected_replies, strict=True
        ):
            actual_order.append(await asyncio.wait_for(stream.written.get(), 1))
            stream.responses.put_nowait(expected_reply)
        await asyncio.wait_for(asyncio.gather(*tasks), 1)
        assert actual_order == expected_order, (
            "urgent release lost the next exchange boundary"
        )
    finally:
        await _finish_exchanges(transport, (stream,), tasks)


@pytest.mark.timeout(30)
@pytest.mark.parametrize("after_grant", [False, True], ids=["queued", "granted"])
@pytest.mark.parametrize("urgent", [False, True], ids=["normal", "urgent"])
async def test_cancelled_admission_releases_only_its_reservation(
    after_grant: bool,
    urgent: bool,
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    stream = _ExchangeStream()
    transport = await _connect_exchange(monkeypatch, stream)
    owner = transport._exchange()
    await owner.__aenter__()
    released = False
    tasks = []
    try:
        tasks.append(asyncio.create_task(transport.command("T 1", urgent=urgent)))
        await asyncio.sleep(0)
        if tasks[0].done():
            await tasks[0]
        tasks.append(asyncio.create_task(transport.command("T 0")))
        await asyncio.sleep(0)
        if after_grant:
            await owner.__aexit__(None, None, None)
            released = True
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(tasks[0], 1)
        if not released:
            await owner.__aexit__(None, None, None)
            released = True
        assert stream.closes == 0 and transport.connected, (
            "admission cancellation retired a healthy connection"
        )
        assert await asyncio.wait_for(stream.written.get(), 1) == b"T 0\n"
        stream.responses.put_nowait(b"RPRT 0\n")
        await asyncio.wait_for(tasks[1], 1)
        assert stream.writes == [b"T 0\n"]
    finally:
        if not released:
            await owner.__aexit__(None, None, None)
        await _finish_exchanges(transport, (stream,), tasks)


@pytest.mark.timeout(30)
@pytest.mark.parametrize("failure", ["false", "raises"])
async def test_write_currency_is_checked_after_stale_drain(
    failure: str, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    stream = _ExchangeStream()
    transport = await _connect_exchange(monkeypatch, stream)
    entered, release = asyncio.Event(), asyncio.Event()
    current = [True]
    drain = transport._drain_stale

    async def delayed_drain(*args) -> None:
        entered.set()
        await release.wait()
        await drain(*args)

    def is_current() -> bool:
        if not current[0] and failure == "raises":
            raise ValueError("currency unavailable")
        return current[0]

    monkeypatch.setattr(transport, "_drain_stale", delayed_drain)
    tasks = []
    try:
        tasks.append(
            asyncio.create_task(transport.command("T 1", is_current=is_current))
        )
        await _exchange_progress(tasks[0], entered)
        current[0] = False
        release.set()
        with pytest.raises((CommandError, ValueError)):
            await asyncio.wait_for(tasks[0], 1)
        assert stream.writes == [] and stream.closes == 0 and transport.connected
    finally:
        release.set()
        await _finish_exchanges(transport, (stream,), tasks)


@pytest.mark.timeout(30)
async def test_managed_actuator_forwards_live_currency_to_final_write(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    stream = _ExchangeStream()
    transport = await _connect_exchange(monkeypatch, stream)
    radio = RigctldClientRadio(host="127.0.0.1", transport=transport)
    entered, release = asyncio.Event(), asyncio.Event()
    current, tasks = [True], []
    drain = transport._drain_stale

    async def delayed_drain(*args) -> None:
        entered.set()
        await release.wait()
        await drain(*args)

    monkeypatch.setattr(transport, "_drain_stale", delayed_drain)
    stream.responses.put_nowait(b"RPRT 0\n")
    try:
        assert callable(radio.actuate)
        lane = ManagedTxEffectLane(radio, clock=virtual_clock)
        tasks.append(
            asyncio.create_task(
                lane.settle(
                    ManagedTxEffect(ActuationOperation.PTT_ON, EffectToken(7, 3, "on")),
                    deadline_monotonic=virtual_clock.now + 3,
                    is_current=lambda: current[0],
                )
            )
        )
        await _exchange_progress(tasks[0], entered)
        current[0] = False
        release.set()
        result = await asyncio.wait_for(tasks[0], 1)
        assert stream.writes == [] and stream.closes == 0 and transport.connected, (
            "managed actuator wrote after currency invalidation"
        )
        assert result.result is ActuationResult.UNCERTAIN
    finally:
        release.set()
        await _finish_exchanges(transport, (stream,), tasks)


@pytest.mark.timeout(30)
async def test_tokened_queue_cannot_retarget_or_drain_replacement(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    old, replacement = _ExchangeStream(), _ExchangeStream()
    transport = await _connect_exchange(monkeypatch, old, replacement)
    owner = transport._exchange()
    await owner.__aenter__()
    released = False
    tasks = []
    try:
        tasks.append(
            asyncio.create_task(transport.command("T 1", is_current=lambda: True))
        )
        await asyncio.sleep(0)
        if tasks[0].done():
            await tasks[0]
        await transport.close()
        await transport.connect()
        await owner.__aexit__(None, None, None)
        released = True
        with pytest.raises(CommandError):
            await asyncio.wait_for(tasks[0], 1)
        assert old.writes == replacement.writes == []
        assert replacement.stale_reads == replacement.reads == replacement.closes == 0
        assert transport.connected
        replacement.responses.put_nowait(b"RPRT 0\n")
        await transport.command("T 0")
        assert replacement.writes == [b"T 0\n"]
    finally:
        if not released:
            await owner.__aexit__(None, None, None)
        await _finish_exchanges(transport, (old, replacement), tasks)


@pytest.mark.timeout(30)
async def test_tokened_write_cannot_cross_replacement_during_drain(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    old, replacement = _ExchangeStream(), _ExchangeStream()
    transport = await _connect_exchange(monkeypatch, old)
    entered, release = asyncio.Event(), asyncio.Event()
    drain = transport._drain_stale
    tasks = []

    async def delayed_drain(*args) -> None:
        entered.set()
        await release.wait()
        await drain(*args)

    monkeypatch.setattr(transport, "_drain_stale", delayed_drain)
    old.responses.put_nowait(b"RPRT 0\n")
    try:
        tasks.append(
            asyncio.create_task(transport.command("T 1", is_current=lambda: True))
        )
        await _exchange_progress(tasks[0], entered)
        # Controlled identity test: leave the captured old writer writable.
        # Closing it would mask a missing final identity check; this is not
        # a physical connection-lifecycle simulation.
        transport._reader, transport._writer = replacement, replacement
        release.set()
        refusal = None
        try:
            await asyncio.wait_for(tasks[0], 1)
        except CommandError as error:
            refusal = error
        assert old.writes == replacement.writes == [], (
            "managed write escaped the replaced connection boundary"
        )
        assert refusal is not None
        assert replacement.stale_reads == replacement.reads == replacement.closes == 0
        assert transport.connected
        replacement.responses.put_nowait(b"RPRT 0\n")
        await transport.command("T 0")
        assert replacement.writes == [b"T 0\n"]
    finally:
        release.set()
        await _finish_exchanges(transport, (old, replacement), tasks)
        old.close()


@pytest.mark.parametrize("operation", list(ActuationOperation), ids=lambda op: op.value)
@pytest.mark.parametrize(
    "reply",
    [b"RPRT 0\n", b"RPRT -6\n", b"RPRT -9\n", b"malformed\n"],
    ids=["accepted", "io_error", "refused", "malformed"],
)
async def test_managed_actuator_uses_canonical_rigctld_outcomes(
    operation: ActuationOperation, reply: bytes
) -> None:
    on = operation is not ActuationOperation.FORCE_RECEIVE
    command = "T 1" if on else "T 0"
    behavior = FakeRigctldBehavior(malformed_responses={command: reply})
    async with FakeRigctldServer(behavior=behavior) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        radio = RigctldClientRadio(host=server.host, transport=transport)
        await transport.connect()
        try:
            assert callable(radio.actuate)
            lane = ManagedTxEffectLane(radio)
            effect = ManagedTxEffect(operation, EffectToken(7, 3, "attempt"))
            result = await lane.settle(
                effect, deadline_monotonic=asyncio.get_running_loop().time() + 3
            )
            expected = (
                ActuationResult.ACCEPTED
                if reply == b"RPRT 0\n"
                else ActuationResult.UNCERTAIN
            )
            assert result.result is expected
            if operation is ActuationOperation.FORCE_RECEIVE:
                # An I/O error on the daemon's side may mean the rig never got
                # it; an unreadable status comes from a daemon that took it.
                assert result.delivered is (reply != b"RPRT -6\n")
            # MOR-2862: a confirmed FORCE_RECEIVE also reads ``t`` back.
            expected_commands = (
                ["T 0", "t"]
                if operation is ActuationOperation.FORCE_RECEIVE
                and reply == b"RPRT 0\n"
                else [command]
            )
            assert server.commands_seen == expected_commands
        finally:
            await transport.close()


@pytest.mark.parametrize("on", [True, False])
async def test_a_command_the_daemon_does_not_answer_counts_as_sent(on: bool) -> None:
    behavior = FakeRigctldBehavior(silent_commands={"T 1" if on else "T 0"})
    async with FakeRigctldServer(behavior=behavior) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        radio = RigctldClientRadio(host=server.host, transport=transport)
        await transport.connect()
        check = WriteCheck(ready=lambda: True, holds=lambda: True)
        operation = (
            ActuationOperation.PTT_ON if on else ActuationOperation.FORCE_RECEIVE
        )
        attempt = asyncio.create_task(
            radio.actuate(EffectToken(7, 3, "attempt"), operation, is_current=check)
        )
        try:
            await await_until(
                lambda: bool(server.commands_seen),
                timeout=5.0,
                description="the daemon has the command",
            )
            assert check.written
            assert not attempt.done()
        finally:
            attempt.cancel()
            await asyncio.gather(attempt, return_exceptions=True)
            await transport.close()


async def _actuate_force_receive(
    server: FakeRigctldServer,
    *,
    timeout: float = 5.0,
) -> ActuationResult:
    transport = RigctldTransport(host=server.host, port=server.port, timeout=timeout)
    radio = RigctldClientRadio(host=server.host, transport=transport)
    await transport.connect()
    try:
        return await radio.actuate(
            EffectToken(7, 3, "unkey"),
            ActuationOperation.FORCE_RECEIVE,
            is_current=lambda: True,
        )
    finally:
        await transport.close()


async def test_force_receive_confirms_the_unkey_with_a_ptt_readback() -> None:
    """MOR-2862: the same actuation reads ``t`` back after ``T 0``; only a
    read that says receive confirms the release."""
    state = fake_rigctld.FakeRigctldState(ptt=1)
    async with FakeRigctldServer(state=state) as server:
        result = await _actuate_force_receive(server)

    assert result is ActuationResult.ACCEPTED
    assert server.commands_seen == ["T 0", "t"]
    assert state.ptt == 0


async def test_force_receive_readback_saying_tx_is_uncertain() -> None:
    behavior = FakeRigctldBehavior(malformed_responses={"t": b"1\n"})
    async with FakeRigctldServer(behavior=behavior) as server:
        result = await _actuate_force_receive(server)

    assert result is ActuationResult.UNCERTAIN
    assert server.commands_seen == ["T 0", "t"]


async def test_force_receive_readback_timeout_is_uncertain() -> None:
    behavior = FakeRigctldBehavior(command_delays={"t": 5})
    async with FakeRigctldServer(behavior=behavior) as server:
        result = await _actuate_force_receive(server, timeout=0.2)

    assert result is ActuationResult.UNCERTAIN
    assert server.commands_seen == ["T 0", "t"]


async def test_force_receive_malformed_readback_is_uncertain() -> None:
    behavior = FakeRigctldBehavior(malformed_responses={"t": b"zig\n"})
    async with FakeRigctldServer(behavior=behavior) as server:
        result = await _actuate_force_receive(server)

    assert result is ActuationResult.UNCERTAIN
    assert server.commands_seen == ["T 0", "t"]


@pytest.mark.timeout(30)
async def test_controlled_authority_replacement_keeps_debt_after_late_on_rprt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    entered, release, late_settled = (asyncio.Event() for _ in range(3))
    write_response = fake_rigctld._write_response

    async def delayed_response(writer, data: bytes) -> None:
        if data == b"RPRT 0\n" and not entered.is_set():
            entered.set()
            await release.wait()
            try:
                await write_response(writer, data)
            finally:
                late_settled.set()
        else:
            await write_response(writer, data)

    monkeypatch.setattr(fake_rigctld, "_write_response", delayed_response)
    behavior = FakeRigctldBehavior(malformed_responses={"T 0": b"RPRT -6\n"})
    async with FakeRigctldServer(behavior=behavior) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        radio = RigctldClientRadio(host=server.host, transport=transport)
        await transport.connect()
        managed, tasks = None, []
        try:
            assert callable(radio.actuate)
            managed = ManagedTxAuthority(
                ManagedTxEffectLane(radio, clock=virtual_clock),
                ManagedTxTotConfigStore(tmp_path / "tot.json"),
                TxAbortFence(),
                provider_generation=7,
                clock=virtual_clock,
            )
            await managed._stop_scheduler(managed._scheduler_task)
            tasks.append(asyncio.create_task(managed.transmit_on()))
            await _drain_driven_until(
                lambda: entered.is_set() or tasks[0].done(),
                transport,
                virtual_clock,
                description="the T 1 write reaching the fake server",
            )
            if tasks[0].done():
                await tasks[0]
            assert entered.is_set(), (
                "request did not reach the intended exchange boundary"
            )
            assert server.commands_seen == ["T 1"]
            displacing = asyncio.create_task(managed.force_off())
            tasks.append(displacing)
            await _drain_driven_await(
                displacing,
                transport,
                virtual_clock,
                description="force_off displacing the held transmit",
            )
            await _drain_driven_await(
                tasks[0],
                transport,
                virtual_clock,
                description="the displaced transmit settling UNCERTAIN",
            )
            assert (await managed.snapshot()).state.release_required
            await transport.connect()
            await managed.provider_unavailable()
            available = asyncio.create_task(managed.provider_available(8))
            tasks.append(available)
            await _drain_driven_await(
                available,
                transport,
                virtual_clock,
                description="the provider retry writing T 0",
            )
            before = (await managed.snapshot()).state
            assert before.release_required
            assert before.last_actuation.result is ActuationResult.UNCERTAIN
            release.set()
            await await_until(
                late_settled.is_set,
                description="the late RPRT 0 reaching the retired socket",
            )
            assert (await managed.snapshot()).state == before
            behavior.malformed_responses.clear()
            releasing = asyncio.create_task(managed.force_off())
            tasks.append(releasing)
            await _drain_driven_await(
                releasing,
                transport,
                virtual_clock,
                description="the owed release writing T 0 with t readback",
            )
            assert server.commands_seen == ["T 1", "T 0", "T 0", "t"]
            assert not (await managed.snapshot()).state.release_required
        finally:
            release.set()
            behavior.malformed_responses.clear()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 1)
            if managed is not None:
                await transport.connect()
                settling = asyncio.create_task(managed.force_off())
                await _drain_driven_await(
                    settling,
                    transport,
                    virtual_clock,
                    description="the cleanup force_off settling",
                )
                await managed.close()
            await transport.close()


@pytest.mark.parametrize("operation", list(AbortOperation), ids=lambda op: op.value)
async def test_rigctld_unsupported_abort_does_not_emit_a_command(
    operation: AbortOperation, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = _ExchangeStream()
    transport = await _connect_exchange(monkeypatch, stream)
    radio = RigctldClientRadio(host="127.0.0.1", transport=transport)
    try:
        result = await radio.actuate(
            EffectToken(7, 3, "abort"), operation, is_current=lambda: True
        )
        assert result is ActuationResult.REJECTED and stream.writes == []
    finally:
        await transport.close()


@pytest.mark.timeout(30)
async def test_authority_canonical_rigctld_release_precedes_unrelated_cleanup(
    tmp_path: Path, virtual_clock: VirtualClock
) -> None:
    async with FakeRigctldServer() as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        radio = RigctldClientRadio(host=server.host, transport=transport)
        await transport.connect()
        managed = None
        finish_cleanup = asyncio.Event()
        try:
            assert callable(radio.actuate)
            fence = TxAbortFence()
            fence.register(fence.issue(), finish_cleanup.wait)
            managed = ManagedTxAuthority(
                ManagedTxEffectLane(radio, clock=virtual_clock),
                ManagedTxTotConfigStore(tmp_path / "tot.json"),
                fence,
                provider_generation=7,
                clock=virtual_clock,
            )
            await managed._stop_scheduler(managed._scheduler_task)
            transmitting = asyncio.create_task(managed.transmit_on())
            await _drain_driven_await(
                transmitting,
                transport,
                virtual_clock,
                description="transmit_on writing T 1",
            )
            assert server.commands_seen == ["T 1"]
            assert (await managed.snapshot()).state.release_required
            releasing = asyncio.create_task(managed.force_off())
            await _drain_driven_await(
                releasing,
                transport,
                virtual_clock,
                description="force_off writing T 0 with t readback",
            )
            state = (await managed.snapshot()).state
            assert server.commands_seen == ["T 1", "T 0", "t"]
            assert not finish_cleanup.is_set() and not state.release_required
            assert state.last_actuation.operation is ActuationOperation.FORCE_RECEIVE
            assert state.last_actuation.result is ActuationResult.ACCEPTED
            # MOR-4352: the daemon protocol has no abort form, so
            # ``abort_applicable`` is False for every AbortOperation and
            # STOP_CW is never scheduled -- no abortError for an abort
            # this backend cannot even express.
            assert state.abort_errors == ()
        finally:
            finish_cleanup.set()
            if managed is not None:
                settling = asyncio.create_task(managed.force_off())
                await _drain_driven_await(
                    settling,
                    transport,
                    virtual_clock,
                    description="the cleanup force_off settling",
                )
                await managed.close()
            await transport.close()


@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    ("operation", "phase"),
    [
        ("command", "read"),
        ("query", "read"),
        ("command", "stale"),
        ("query", "stale"),
        ("command", "resync"),
        ("command", "write"),
    ],
)
async def test_cancelled_exchange_quarantines_before_close_barrier(
    operation: str,
    phase: str,
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    stream = _ExchangeStream(phase, hold_close=True)
    replacement = _ExchangeStream()
    transport = await _connect_exchange(monkeypatch, stream, replacement)
    notifications = []

    def advance() -> int:
        notifications.append((transport.connected, stream.closes))
        if phase == "write":
            raise RuntimeError("callback failed")
        return len(notifications)

    transport.bind_provider_generation(advance=advance)
    request = (
        transport.query("f", response_lines=1)
        if operation == "query"
        else transport.command("T 1")
    )
    tasks = [asyncio.create_task(request)]
    stream.cancel_on_entry = tasks[0]
    try:
        await asyncio.wait_for(stream.entered.wait(), 1)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(tasks[0], 1)
        expected_write = b"f\n" if operation == "query" else b"T 1\n"
        assert stream.writes == ([] if phase == "stale" else [expected_write])
        assert stream.closes == 1 and not transport.connected
        assert notifications == [(False, 1)]
        assert not stream.close_entered.is_set()
        finish = transport.connect() if operation == "query" else transport.close()
        tasks.append(asyncio.create_task(finish))
        await asyncio.wait_for(stream.close_entered.wait(), 1)
        assert not tasks[-1].done()
        tasks[-1].cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(tasks[-1], 1)
        assert transport._writer is stream and not transport.connected
        stream.close_entered.clear()
        finish = transport.connect() if operation == "query" else transport.close()
        tasks.append(asyncio.create_task(finish))
        await asyncio.wait_for(stream.close_entered.wait(), 1)
        assert not tasks[-1].done()
        stream.close_release.set()
        await asyncio.wait_for(tasks[-1], 1)
        assert stream.closes == 1 and notifications == [(False, 1)]
        if operation == "query":
            assert transport._writer is replacement and transport.connected
    finally:
        await _finish_exchanges(transport, (stream, replacement), tasks)


@pytest.mark.timeout(30)
async def test_cancelled_lock_waiter_keeps_active_exchange(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    stream = _ExchangeStream()
    transport = await _connect_exchange(monkeypatch, stream)
    tasks = [asyncio.create_task(transport.command("T 1"))]
    queued = asyncio.Event()

    async def second() -> None:
        queued.set()
        await transport.command("T 0")

    try:
        await asyncio.wait_for(stream.entered.wait(), 1)
        tasks.append(asyncio.create_task(second()))
        await asyncio.wait_for(queued.wait(), 1)
        tasks[-1].cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(tasks[-1], 1)
        assert transport.connected and stream.closes == 0
        assert stream.writes == [b"T 1\n"]
        stream.responses.put_nowait(b"RPRT 0\n")
        await asyncio.wait_for(tasks[0], 1)
        assert transport.connected
    finally:
        await _finish_exchanges(transport, (stream,), tasks)


@pytest.mark.timeout(30)
@pytest.mark.parametrize("operation", ["close", "connect"])
async def test_cancelled_lifecycle_preserves_real_stream_close_future(
    operation: str, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    class DelayedCloseTransport(asyncio.Transport):
        def __init__(self) -> None:
            super().__init__()
            self.written = asyncio.Event()
            self.closing = False

        def write(self, data: bytes) -> None:
            self.written.set()

        def close(self) -> None:
            self.closing = True

        def is_closing(self) -> bool:
            return self.closing

    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    wire = DelayedCloseTransport()
    protocol.connection_made(wire)
    writer = asyncio.StreamWriter(wire, protocol, reader, loop)
    closed = protocol._get_close_waiter(writer)
    entered = asyncio.Event()
    read_entered = asyncio.Event()
    native_wait_closed = writer.wait_closed
    native_readline = reader.readline

    async def observe_pending_read() -> bytes:
        read_entered.set()
        return await native_readline()

    async def observe_close_wait() -> None:
        entered.set()
        await native_wait_closed()

    monkeypatch.setattr(writer, "wait_closed", observe_close_wait)
    monkeypatch.setattr(reader, "readline", observe_pending_read)
    replacement = _ExchangeStream()
    connections = iter(((reader, writer), (replacement, replacement)))

    async def connect(*args: object) -> tuple[object, object]:
        return next(connections)

    monkeypatch.setattr(asyncio, "open_connection", connect)
    transport = RigctldTransport(host="127.0.0.1")
    await transport.connect()
    tasks = [asyncio.create_task(transport.command("T 1"))]
    lost = False
    try:
        await _drain_driven_until(
            read_entered.is_set,
            transport,
            virtual_clock,
            description="the command reaching the instrumented readline",
        )
        assert wire.written.is_set()
        assert reader._waiter is not None and not reader._waiter.done()
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await _drain_driven_await(
                tasks[0],
                transport,
                virtual_clock,
                description="the cancelled command quarantining the connection",
            )
        assert wire.closing and not closed.done()
        finish = transport.close if operation == "close" else transport.connect
        tasks.append(asyncio.create_task(finish()))
        await _drain_driven_until(
            entered.is_set,
            transport,
            virtual_clock,
            description="the lifecycle task reaching the close barrier",
        )
        tasks[-1].cancel()
        with pytest.raises(asyncio.CancelledError):
            await _drain_driven_await(
                tasks[-1],
                transport,
                virtual_clock,
                description="the cancelled lifecycle task leaving the close future clean",
            )
        assert not closed.cancelled(), (
            "caller cancellation poisoned shared close Future"
        )
        assert transport._writer is writer and not closed.done()
        entered.clear()
        tasks.append(asyncio.create_task(finish()))
        await _drain_driven_until(
            entered.is_set,
            transport,
            virtual_clock,
            description="the second lifecycle task reaching the close barrier",
        )
        assert not tasks[-1].done()
        protocol.connection_lost(None)
        lost = True
        await _drain_driven_await(
            tasks[-1],
            transport,
            virtual_clock,
            description="the lifecycle task finishing on connection loss",
        )
        assert closed.done() and not closed.cancelled()
        assert transport.connected == (operation == "connect")
    finally:
        if not lost:
            protocol.connection_lost(None)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 1)
        # Broken-source RED may leave the native shared Future cancelled;
        # retrieve that cleanup cancellation without masking the assertion.
        await asyncio.wait_for(
            asyncio.gather(transport.close(), return_exceptions=True), 1
        )


@pytest.mark.timeout(30)
@pytest.mark.parametrize("interruption", ["cancel", "eof", "oserror", "timeout"])
async def test_old_exchange_interruption_does_not_retire_replacement(
    interruption: str, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    old, new = _ExchangeStream(), _ExchangeStream()
    transport = await _connect_exchange(monkeypatch, old, new)
    notifications = []
    transport.bind_provider_generation(
        advance=lambda: notifications.append(transport.connected) or len(notifications)
    )
    tasks = [asyncio.create_task(transport.query("f", response_lines=1))]
    try:
        await asyncio.wait_for(old.entered.wait(), 1)
        await transport.close()
        await transport.connect()
        assert transport._writer is new
        if interruption == "cancel":
            tasks[0].cancel()
            expected = asyncio.CancelledError
        else:
            response = {
                "eof": b"",
                "oserror": OSError("lost"),
                "timeout": TimeoutError(),
            }[interruption]
            old.responses.put_nowait(response)
            expected = (
                RadioTimeoutError if interruption == "timeout" else RadioConnectionError
            )
        with pytest.raises(expected):
            await asyncio.wait_for(tasks[0], 1)
        assert transport.connected and new.closes == 0
        assert notifications == [False]
    finally:
        await _finish_exchanges(transport, (old, new), tasks)


@pytest.mark.timeout(30)
async def test_delayed_cancelled_rprt_cannot_complete_next_command(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    entered, release, next_written = asyncio.Event(), asyncio.Event(), asyncio.Event()
    write_response = fake_rigctld._write_response

    async def delayed_response(writer: asyncio.StreamWriter, data: bytes) -> None:
        if data == b"RPRT 0\n" and not entered.is_set():
            entered.set()
            await release.wait()
        await write_response(writer, data)

    monkeypatch.setattr(fake_rigctld, "_write_response", delayed_response)
    behavior = FakeRigctldBehavior(malformed_responses={"T 0": b"RPRT -5\n"})
    async with FakeRigctldServer(behavior=behavior) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        await transport.connect()
        tasks = [asyncio.create_task(transport.command("T 1"))]
        try:
            await _drain_driven_until(
                entered.is_set,
                transport,
                virtual_clock,
                description="the T 1 write reaching the fake server",
            )
            tasks[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await _drain_driven_await(
                    tasks[0],
                    transport,
                    virtual_clock,
                    description="the cancelled T 1 quarantining the connection",
                )
            await transport.connect()
            writer = transport._writer
            assert writer is not None
            write = writer.write

            def observe_write(data: bytes) -> None:
                write(data)
                next_written.set()

            monkeypatch.setattr(writer, "write", observe_write)
            tasks.append(asyncio.create_task(transport.command("T 0")))
            await _drain_driven_until(
                next_written.is_set,
                transport,
                virtual_clock,
                description="the T 0 write reaching the fresh connection",
            )
            release.set()
            with pytest.raises(CommandError) as caught:
                await _drain_driven_await(
                    tasks[-1],
                    transport,
                    virtual_clock,
                    description="the T 0 command failing with RPRT -5",
                )
            assert caught.value.code == -5
        finally:
            release.set()
            await _finish_exchanges(transport, (), tasks)


@pytest.mark.parametrize(
    "failure",
    "stale_eof stale_oserror resync_eof resync_oserror read_timeout "
    "write_timeout write_oserror".split(),
)
async def test_radio_transport_loss_retires_exactly_once(
    failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        transitions: list[bool] = []
        radio.bind_provider_generation(
            advance=lambda: transitions.append(radio.connected) or len(transitions)
        )
        reader = radio._transport._reader  # noqa: SLF001
        writer = radio._transport._writer  # noqa: SLF001
        assert reader is not None and writer is not None
        writes: list[bytes] = []
        monkeypatch.setattr(writer, "write", writes.append)
        read_result = OSError("read lost") if failure.endswith("oserror") else b""
        failing_read = AsyncMock(side_effect=[read_result])
        if failure.startswith("stale"):
            monkeypatch.setattr(reader, "read", failing_read)
        elif failure.startswith("resync"):
            monkeypatch.setattr(reader, "read", AsyncMock(side_effect=TimeoutError))
            monkeypatch.setattr(
                reader, "readline", AsyncMock(side_effect=[b"stray\n", read_result])
            )
        elif failure.startswith("write"):
            error = TimeoutError if failure.endswith("timeout") else OSError("lost")
            monkeypatch.setattr(writer, "drain", AsyncMock(side_effect=error))
        error_type = (
            RadioTimeoutError if failure.endswith("timeout") else RadioConnectionError
        )
        operation = (
            radio.get_freq()
            if failure.startswith("stale") or failure == "read_timeout"
            else radio.set_freq(7_050_000)
        )
        if failure == "read_timeout":
            # Nothing can answer (the writer swallows data), so the budget
            # only keeps the test fast; it is not a bound under test.
            radio._transport.timeout = 0.01  # noqa: SLF001
        with pytest.raises(error_type):
            await operation
        expected_write = b"f\n" if failure == "read_timeout" else b"F 7050000\n"
        expected = [] if failure.startswith("stale") else [expected_write]
        assert writes == expected and transitions == [False]
        await radio.disconnect()
        assert transitions == [False]


async def test_radio_reconnect_does_not_double_advance_transport_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    behavior = FakeRigctldBehavior(disconnect_commands={"f"})
    async with FakeRigctldServer(behavior=behavior) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        advance = MagicMock(return_value=1)
        radio.bind_provider_generation(advance=advance)
        with pytest.raises(RadioConnectionError):
            await radio.get_freq()
        assert advance.call_count == 1
        with pytest.raises(RadioConnectionError, match="not connected"):
            await radio.get_freq()
        await radio.disconnect()
        assert advance.call_count == 1
        await radio.connect()
        assert radio.connected and advance.call_count == 1
        old_writer = radio._transport._writer  # noqa: SLF001
        assert old_writer is not None
        close = MagicMock(side_effect=old_writer.close)
        monkeypatch.setattr(old_writer, "is_closing", lambda: True)
        monkeypatch.setattr(old_writer, "close", close)
        monkeypatch.setattr(asyncio, "open_connection", AsyncMock(side_effect=OSError))
        with pytest.raises(RadioConnectionError):
            await radio.connect()
        assert not radio.connected
        monkeypatch.undo()
        await radio.connect()
        assert close.call_count == 1
        assert advance.call_count == 2
        await radio.disconnect()
        assert advance.call_count == 3
        await radio.disconnect()
        assert advance.call_count == 3


async def test_transport_concurrent_connect_owns_one_cycle(monkeypatch) -> None:
    transport = RigctldTransport(host="127.0.0.1")
    entered, release = asyncio.Event(), asyncio.Event()
    writers: list[MagicMock] = []

    async def open_connection(*args: object) -> tuple[MagicMock, MagicMock]:
        if not writers:
            entered.set()
            await release.wait()
        writer = MagicMock()
        writer.is_closing.return_value = False
        writer.wait_closed = AsyncMock()
        writers.append(writer)
        return MagicMock(), writer

    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    advance = MagicMock(return_value=1)
    transport.bind_provider_generation(advance=advance)
    tasks = [asyncio.create_task(transport.connect())]
    await entered.wait()
    tasks.append(asyncio.create_task(transport.connect()))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(*tasks)
    assert len(writers) == 1 and advance.call_count == 0
    await transport.connect()
    assert len(writers) == 1
    await transport.close()
    await transport.connect()
    await transport.close()
    assert advance.call_count == 2
    assert [writer.close.call_count for writer in writers] == [1, 1]


async def test_radio_core_frequency_mode_ptt_and_vfo() -> None:
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert radio.connected
            assert radio.radio_ready
            assert radio.backend_id == "rigctld"
            assert radio.model == "External rigctld"
            # The daemon lists the meters. The power ON/OFF button is absent.
            assert radio.capabilities == {
                "tx",
                "vfo",
                "rf_gain",
                "af_level",
                "preamp",
                "attenuator",
                "nb",
                "nr",
                "meters",
                "filter_width_readback",
            }
            assert "power_control" not in radio.capabilities
            assert radio.supports_command("set_freq")
            assert radio.supports_command("get_vfo_slot")
            assert not radio.supports_command("start_audio_rx_opus")

            assert await radio.get_freq() == 14_074_000
            await radio.set_freq(7_050_000)
            assert radio.radio_state.main.freq == 14_074_000
            assert await radio.get_freq() == 7_050_000
            assert radio.radio_state.main.freq == 7_050_000

            assert await radio.get_mode() == ("USB", 2400)
            await radio.set_mode("LSB", 1800)
            assert radio.radio_state.main.mode == "USB"
            assert radio.radio_state.main.filter_width == 2400
            assert await radio.get_mode() == ("LSB", 1800)
            assert radio.radio_state.main.mode == "LSB"
            assert radio.radio_state.main.filter_width == 1800

            assert await radio.get_ptt() is False
            await radio.set_ptt(True)
            assert radio.radio_state.ptt is False
            assert await radio.get_ptt() is True
            assert radio.radio_state.ptt is True

            assert await radio.get_vfo_slot() == "A"
            await radio.set_vfo_slot("B")
            assert radio.radio_state.main.active_slot == "A"
            assert await radio.get_vfo_slot() == "B"
            assert radio.radio_state.main.active_slot == "B"
        finally:
            await radio.disconnect()

    assert server.commands_seen == [
        "v",
        "M ?",
        r"+\dump_state",
        "f",
        "F 7050000",
        "f",
        "m",
        "M LSB 1800",
        "m",
        "t",
        "T 1",
        "t",
        "v",
        "V VFOB",
        "v",
    ]


async def test_set_mode_without_width_sends_nochange_passband() -> None:
    """MOR-5466: setting a mode with no width sends ``M <MODE> -1``.

    A bare ``M <MODE>`` makes real rigctld wait for the passband, so the
    next command is swallowed as the passband and every later answer
    shifts. ``-1`` is RIG_PASSBAND_NOCHANGE: the daemon answers
    ``RPRT 0`` and the following ``m`` read returns the new mode with
    the kept width.
    """
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert await radio.get_mode() == ("USB", 2400)
            await radio.set_mode("LSB")
            assert await radio.get_mode() == ("LSB", 2400)
        finally:
            await radio.disconnect()

    # MOR-6175: the connect also read the daemon's mode list once.
    # MOR-6232: and its preamp values.
    assert server.commands_seen == ["v", "M ?", r"+\dump_state", "m", "M LSB -1", "m"]


async def test_capabilities_report_the_filter_width_an_answering_daemon_reads() -> None:
    """MOR-5718: the capability list is the provider's own claim, not a list.

    The ``m`` read answers the mode AND the passband width, and the
    provider's acquisition contract declares that width reading. So the
    read-side tag the profile loader derives for every profile-backed radio
    from "``get_filter_width`` is declared" (``filter_width_readback``,
    MOR-5172) is reported here for the same reason: the tag exists exactly
    when the reading can arrive. It used to be a hand-listed set without it,
    so every read-side width surface stayed closed for an external rigctld
    although the width was in the state.

    Nothing is advertised that this backend does not back: the width WRITE
    (``filter_width``) has no command here, and the TX-state readback stays
    unadvertised on purpose -- whether ``t`` is answerable is a runtime fact
    (MOR-4456), so the TX surface keeps rendering TX as unconfirmed.
    """
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            # The daemon answers the frequency, the mode and the width.
            assert await radio.get_freq() == 14_074_000
            assert await radio.get_mode() == ("USB", 2400)

            assert "filter_width_readback" in radio.capabilities
            assert "filter_width" not in radio.capabilities
            assert "tx_readback" not in radio.capabilities
        finally:
            await radio.disconnect()


def test_read_side_tags_follow_the_declared_read() -> None:
    """The tag is derived from the acquisition contract, so the two cannot
    drift apart: retire the width reading from the contract and the tag is
    gone; declare it again and the tag is back."""
    from rigplane.backends.rigctld_client.radio import _declared_read_side_tags

    contract = RigctldClientRadio(
        host="127.0.0.1", port=4532
    ).provider_acquisition_profile()
    width = FieldPath.active("main", "freq_mode", "filter_width")

    assert _declared_read_side_tags(contract) == frozenset({CAP_FILTER_WIDTH_READBACK})

    without_width = replace(
        contract,
        capabilities=tuple(
            capability
            for capability in contract.capabilities
            if capability.path != width
        ),
    )
    assert _declared_read_side_tags(without_width) == frozenset()


@pytest.mark.parametrize("model", ["FT-991A", "IC-7610"])
async def test_ab_selection_reaches_a_vfo_daemon_whatever_model_is_configured(
    model: str,
) -> None:
    """MOR-5718: ``set_vfo_slot`` follows the daemon's VFO support, not the
    configured model. Both models resolve to a RigPlane profile, and the
    server publishes their state as one unslotted readout; the daemon
    answered its VFO, so the switch is admitted and sent as ``V``."""
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port, model=model)
        await radio.connect()
        try:
            assert "vfo" in radio.capabilities
            assert radio.supports_command("set_vfo_slot")
            await radio.set_vfo_slot("B")
            assert await radio.get_vfo_slot() == "B"
        finally:
            await radio.disconnect()
    assert "V VFOB" in server.commands_seen

    # A daemon that refuses the VFO probe (the ``v`` query) publishes no tag
    # and admits no switch, for the same configured model.
    refusing = FakeRigctldBehavior(unsupported_commands={"v"})
    async with FakeRigctldServer(behavior=refusing) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port, model=model)
        await radio.connect()
        try:
            assert "vfo" not in radio.capabilities
            assert not radio.supports_command("set_vfo_slot")
        finally:
            await radio.disconnect()


async def test_failed_core_setters_leave_radio_state_unchanged() -> None:
    behavior = FakeRigctldBehavior(unsupported_commands={"F", "M", "T", "V"})
    async with FakeRigctldServer(behavior=behavior) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert await radio.get_freq() == 14_074_000
            assert await radio.get_mode() == ("USB", 2400)
            assert await radio.get_ptt() is False
            assert await radio.get_vfo_slot() == "A"

            for setter in (
                radio.set_freq(7_050_000),
                radio.set_mode("LSB", 1800),
                radio.set_ptt(True),
                radio.set_vfo_slot("B"),
            ):
                with pytest.raises(CommandError, match="unsupported"):
                    await setter
                assert radio.radio_state.main.freq == 14_074_000
                assert radio.radio_state.main.mode == "USB"
                assert radio.radio_state.main.filter_width == 2400
                assert radio.radio_state.ptt is False
                assert radio.radio_state.main.active_slot == "A"
        finally:
            await radio.disconnect()

    # ``M`` in the unsupported set refuses the connect-time ``M ?`` too
    # (MOR-6175): an empty mode list, and the connect still succeeds.
    # MOR-6232: the capability block answers normally here; a refused
    # one is covered by the dedicated preamp tests below.
    assert server.commands_seen == [
        "v",
        "M ?",
        r"+\dump_state",
        "f",
        "m",
        "t",
        "v",
        "F 7050000",
        "M LSB 1800",
        "T 1",
        "V VFOB",
    ]


async def test_radio_reports_actionable_connection_failure(
    unavailable_tcp_port: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "rigplane.backends.rigctld_client.transport.asyncio.open_connection",
        AsyncMock(side_effect=ConnectionRefusedError("connection refused")),
    )
    radio = RigctldClientRadio(host="127.0.0.1", port=unavailable_tcp_port)
    with pytest.raises(RadioConnectionError) as excinfo:
        await radio.connect()
    assert f"127.0.0.1:{unavailable_tcp_port}" in str(excinfo.value)


async def test_radio_rejects_unsupported_data_mode() -> None:
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert await radio.get_data_mode() is False
            with pytest.raises(CommandError, match="data mode"):
                await radio.set_data_mode(True)
        finally:
            await radio.disconnect()


async def test_get_data_mode_does_not_synthesize_private_radio_state() -> None:
    """MOR-434: a public read returns a flat value, not synthesized state.

    ``get_data_mode`` is the representative public read with no live
    rigctld query: it returns a flat ``False`` and must not fabricate or
    mutate the private ``self._state`` ``RadioState`` mirror. The consumer
    pipeline is fed by ``RigctldClientObservationAdapter`` instead; the
    ``_state`` mirror is legacy compat only and stays untouched by reads
    that have no observation to apply.
    """
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            state_before = radio.radio_state
            data_mode_before = state_before.main.data_mode

            result = await radio.get_data_mode()

            assert result is False
            # No new RadioState synthesized — same object identity.
            assert radio.radio_state is state_before
            # No mutation of the legacy private mirror.
            assert radio.radio_state.main.data_mode == data_mode_before
        finally:
            await radio.disconnect()


def test_config_factory_builds_rigctld_client_backend() -> None:
    config = RigctldBackendConfig(host="localhost")

    radio = create_radio(config)

    assert isinstance(radio, RigctldClientRadio)
    assert config.backend == "rigctld"
    assert config.port == 4532
    assert radio.backend_id == "rigctld"


def test_config_validates_rigctld_client_backend() -> None:
    with pytest.raises(ValueError, match="host"):
        RigctldBackendConfig(host="")
    with pytest.raises(ValueError, match="port"):
        RigctldBackendConfig(host="localhost", port=0)
    with pytest.raises(ValueError, match="timeout"):
        RigctldBackendConfig(host="localhost", timeout=0)


async def test_rigctld_levels_roundtrip() -> None:
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            await radio.set_rf_gain(200)
            assert abs(await radio.get_rf_gain() - 200) <= 2

            await radio.set_af_level(120)
            assert abs(await radio.get_af_level() - 120) <= 2
        finally:
            await radio.disconnect()


async def test_rigctld_preamp_attenuator_nb_nr() -> None:
    state = FakeRigctldState(dump_state_model_id=1, attenuator_db_values=(12,))
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert await radio.get_preamp() == 0
            await radio.set_preamp(1)
            assert await radio.get_preamp() == 1

            assert await radio.get_attenuator() is False
            await radio.set_attenuator(True)
            assert await radio.get_attenuator() is True
            assert await radio.get_attenuator_level() == 12

            assert await radio.get_nb() is False
            await radio.set_nb(True)
            assert await radio.get_nb() is True

            assert await radio.get_nr() is False
            await radio.set_nr(True)
            assert await radio.get_nr() is True
        finally:
            await radio.disconnect()


def test_preamp_level_to_db_rejects_out_of_domain_level() -> None:
    """MOR-1529: an unrecognized preamp level must fail loud, not be
    silently coerced to OFF (0 dB) — this backend has no ``RigProfile`` to
    validate against (it talks to an already-running external rigctld
    daemon), so its own mapping must reject anything the daemon's
    ``\\dump_state`` list does not name."""
    assert _preamp_level_to_db(0, (1, 2)) == "0"
    assert _preamp_level_to_db(1, (1, 2)) == "1"
    assert _preamp_level_to_db(2, (1, 2)) == "2"
    assert _preamp_level_to_db(1, (10, 20)) == "10"
    assert _preamp_level_to_db(2, (10, 20)) == "20"
    assert _preamp_level_to_db(0, ()) == "0"
    with pytest.raises(ValueError, match=r"preamp level must be one of"):
        _preamp_level_to_db(3, (1, 2))
    with pytest.raises(ValueError, match=r"preamp level must be one of"):
        _preamp_level_to_db(-1, (1, 2))
    with pytest.raises(ValueError, match=r"preamp level must be one of"):
        _preamp_level_to_db(1, ())


def test_preamp_db_to_level_maps_readings_back_to_positions() -> None:
    """MOR-6232: a reading maps back the same way the level selected it."""
    assert _preamp_db_to_level(0, (1, 2)) == 0
    assert _preamp_db_to_level(1, (1, 2)) == 1
    assert _preamp_db_to_level(2, (1, 2)) == 2
    assert _preamp_db_to_level(10, (10, 20)) == 1
    assert _preamp_db_to_level(20, (10, 20)) == 2
    with pytest.raises(CommandError):
        _preamp_db_to_level(10, (1, 2))


async def test_rigctld_set_preamp_out_of_domain_raises_not_silently_off() -> None:
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            with pytest.raises(ValueError, match=r"preamp level must be one of"):
                await radio.set_preamp(3)
        finally:
            await radio.disconnect()


async def test_rigctld_preamp_follows_the_daemon_listed_values() -> None:
    """MOR-6232: the IC-705/IC-7300 shape -- the daemon lists ``1 2``.

    Level 1 selects the first listed value and level 2 the second; a
    level the daemon does not list is refused with a clear error and
    nothing reaches the wire.
    """
    state = FakeRigctldState(dump_state_model_id=3073, preamp_db_values=(1, 2))
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert radio.provider_preamp_values == (1, 2)

            assert await radio.get_preamp() == 0
            await radio.set_preamp(1)
            assert await radio.get_preamp() == 1
            await radio.set_preamp(2)
            assert await radio.get_preamp() == 2
            await radio.set_preamp(0)
            assert await radio.get_preamp() == 0

            assert "L PREAMP 1" in server.commands_seen
            assert "L PREAMP 2" in server.commands_seen
            assert "L PREAMP 10" not in server.commands_seen
            assert "L PREAMP 20" not in server.commands_seen

            server.commands_seen.clear()
            with pytest.raises(ValueError, match=r"preamp level must be one of"):
                await radio.set_preamp(3)
            assert not [cmd for cmd in server.commands_seen if "PREAMP" in cmd]
        finally:
            await radio.disconnect()


async def test_rigctld_preamp_single_value_daemon_refuses_level_two() -> None:
    """MOR-6232: a one-value daemon (recorded FT-891 shape, ``10``).

    The single listed value selects level 1; level 2 is refused.
    """
    fixture = (
        Path(__file__).parent / "fixtures" / "rigctld_dump_state_1036_4_7_2.txt"
    ).read_bytes()
    state = FakeRigctldState(info="Fake", dump_state_raw=fixture)
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert radio.provider_preamp_values == (10,)

            await radio.set_preamp(1)
            assert "L PREAMP 10" in server.commands_seen
            with pytest.raises(ValueError, match=r"preamp level must be one of"):
                await radio.set_preamp(2)
        finally:
            await radio.disconnect()


_RECORDED_DUMP_STATE_CASES = [
    (1, "Dummy", "4_6_2", (10,)),
    (1, "Dummy", "4_7_2", (10,)),
    (2037, "TS-590SG", "4_6_2", (12,)),
    (2037, "TS-590SG", "4_7_2", (12,)),
    (1036, "FT-891", "4_6_2", (10,)),
    (1036, "FT-891", "4_7_2", (10,)),
]


def _recorded_dump_state(model_id: int, hamlib_version: str) -> FakeRigctldState:
    """Replay a real ``rigctld`` recording for *model_id* and Hamlib version.

    The ``\\get_info`` fixture carries the reply line; the ``\\dump_state``
    fixture is served byte for byte instead of the hand-written block.
    """
    fixture_dir = Path(__file__).parent / "fixtures"
    info = (
        (fixture_dir / f"rigctld_get_info_{model_id}_{hamlib_version}.txt")
        .read_text(encoding="ascii")
        .splitlines()[0]
    )
    dump_raw = (
        fixture_dir / f"rigctld_dump_state_{model_id}_{hamlib_version}.txt"
    ).read_bytes()
    return FakeRigctldState(info=info, dump_state_raw=dump_raw)


@pytest.mark.parametrize(
    ("model_id", "model_name", "hamlib_version", "expected_preamp"),
    _RECORDED_DUMP_STATE_CASES,
)
async def test_dump_state_block_parses_recorded_preamp_values(
    model_id: int,
    model_name: str,
    hamlib_version: str,
    expected_preamp: tuple[int, ...],
) -> None:
    """MOR-6232: every recorded reply parses to its pinned preamp values.

    The connection sits exactly at the next command afterwards: a ``f``
    read right after the block answers in step, so no tail is left
    behind to desynchronize the link.
    """
    del model_name
    async with FakeRigctldServer(
        state=_recorded_dump_state(model_id, hamlib_version)
    ) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        await transport.connect()
        try:
            block = await transport.query_dump_state()
            assert await transport.query("f", response_lines=1) == ["14074000"]
        finally:
            await transport.close()

    assert block.preamp_index > 0
    assert parse_dump_state_preamp_values(block) == expected_preamp


def test_dump_state_preamp_values_empty_and_malformed_lines() -> None:
    """MOR-6232: a bare ``0`` line and a blank line are both an empty
    list (Hamlib prints an empty dB list as nothing before the newline);
    any non-integer token (or a missing line) is not a list."""
    empty = DumpStateBlock(lines=("1", "1", "0", "0", "0"), preamp_index=3)
    assert parse_dump_state_preamp_values(empty) == ()
    assert (
        parse_dump_state_preamp_values(
            DumpStateBlock(lines=("1", "1", "0", "", "12 "), preamp_index=3)
        )
        == ()
    )

    assert (
        parse_dump_state_preamp_values(
            DumpStateBlock(lines=("1", "1", "0", "xx", "12 "), preamp_index=3)
        )
        is None
    )
    assert (
        parse_dump_state_preamp_values(
            DumpStateBlock(lines=("1", "1", "0", "10 "), preamp_index=3)
        )
        is None
    )


async def test_rigctld_preamp_accepts_a_version_zero_dump_state() -> None:
    """MOR-6232: an older daemon reporting version ``0`` keeps its link.

    The capability read must not drop the connection over the version
    line: the preamp values are read and the link stays usable for the
    commands behind it.
    """
    state = FakeRigctldState(
        dump_state_model_id=3073, preamp_db_values=(1, 2), dump_state_version="0"
    )
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert radio.connected
            assert radio.provider_preamp_values == (1, 2)

            await radio.set_preamp(2)
            assert await radio.get_preamp() == 2
            assert await radio.get_freq() == 14_074_000
        finally:
            await radio.disconnect()

    assert r"+\dump_state" in server.commands_seen


async def test_rigctld_short_dump_state_keeps_the_main_connection() -> None:
    """MOR-6232: a peer that does not speak the extended form keeps its
    main connection, and ``connect()`` returns.

    The lone ``0`` is not the ``dump_state:`` echo, so the capability
    read stops at once -- nothing is waited for, the link that carries
    control and transmit release stays up -- and with no list only
    level 0 is allowed.
    """
    behavior = FakeRigctldBehavior(malformed_responses={r"+\dump_state": b"0\n"})
    async with FakeRigctldServer(behavior=behavior) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port, timeout=0.5)
        await radio.connect()
        try:
            assert radio.connected
            assert radio.provider_preamp_values == ()

            # The main connection is still the one connect() opened:
            # ordinary control answers on it.
            assert await radio.get_freq() == 14_074_000
            assert await radio.get_preamp() == 0
            await radio.set_preamp(0)
            with pytest.raises(ValueError, match=r"preamp level must be one of"):
                await radio.set_preamp(1)
        finally:
            await radio.disconnect()

    assert r"+\dump_state" in server.commands_seen


async def test_rigctld_garbled_dump_state_block_leaves_no_list() -> None:
    """MOR-6232: a block that is not a list leaves no list.

    The peer speaks the extended form (the echo and the closing
    ``RPRT`` arrive), but the block has no version line: unparsable,
    so with no list only level 0 is allowed. The reply was read to its
    end, so the connection stays up for the commands behind it.
    """
    behavior = FakeRigctldBehavior(
        malformed_responses={r"+\dump_state": b"dump_state:\nxx\nRPRT 0\n"}
    )
    async with FakeRigctldServer(behavior=behavior) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port, timeout=0.5)
        await radio.connect()
        try:
            assert radio.connected
            assert radio.provider_preamp_values == ()

            assert await radio.get_freq() == 14_074_000
            assert await radio.get_preamp() == 0
            await radio.set_preamp(0)
            with pytest.raises(ValueError, match=r"preamp level must be one of"):
                await radio.set_preamp(1)
        finally:
            await radio.disconnect()

    assert r"+\dump_state" in server.commands_seen


@pytest.mark.parametrize("refusal", ["unsupported", "silent"])
async def test_rigctld_preamp_without_a_list_allows_only_off(refusal: str) -> None:
    """MOR-6232: a daemon that cannot answer ``+\\dump_state`` must not
    break connecting or control.

    ``unsupported`` refuses the command outright; ``silent`` never
    answers it. Either way there is no list to take at its word, so
    only level 0 is allowed. The refusal keeps the main connection; a
    silent block retires it like any other failed read, so
    ``connect()`` itself reopens the link -- control works without
    waiting for a poll cycle.
    """
    if refusal == "unsupported":
        behavior = FakeRigctldBehavior(unsupported_commands={r"+\dump_state"})
        timeout = 5.0
    else:
        # True silence: the peer takes the command and never answers,
        # but keeps reading the connection (like a silent ``t``). The
        # read times out and retires the link; ``connect()`` reopens it
        # before returning.
        behavior = FakeRigctldBehavior(silent_commands={r"+\dump_state"})
        timeout = 0.5
    async with FakeRigctldServer(behavior=behavior) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port, timeout=timeout)
        await radio.connect()
        try:
            assert radio.connected
            assert radio.provider_modes != ()
            assert radio.provider_preamp_values == ()

            assert await radio.get_freq() == 14_074_000
            assert await radio.get_preamp() == 0
            await radio.set_preamp(0)

            server.commands_seen.clear()
            with pytest.raises(ValueError, match=r"preamp level must be one of"):
                await radio.set_preamp(1)
            assert not [cmd for cmd in server.commands_seen if "PREAMP" in cmd]
        finally:
            await radio.disconnect()


async def test_rigctld_silent_dump_state_reopens_inside_connect(
    tmp_path: Path,
) -> None:
    """MOR-6232 review: a silent ``+\\dump_state`` retires the link inside
    ``connect()``, so ``connect()`` reopens it once -- without asking the
    capability block again -- and the managed-TX command path is published
    for the live connection.
    """
    behavior = FakeRigctldBehavior(silent_commands={r"+\dump_state"})
    async with FakeRigctldServer(behavior=behavior) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port, timeout=0.5)
        composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
        install_managed_tx_composition(radio, composition)
        published: list[object] = []
        publish = composition.transport_ready

        async def _spy(identity: object) -> None:
            published.append(identity)
            await publish(identity)

        composition.transport_ready = _spy  # type: ignore[method-assign]
        await radio.connect()
        try:
            assert radio.connected
            assert server.commands_seen.count(r"+\dump_state") == 1
            assert published, "the managed-TX command path is published on connect"
            assert published[-1] is radio._transport._writer  # noqa: SLF001
            assert await radio.get_freq() == 14_074_000
        finally:
            await composition.shutdown(asyncio.Event())
            await radio.disconnect()


async def test_rigctld_explicit_reconnect_forgets_daemon_statement() -> None:
    """MOR-6232 review: the daemon's statement is forgotten on every new
    connection and read again.

    The first daemon serves a two-value preamp list; after an explicit
    reconnect the same address refuses the capability block. The
    reconnected client offers only off instead of keeping the previous
    radio's levels, and the mode list is re-read too. (A bare-``0``
    preamp line already parses as an empty list; that parsing is pinned
    by ``test_dump_state_preamp_values_empty_and_malformed_lines``.)
    """
    state = FakeRigctldState(dump_state_model_id=3073, preamp_db_values=(1, 2))
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        assert radio.provider_preamp_values == (1, 2)
        assert radio.provider_modes != ()

        await radio.disconnect()
        server.state.modes = ("AM", "FM")
        server.behavior.unsupported_commands.add(r"+\dump_state")
        await radio.connect()
        try:
            assert radio.provider_preamp_values == ()
            assert radio.provider_modes == ("AM", "FM")
            with pytest.raises(ValueError, match=r"preamp level must be one of"):
                await radio.set_preamp(1)
        finally:
            await radio.disconnect()


async def test_rigctld_silent_dump_state_survives_poll_reconnects() -> None:
    """MOR-6232 review: a silent ``+\\dump_state`` asks once per connection.

    ``connect()`` alone connects and reopens once without asking the
    capability block again; when a later poll cycle finds the link down,
    the poller's own reconnect re-reads the statement once and reopens
    once more -- the block is never re-asked per cycle and the reopened
    socket is never asked. The drop below is a server-side close on the
    next ``f``; the test only touches the radio through ``connect()``
    and the poller's public ``start()``/``stop()``.
    """
    behavior = FakeRigctldBehavior(silent_commands={r"+\dump_state"})
    async with FakeRigctldServer(behavior=behavior) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port, timeout=0.5)
        await radio.connect()
        try:
            assert radio.connected
            assert server.commands_seen.count(r"+\dump_state") == 1
            assert radio.provider_modes != ()
            assert radio.provider_preamp_values == ()

            poller = RigctldClientObservationPoller(
                radio,
                callback=lambda _: None,
                medium_interval=0.02,
                slow_interval=3600.0,
            )
            await poller.start()
            try:
                await await_until(
                    lambda: server.commands_seen.count("f") >= 3,
                    timeout=5.0,
                    description="medium poll cycles answering f",
                )
                assert radio.connected
                assert server.commands_seen.count(r"+\dump_state") == 1

                server.behavior.disconnect_commands.add("f")
                await await_until(
                    lambda: server.commands_seen.count(r"+\dump_state") == 2,
                    timeout=5.0,
                    description="reconnect re-reading the daemon statement",
                )
                server.behavior.disconnect_commands.discard("f")
                await await_until(
                    lambda: server.commands_seen.count("f") >= 6,
                    timeout=5.0,
                    description="medium poll cycles flowing again",
                )
                assert radio.connected
                # One ask per connection: the reconnect's read, never the
                # reopen it retired and never the cycles behind it.
                assert server.commands_seen.count(r"+\dump_state") == 2
                assert radio.provider_modes != ()
                assert radio.provider_preamp_values == ()
                assert await radio.get_freq() == 14_074_000
            finally:
                await poller.stop()
        finally:
            await radio.disconnect()


async def test_rigctld_poll_reconnect_reads_the_new_daemon() -> None:
    """MOR-6232 review: after a reconnect the preamp statement is read again.

    The same address serves another radio (empty preamp list, new mode
    list) while the link is down; the poller's own reconnect forgets the
    previous radio's preamp values and offers only off. The mode list
    keeps the MOR-6175 rule instead -- the same address is the same
    daemon, so the client's own reconnect neither forgets it nor asks
    ``M ?`` again. The drop below is a server-side close on the next
    ``f``; the test only touches the radio through ``connect()`` and the
    poller's public ``start()``/``stop()``.
    """
    state = FakeRigctldState(dump_state_model_id=3073, preamp_db_values=(1, 2))
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert radio.provider_preamp_values == (1, 2)
            modes_before = radio.provider_modes
            assert modes_before != ()

            server.state.preamp_db_values = ()
            server.state.modes = ("AM", "FM")
            poller = RigctldClientObservationPoller(
                radio,
                callback=lambda _: None,
                medium_interval=0.02,
                slow_interval=3600.0,
            )
            await poller.start()
            try:
                server.behavior.disconnect_commands.add("f")
                await await_until(
                    lambda: radio.provider_preamp_values == (),
                    timeout=5.0,
                    description="reconnect reading the new daemon statement",
                )
                server.behavior.disconnect_commands.discard("f")
                assert radio.connected
                # MOR-6175: the same address is the same daemon -- the
                # mode list survives the client's own reconnect and
                # ``M ?`` is not asked again.
                assert radio.provider_modes == modes_before
                assert server.commands_seen.count("M ?") == 1
                with pytest.raises(ValueError, match=r"preamp level must be one of"):
                    await radio.set_preamp(1)
            finally:
                await poller.stop()
        finally:
            await radio.disconnect()


def test_provider_preamp_values_is_the_one_typed_lookup() -> None:
    """MOR-6232: every radio class answers the lookup; only a tuple of
    ints is a statement (the rule :func:`provider_state_vfo_scheme` set,
    so a test double's ``Mock`` never reaches ``json.dumps``)."""
    assert "PreampCatalogCapable" in canonical_radio_protocol.__all__
    assert provider_preamp_values(RigctldClientRadio(host="127.0.0.1", port=0)) == ()
    assert provider_preamp_values(MagicMock()) is None
    assert provider_preamp_values(SimpleNamespace(model="Mystery Rig")) is None
    assert (
        provider_preamp_values(SimpleNamespace(provider_preamp_values=MagicMock()))
        is None
    )
    assert (
        provider_preamp_values(SimpleNamespace(provider_preamp_values=[1, 2])) is None
    )
    assert (
        provider_preamp_values(SimpleNamespace(provider_preamp_values=(True, 2)))
        is None
    )
    assert provider_preamp_values(SimpleNamespace(provider_preamp_values=(1, 2))) == (
        1,
        2,
    )


async def test_web_capabilities_carry_the_daemon_preamp_levels() -> None:
    """MOR-6232: the choices the web UI offers match the daemon's list.

    Through the real server, with no profile: a two-value daemon offers
    levels ``[0, 1, 2]`` on both capability documents, and a daemon that
    refuses the capability command offers only off.
    """
    state = FakeRigctldState(dump_state_model_id=3073, preamp_db_values=(1, 2))
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        try:
            await web.start()
            status, capabilities = await _request(
                web.port, "GET", "/api/v1/capabilities"
            )
            assert status == 200, capabilities
            assert capabilities["preValues"] == [0, 1, 2]
            status, info = await _request(web.port, "GET", "/api/v1/info")
            assert status == 200, info
            assert info["capabilities"]["preValues"] == [0, 1, 2]
            # MOR-3879: the attenuator choices, in the daemon's own dB.
            assert capabilities["attValues"] == [0, 6, 12, 18]
            assert info["capabilities"]["attValues"] == [0, 6, 12, 18]
        finally:
            await web.stop()
            await radio.disconnect()

    refusing = FakeRigctldBehavior(unsupported_commands={r"+\dump_state"})
    async with FakeRigctldServer(behavior=refusing) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        try:
            await web.start()
            status, capabilities = await _request(
                web.port, "GET", "/api/v1/capabilities"
            )
            assert status == 200, capabilities
            assert capabilities["preValues"] == [0]
            assert capabilities["attValues"] == [0]
        finally:
            await web.stop()
            await radio.disconnect()


@pytest.mark.parametrize("preamp_db", [(), (1, 2)])
async def test_web_capabilities_follow_provider_preamp_for_resolved_profile(
    preamp_db: tuple[int, ...],
) -> None:
    """MOR-6232 review: for this provider the advertised steps are exactly
    what the backend accepts, even when the model resolves to a profile.

    An IC-7300 whose daemon lists no preamp values offers only off on
    both capability documents -- not the profile's steps -- while the
    backend refuses every level above 0. A daemon that lists ``1 2``
    offers ``[0, 1, 2]``.
    """
    state = FakeRigctldState(dump_state_model_id=3073, preamp_db_values=preamp_db)
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port, model="IC-7300")
        await radio.connect()
        web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        try:
            await web.start()
            expected = [0, *range(1, len(preamp_db) + 1)]
            status, capabilities = await _request(
                web.port, "GET", "/api/v1/capabilities"
            )
            assert status == 200, capabilities
            assert capabilities["preValues"] == expected
            status, info = await _request(web.port, "GET", "/api/v1/info")
            assert status == 200, info
            assert info["capabilities"]["preValues"] == expected
            # The daemon's list, not the IC-7300 profile's ``[0, 20]``.
            assert capabilities["attValues"] == [0, 6, 12, 18]
            assert info["capabilities"]["attValues"] == [0, 6, 12, 18]
            for level in range(1, len(preamp_db) + 1):
                await radio.set_preamp(level)
            await radio.set_preamp(0)
            with pytest.raises(ValueError, match=r"preamp level must be one of"):
                await radio.set_preamp(len(preamp_db) + 1)
        finally:
            await web.stop()
            await radio.disconnect()


@pytest.mark.parametrize("listed", [(), (6, 12, 18)])
async def test_rigctld_attenuator_on_without_one_step_is_refused(
    listed: tuple[int, ...],
) -> None:
    """MOR-3879: "on" is never an invented 6 dB; nothing is written."""
    state = FakeRigctldState(dump_state_model_id=1, attenuator_db_values=listed)
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            with pytest.raises(CommandError, match="ambiguous"):
                await radio.set_attenuator(True)
            assert not [c for c in server.commands_seen if c.startswith("L ATT")]
            await radio.set_attenuator(False)
            assert server.commands_seen[-1] == "L ATT 0"
        finally:
            await radio.disconnect()


async def test_rigctld_reconnect_forgets_the_attenuator_steps() -> None:
    """MOR-3879: the same address may serve another radio now."""
    state = FakeRigctldState(dump_state_model_id=2037, attenuator_db_values=(12,))
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        assert radio.attenuator_db_steps() == (0,)
        await radio.connect()
        assert radio.attenuator_db_steps() == (0, 12)
        await radio.disconnect()
        server.behavior.unsupported_commands.add(r"+\dump_state")
        await radio.connect()
        try:
            assert radio.attenuator_db_steps() == (0,)
        finally:
            await radio.disconnect()


async def test_rigctld_unsupported_level_raises_command_error() -> None:
    behavior = FakeRigctldBehavior(unsupported_commands={"l RF"})
    async with FakeRigctldServer(behavior=behavior) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            with pytest.raises(CommandError):
                await radio.get_rf_gain()
        finally:
            await radio.disconnect()


async def test_rigctld_capabilities_include_levels() -> None:
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert {
                "rf_gain",
                "af_level",
                "preamp",
                "attenuator",
                "nb",
                "nr",
            } <= radio.capabilities
            for command in (
                "get_rf_gain",
                "set_rf_gain",
                "get_af_level",
                "set_af_level",
                "get_preamp",
                "set_preamp",
                "get_attenuator",
                "set_attenuator",
                "get_nb",
                "set_nb",
                "get_nr",
                "set_nr",
            ):
                assert radio.supports_command(command)
        finally:
            await radio.disconnect()


def test_level_scale_conversions_roundtrip_and_clamp() -> None:
    # Round-trip: a 0..255 level survives encode->decode within rounding.
    for level in (0, 50, 128, 200, 255):
        encoded = _level_255_to_float(level)
        assert abs(_float_to_level_255(float(encoded)) - level) <= 1

    # Clamp at boundaries.
    assert _level_255_to_float(-10) == "0.000"
    assert _level_255_to_float(999) == "1.000"
    assert _float_to_level_255(-1.0) == 0
    assert _float_to_level_255(2.0) == 255
    assert _float_to_level_255(0.0) == 0
    assert _float_to_level_255(1.0) == 255


# ---------------------------------------------------------------------------
# Stale-buffer / re-sync hardening tests (MOR-182)
# ---------------------------------------------------------------------------


async def test_command_drains_stray_preceding_line() -> None:
    """SET command must succeed even when a stray value line precedes RPRT 0.

    Regression: L AF 0.784 → server sends "0.0392157\\nRPRT 0\\n"; transport
    used to read only one line, consuming the stray value and then
    _parse_rprt("0.0392157") raised CommandError.
    """
    behavior = FakeRigctldBehavior(extra_lines={"L AF 0.784": b"0.0392157\n"})
    async with FakeRigctldServer(behavior=behavior) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        await transport.connect()
        try:
            # Must NOT raise; real RPRT 0 follows the stray line.
            await transport.command("L AF 0.784")
        finally:
            await transport.close()


@pytest.mark.realtime(
    reason="the reply is split by a real 0.3 s gap, against the transport's real 1 ms re-sync"
)
@pytest.mark.xfail(
    strict=True,
    raises=CommandError,
    reason=(
        "known follow-up of MOR-4214: RigctldTransport.command waits only 1 ms "
        "(transport.py, re-sync readline timeout=0.001) for the RPRT behind a stray "
        "line, so a reply split across TCP segments reads the stray line as malformed"
    ),
)
async def test_command_drains_stray_line_sent_apart_from_its_rprt() -> None:
    """The stray-line case of the test above, with the reply in two writes."""
    behavior = FakeRigctldBehavior(
        extra_lines={"L AF 0.784": b"0.0392157\n"}, extra_line_gap_s=0.3
    )
    async with FakeRigctldServer(behavior=behavior) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        await transport.connect()
        try:
            await transport.command("L AF 0.784")
        finally:
            await transport.close()


async def test_leftover_line_discarded_between_transactions() -> None:
    """A leftover line in the buffer from transaction A must not corrupt B.

    Simulates the U NB 1 → "0\\nRPRT 0\\n" scenario: if transaction A
    somehow leaves a line in the reader, the pre-drain in transaction B
    eats it so B reads its own RPRT 0.
    """
    behavior = FakeRigctldBehavior(extra_lines={"U NB 1": b"0\n"})
    async with FakeRigctldServer(behavior=behavior) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        await transport.connect()
        try:
            # First call: server sends "0\nRPRT 0\n".  With the re-sync loop
            # inside command() this should succeed.
            await transport.command("U NB 1")
            # Second call with a normal command must still work (no leftover
            # from the first lingering in the buffer).
            await transport.command("U NB 0")
        finally:
            await transport.close()


async def test_get_reads_value_after_drain() -> None:
    """GET (query) path is unaffected by the pre-drain (no leftover → no-op)."""
    async with FakeRigctldServer() as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        await transport.connect()
        try:
            result = await transport.query("l AF", response_lines=1)
        finally:
            await transport.close()
    assert result == ["0.300"]


async def test_negative_rprt_still_raises() -> None:
    """l RF → RPRT -11 (unsupported) must still raise CommandError.

    The re-sync loop must not discard RPRT-shaped lines — it must accept
    them immediately so _raise_rprt can fire.
    """
    behavior = FakeRigctldBehavior(unsupported_commands={"l RF"})
    async with FakeRigctldServer(behavior=behavior) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        await transport.connect()
        try:
            with pytest.raises(CommandError, match="command failed|unsupported"):
                await transport.command("l RF")
        finally:
            await transport.close()


# ---------------------------------------------------------------------------
# Mask-gated controls (MOR-181)
# ---------------------------------------------------------------------------

#: The FLEX-6500 masks from the ticket: get/set func carry MUTE only,
#: get/set level carry PREAMP only -- five of the six tags withdraw.
_FLEX_6500_MASKS = (b"0x20000", b"0x20000", b"0x1", b"0x1", b"0x0", b"0x0")

_ALL_SUPPORTED = RigctldControlSupport(
    preamp=True,
    attenuator=True,
    rf_gain=True,
    af_level=True,
    nb=True,
    nr=True,
)


def _dump_state_with_replacement_masks(
    source_name: str, masks: tuple[bytes, ...]
) -> bytes:
    """Replay a recorded block with its six mask lines replaced."""
    lines = (Path(__file__).parent / "fixtures" / source_name).read_bytes().splitlines()
    assert lines[-7].strip() == b"10 20 30"  # attenuator line guard
    assert len(masks) == 6
    return b"\n".join([*lines[:-6], *masks]) + b"\n"


def _mask_block(
    get_func: str, set_func: str, get_level: str, set_level: str
) -> DumpStateBlock:
    """A minimal block whose masks are the four direction lines."""
    lines = [
        "1",
        "1",
        "0",
        "10 ",
        "10 20 30 ",
        get_func,
        set_func,
        get_level,
        set_level,
        "0x0",
        "0x0",
    ]
    return DumpStateBlock(lines=tuple(lines), preamp_index=3)


@pytest.mark.parametrize(
    ("model_id", "model_name", "hamlib_version", "expected_preamp"),
    _RECORDED_DUMP_STATE_CASES,
)
async def test_dump_state_control_support_parses_recorded_masks(
    model_id: int,
    model_name: str,
    hamlib_version: str,
    expected_preamp: tuple[int, ...],
) -> None:
    """MOR-181: every recorded reply lists all six controls, both directions."""
    del model_name
    async with FakeRigctldServer(
        state=_recorded_dump_state(model_id, hamlib_version)
    ) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        await transport.connect()
        try:
            block = await transport.query_dump_state()
        finally:
            await transport.close()

    assert parse_dump_state_preamp_values(block) == expected_preamp
    assert parse_dump_state_control_support(block) == _ALL_SUPPORTED


def test_dump_state_control_support_flex6500_lists_preamp_only() -> None:
    """MOR-181: the FLEX-6500 masks (MUTE / PREAMP only) gate five tags."""
    block = _mask_block(*[mask.decode("ascii") for mask in _FLEX_6500_MASKS[:4]])
    assert parse_dump_state_control_support(block) == RigctldControlSupport(
        preamp=True,
        attenuator=False,
        rf_gain=False,
        af_level=False,
        nb=False,
        nr=False,
    )


def test_dump_state_control_support_needs_both_directions() -> None:
    """A control listed for reading only (or setting only) is unsupported."""
    assert (
        parse_dump_state_control_support(_mask_block("0x2", "0x0", "0x1", "0x1")).nb
        is False
    )
    assert (
        parse_dump_state_control_support(_mask_block("0x0", "0x0", "0x1", "0x0")).preamp
        is False
    )
    assert (
        parse_dump_state_control_support(_mask_block("0x2", "0x2", "0x0", "0x0")).preamp
        is False
    )


def test_dump_state_control_support_unparsable_is_unknown() -> None:
    """No masks to read means no statement: callers keep declaring the tags."""
    assert (
        parse_dump_state_control_support(DumpStateBlock(lines=(), preamp_index=-1))
        is None
    )
    short = DumpStateBlock(lines=("1", "1", "0", "10 ", "10 20 30 "), preamp_index=3)
    assert parse_dump_state_control_support(short) is None
    garbled = _mask_block("0x2", "0x2", "zz", "0x1")
    assert parse_dump_state_control_support(garbled) is None


def test_acquisition_profile_marks_unlisted_controls_unsupported() -> None:
    """The contract carries the mask statement: unlisted paths cannot poll."""
    flex = RigctldControlSupport(
        preamp=True,
        attenuator=False,
        rf_gain=False,
        af_level=False,
        nb=False,
        nr=False,
    )
    profile = build_external_rigctld_acquisition_profile(
        vfo_supported=True, control_support=flex
    )
    assert profile.capability_for(
        FieldPath.receiver("main", "operator_controls", "preamp")
    ).can_poll
    for name in ("att", "rf_gain", "af_level"):
        assert not profile.capability_for(
            FieldPath.receiver("main", "operator_controls", name)
        ).can_poll
    for name in ("nb", "nr"):
        assert not profile.capability_for(
            FieldPath.receiver("main", "operator_toggles", name)
        ).can_poll

    full = build_external_rigctld_acquisition_profile(vfo_supported=True)
    assert full.capability_for(
        FieldPath.receiver("main", "operator_controls", "rf_gain")
    ).can_poll


async def test_rigctld_capabilities_follow_the_daemon_masks() -> None:
    """MOR-181: a FLEX-6500-shaped daemon offers preamp only.

    The tags, the web capability document and the poll loops follow the
    same statement: five tags withdraw and no unlisted control is asked.
    """
    raw = _dump_state_with_replacement_masks(
        "rigctld_dump_state_1_4_7_2.txt", _FLEX_6500_MASKS
    )
    async with FakeRigctldServer(state=FakeRigctldState(dump_state_raw=raw)) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert radio.provider_preamp_values == (10,)
            assert radio.capabilities == {
                "tx",
                "vfo",
                "preamp",
                "filter_width_readback",
            }

            server.commands_seen.clear()
            adapter = RigctldClientObservationAdapter(radio)
            assert [item.path.name for item in await adapter.read_slow_controls()] == [
                "preamp"
            ]
            assert server.commands_seen == ["l PREAMP"]
            medium = await adapter.read_freq_mode_controls()
            assert [item.path.name for item in medium] == [
                "freq_hz",
                "mode",
                "filter_width",
            ]
            assert "l RF" not in server.commands_seen
            assert "l AF" not in server.commands_seen

            web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
            try:
                await web.start()
                status, capabilities = await _request(
                    web.port, "GET", "/api/v1/capabilities"
                )
                assert status == 200, capabilities
                assert "preamp" in capabilities["capabilities"]
                for tag in ("attenuator", "rf_gain", "af_level", "nb", "nr"):
                    assert tag not in capabilities["capabilities"]
            finally:
                await web.stop()
        finally:
            await radio.disconnect()


async def test_rigctld_unreadable_masks_keep_declaring_the_controls() -> None:
    """MOR-181: missing mask information must not remove controls."""
    refusing = FakeRigctldBehavior(unsupported_commands={r"+\dump_state"})
    async with FakeRigctldServer(behavior=refusing) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert {
                "rf_gain",
                "af_level",
                "preamp",
                "attenuator",
                "nb",
                "nr",
            } <= radio.capabilities
        finally:
            await radio.disconnect()

    garbled_masks = (b"0x2", b"0x2", b"0x1", b"0x1", b"0x0", b"zz")
    raw = _dump_state_with_replacement_masks(
        "rigctld_dump_state_1_4_7_2.txt", garbled_masks
    )
    async with FakeRigctldServer(state=FakeRigctldState(dump_state_raw=raw)) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            # The preamp values still parse; the mask tail says nothing.
            assert radio.provider_preamp_values == (10,)
            assert {
                "rf_gain",
                "af_level",
                "preamp",
                "attenuator",
                "nb",
                "nr",
            } <= radio.capabilities
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["FT-991A", "IC-7300"])
async def test_ptt_off_reaches_daemon_while_radio_not_ready(model: str) -> None:
    """MOR-6327: our own PTT release is still sent while ``radio_ready`` is false."""
    from rigplane.backends.rigctld_client.observations import (
        RigctldClientObservationAdapter,
    )

    behavior = FakeRigctldBehavior(malformed_responses={"f": b"RPRT -5\n"})
    async with FakeRigctldServer(behavior=behavior) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port, model=model)
        await radio.connect()
        try:
            adapter = RigctldClientObservationAdapter(radio)
            for _ in range(3):
                with pytest.raises(CommandError):
                    await adapter.read_freq()
            assert radio.serial_no_reply is True
            assert radio.radio_ready is False
            server.commands_seen.clear()
            result = await radio.actuate(
                EffectToken(7, 3, "off"),
                ActuationOperation.FORCE_RECEIVE,
                is_current=lambda: True,
            )
            assert result is ActuationResult.ACCEPTED
            assert "T 0" in server.commands_seen
        finally:
            await radio.disconnect()


# ---------------------------------------------------------------------------
# Meters and output power (MOR-6177)
# ---------------------------------------------------------------------------

#: The daemon's mask lines list the four levels both ways (the dummy rig's
#: recorded masks do): every meter exists and RFPOWER is settable.
_ALL_LEVELS = RigctldLevelSupport(
    strength=True,
    power_meter=True,
    swr=True,
    rfpower_get=True,
    rfpower_set=True,
)

#: A daemon that lists PREAMP only (the MOR-181 FLEX-6500 shape): no meter
#: level and no RFPOWER in either direction.
_NO_METER_MASKS = ("0x1", "0x1")


def _no_meter_state() -> FakeRigctldState:
    return FakeRigctldState(
        dump_state_get_level=_NO_METER_MASKS[0],
        dump_state_set_level=_NO_METER_MASKS[1],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_id", "hamlib_version"),
    [(1036, "4_7_2"), (2037, "4_7_2")],
)
async def test_dump_state_level_support_parses_recorded_masks(
    model_id: int, hamlib_version: str
) -> None:
    """MOR-6177: the recorded FT-891 and TS-590SG replies list all four."""
    async with FakeRigctldServer(
        state=_recorded_dump_state(model_id, hamlib_version)
    ) as server:
        transport = RigctldTransport(host=server.host, port=server.port)
        await transport.connect()
        try:
            block = await transport.query_dump_state()
        finally:
            await transport.close()

    assert parse_dump_state_level_support(block) == _ALL_LEVELS


def test_dump_state_level_support_tracks_get_and_set_separately() -> None:
    """Get and set are separate statements: RFPOWER set needs its own bit."""
    block = _mask_block("0x0", "0x0", hex((1 << 30) | (1 << 28)), hex(1 << 12))
    assert parse_dump_state_level_support(block) == RigctldLevelSupport(
        strength=True,
        power_meter=False,
        swr=True,
        rfpower_get=False,
        rfpower_set=True,
    )


def test_dump_state_level_support_unparsable_is_none() -> None:
    """No masks to read means no statement: no meter exists on it."""
    assert (
        parse_dump_state_level_support(DumpStateBlock(lines=(), preamp_index=-1))
        is None
    )
    short = DumpStateBlock(lines=("1", "1", "0", "10 ", "10 20 30 "), preamp_index=3)
    assert parse_dump_state_level_support(short) is None
    garbled = _mask_block("0x2", "0x2", "zz", "0x1")
    assert parse_dump_state_level_support(garbled) is None


@pytest.mark.asyncio
async def test_rigctld_meters_decode_hamlib_units() -> None:
    state = FakeRigctldState(strength_db=-6, power_meter=0.5, swr=1.5)
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert await radio.get_s_meter() == -6
            assert await radio.get_power_meter() == 128
            assert await radio.get_swr() == pytest.approx(1.5)
        finally:
            await radio.disconnect()


def test_parse_swr_rejects_readings_below_unity() -> None:
    """MOR-6449: an SWR below 1.0 is a broken daemon, not a reading.

    ``get_swr`` promises a calibrated ratio of 1.0 or more; the parser
    must refuse 0..1 instead of passing it through as a true ratio.
    """
    assert _parse_swr("1.0") == pytest.approx(1.0)
    assert _parse_swr("1.5") == pytest.approx(1.5)
    for bad in ("0.0", "0.5", "0.999", "-1.0", "nan", "inf", "-inf", "bogus", ""):
        with pytest.raises(CommandError, match="[Ii]nvalid SWR|[Mm]alformed SWR"):
            _parse_swr(bad)


@pytest.mark.asyncio
async def test_rigctld_meter_methods_refuse_levels_the_daemon_does_not_list() -> None:
    """An unlisted level fails loud; a refused power set never reaches the wire."""
    async with FakeRigctldServer(state=_no_meter_state()) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            with pytest.raises(CommandError):
                await radio.get_s_meter()
            with pytest.raises(CommandError):
                await radio.get_power_meter()
            with pytest.raises(CommandError):
                await radio.get_swr()
            with pytest.raises(CommandError):
                await radio.get_rf_power()
            with pytest.raises(CommandError):
                await radio.set_rf_power(100)
            assert not any(
                command.startswith(("l STRENGTH", "l RFPOWER", "l SWR", "L RFPOWER"))
                for command in server.commands_seen
            )
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_rigctld_capabilities_include_meters_but_never_power_control() -> None:
    """Meters follow the daemon listing; power ON/OFF is never offered."""
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert "meters" in radio.capabilities
            assert "power_control" not in radio.capabilities
        finally:
            await radio.disconnect()

    async with FakeRigctldServer(state=_no_meter_state()) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert "meters" not in radio.capabilities
            assert "power_control" not in radio.capabilities
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_rf_power_methods_refuse_even_when_the_daemon_lists_rfpower() -> None:
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert not radio.supports_command("get_rf_power")
            assert not radio.supports_command("set_rf_power")
            before = list(server.commands_seen)
            with pytest.raises(CommandError, match="RFPOWER"):
                await radio.get_rf_power()
            with pytest.raises(CommandError, match="RFPOWER"):
                await radio.set_rf_power(255)
            assert server.commands_seen == before
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_rigctld_reconnect_forgets_level_support() -> None:
    """MOR-6177: the meter/power listing joins the shared forget path.

    A reconnect starts with no meters and no power level -- never the
    previous daemon's listing. Here the same address stops answering
    the capability block, so the statement is unknown again.
    """
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        assert "meters" in radio.capabilities
        assert radio.supports_command("get_s_meter")

        await radio.disconnect()
        server.behavior.unsupported_commands.add("+\\dump_state")
        await radio.connect()
        try:
            assert radio._level_support is None  # noqa: SLF001
            assert "meters" not in radio.capabilities
            assert not radio.supports_command("get_s_meter")
            assert not radio.supports_command("set_rf_power")
        finally:
            await radio.disconnect()


def test_supports_command_gates_meters_and_rf_power_on_the_daemon_listing() -> None:
    radio = RigctldClientRadio(host="127.0.0.1", port=4532)
    for command in (
        "get_s_meter",
        "get_power_meter",
        "get_swr",
        "get_rf_power",
        "set_rf_power",
    ):
        assert not radio.supports_command(command)
    radio._level_support = _ALL_LEVELS
    for command in (
        "get_s_meter",
        "get_power_meter",
        "get_swr",
        "get_rf_power",
        "set_rf_power",
    ):
        assert radio.supports_command(command)
    radio._level_support = RigctldLevelSupport(
        strength=True,
        power_meter=False,
        swr=False,
        rfpower_get=True,
        rfpower_set=False,
    )
    assert radio.supports_command("get_s_meter")
    assert not radio.supports_command("get_power_meter")
    assert radio.supports_command("get_rf_power")
    assert not radio.supports_command("set_rf_power")


@pytest.mark.asyncio
async def test_powerstat_remains_refused_without_wire_traffic() -> None:
    """MOR-433 stands: external rigctld exposes no power-STATE surface."""
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            with pytest.raises(CommandError):
                await radio.get_powerstat()
            with pytest.raises(CommandError):
                await radio.set_powerstat(False)
            assert not any("powerstat" in command for command in server.commands_seen)
        finally:
            await radio.disconnect()


def test_provider_meter_calibrations_is_the_one_typed_lookup() -> None:
    """Every radio class answers the lookup; only well-shaped tables do.

    The meter twin of ``provider_preamp_values``: a profile-less Hamlib
    radio states its scale geometry, while a test double's ``Mock`` or a
    malformed table resolves to ``None`` instead of reaching
    ``json.dumps``.
    """
    assert "MeterCalibrationCapable" in canonical_radio_protocol.__all__
    assert (
        provider_meter_calibrations(RigctldClientRadio(host="127.0.0.1", port=0)) == {}
    )
    assert provider_meter_calibrations(MagicMock()) is None
    assert provider_meter_calibrations(SimpleNamespace(model="Mystery Rig")) is None
    assert (
        provider_meter_calibrations(
            SimpleNamespace(provider_meter_calibrations=MagicMock())
        )
        is None
    )
    assert (
        provider_meter_calibrations(
            SimpleNamespace(provider_meter_calibrations=[("s_meter", [])])
        )
        is None
    )
    good = {"s_meter": [{"raw": 0, "actual": -54.0, "label": "S0"}]}
    assert provider_meter_calibrations(
        SimpleNamespace(provider_meter_calibrations=good)
    ) == {"s_meter": [{"raw": 0, "actual": -54.0, "label": "S0"}]}
    assert (
        provider_meter_calibrations(
            SimpleNamespace(
                provider_meter_calibrations={
                    "s_meter": [{"raw": True, "actual": -54.0, "label": "S0"}]
                }
            )
        )
        is None
    )
    assert (
        provider_meter_calibrations(
            SimpleNamespace(
                provider_meter_calibrations={"s_meter": [{"raw": 0, "actual": -54.0}]}
            )
        )
        is None
    )


@pytest.mark.asyncio
async def test_web_capabilities_publish_hamlib_meter_calibrations() -> None:
    """A profile-less Hamlib radio still gets truthful S-unit and SWR scales.

    STRENGTH is dB relative to S9 and SWR is a true ratio in Hamlib's own
    contract, so the provider publishes the standard scale geometry through
    the existing ``meterCalibrations`` document.
    """
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        try:
            await web.start()
            status, capabilities = await _request(
                web.port, "GET", "/api/v1/capabilities"
            )
            assert status == 200, capabilities
            tables = capabilities["meterCalibrations"]
            s9 = [point for point in tables["s_meter"] if point["label"] == "S9"]
            assert s9 and s9[0]["actual"] == 0.0
            assert tables["s_meter"][0]["label"] == "S0"
            assert tables["swr"][0]["actual"] == 1.0
        finally:
            await web.stop()
            await radio.disconnect()

    async with FakeRigctldServer(state=_no_meter_state()) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        try:
            await web.start()
            status, capabilities = await _request(
                web.port, "GET", "/api/v1/capabilities"
            )
            assert status == 200, capabilities
            assert "meterCalibrations" not in capabilities
        finally:
            await web.stop()
            await radio.disconnect()


async def test_rigctld_reconnect_forgets_control_support() -> None:
    """MOR-181: the control masks are forgotten on every new connection.

    A FLEX-6500-shaped daemon declares preamp only; after an explicit
    reconnect the same address refuses the capability block, so support
    is unknown again and all six tags stay declared instead of keeping
    the previous radio's statement.
    """
    raw = _dump_state_with_replacement_masks(
        "rigctld_dump_state_1_4_7_2.txt", _FLEX_6500_MASKS
    )
    async with FakeRigctldServer(state=FakeRigctldState(dump_state_raw=raw)) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        assert radio.capabilities == {
            "tx",
            "vfo",
            "preamp",
            "filter_width_readback",
        }

        await radio.disconnect()
        server.behavior.unsupported_commands.add(r"+\dump_state")
        await radio.connect()
        try:
            assert radio.provider_preamp_values == ()
            assert {
                "rf_gain",
                "af_level",
                "preamp",
                "attenuator",
                "nb",
                "nr",
            } <= radio.capabilities
        finally:
            await radio.disconnect()
