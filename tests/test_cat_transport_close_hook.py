"""MOR-4936: CAT and rigctld use the shared physical-close release barrier."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from rigplane.backends.rigctld_client.radio import RigctldClientRadio
from rigplane.backends.rigctld_client.transport import RigctldTransport
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.backends.yaesu_cat.transport import YaesuCatTransport
from rigplane.core.priority_exchange import ExchangeTier
from rigplane.core.state_store import StateStore
from rigplane.core.transport_close import TransportCloseHook
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.runtime.managed_tx_state import (
    AbortOperation,
    ActuationOperation,
    EffectToken,
)

pytestmark = pytest.mark.timeout(15)


async def test_shared_hook_accepts_a_release_future(virtual_clock):
    release = asyncio.get_running_loop().create_future()
    hook = TransportCloseHook(lambda: release)
    closing = asyncio.create_task(hook.before_close())
    await virtual_clock.elapse(0)
    assert not closing.done()
    release.set_result(None)
    await virtual_clock.elapse(0)
    closing.result()


class Stream:
    def __init__(self):
        self.events = []
        self.closes = 0
        self.closed = asyncio.Event()
        self.drain_entered = asyncio.Event()
        self.drain_gate = None
        self.fail_read = None
        self.fail_stale = None
        self.fail_drain = None
        self.stray_first = False
        self.read_gate = None
        self.stale_gate = None
        self.resist_drain_cancel = False
        self.close_gate = None
        self.keyed = False
        self.last = b""

    def write(self, data):
        assert not self.closes
        self.last = data
        self.events.append(data)
        if data in (b"TX1;", b"T 1\n"):
            self.keyed = True
        if data in (b"TX0;", b"T 0\n"):
            self.keyed = False

    async def drain(self):
        self.drain_entered.set()
        if self.drain_gate is not None:
            try:
                await self.drain_gate.wait()
            except asyncio.CancelledError:
                if not self.resist_drain_cancel:
                    raise
                await self.drain_gate.wait()
        if self.fail_drain is not None:
            failure, self.fail_drain = self.fail_drain, None
            raise failure

    async def read(self, size):
        if self.stale_gate is not None:
            await self.stale_gate.wait()
        if self.fail_stale is not None:
            failure, self.fail_stale = self.fail_stale, None
            if isinstance(failure, BaseException):
                raise failure
            return failure
        raise TimeoutError

    async def readline(self):
        if self.stray_first:
            self.stray_first = False
            return b"stray\n"
        if self.read_gate is not None:
            await self.read_gate.wait()
        if self.fail_read is not None:
            failure, self.fail_read = self.fail_read, None
            if isinstance(failure, BaseException):
                raise failure
            return failure
        return b"0\n" if self.last == b"t\n" else b"RPRT 0\n"

    async def readuntil(self, separator):
        if self.last == b"TX;":
            return b"TX1;" if self.keyed else b"TX0;"
        raise TimeoutError

    def is_closing(self):
        return bool(self.closes)

    def close(self):
        self.events.append("close")
        self.closes += 1
        asyncio.get_running_loop().call_soon(self.closed.set)

    async def wait_closed(self):
        await self.closed.wait()
        if self.close_gate is not None:
            await self.close_gate.wait()


def make_transport(family):
    stream = Stream()
    if family == "yaesu":
        transport = YaesuCatTransport(device="/nonexistent/mor4936")
        transport._connected = True
    else:
        transport = RigctldTransport(host="fake")
        transport._connection_retired = False
    transport._reader = transport._writer = stream
    return transport, stream


async def write(transport, family, on):
    if family == "yaesu":
        await transport.write(
            f"TX{int(on)};",
            tier=ExchangeTier.ORDINARY if on else ExchangeTier.FORCE_RELEASE,
        )
    else:
        await transport.command(f"T {int(on)}", urgent=not on)


@pytest.mark.parametrize("family", ["yaesu", "rigctld"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_keyed_close_waits_for_unkey_and_preserves_cancel(
    family, cancel, virtual_clock
):
    transport, stream = make_transport(family)
    allowed = asyncio.Event()

    async def release():
        await allowed.wait()
        await write(transport, family, False)

    transport.set_close_hook(TransportCloseHook(release))
    await write(transport, family, True)
    closing = asyncio.create_task(transport.close())
    await virtual_clock.elapse(0)
    if cancel:
        closing.cancel()
    await virtual_clock.elapse(0)
    assert stream.keyed and not stream.closes and not closing.done()
    allowed.set()
    await virtual_clock.elapse(0)
    result = await asyncio.gather(closing, return_exceptions=True)
    assert not stream.keyed and stream.closes == 1 and stream.closed.is_set()
    assert stream.events[-2:] == [b"TX0;" if family == "yaesu" else b"T 0\n", "close"]
    assert isinstance(result[0], asyncio.CancelledError) if cancel else result == [None]


@pytest.mark.parametrize("family", ["yaesu", "rigctld"])
async def test_release_can_reenter_close(family, virtual_clock):
    transport, stream = make_transport(family)
    releases = []

    async def release():
        releases.append(True)
        await write(transport, family, False)
        await transport.close()

    transport.set_close_hook(TransportCloseHook(release))
    closing = asyncio.create_task(transport.close())
    await virtual_clock.elapse(0)
    assert closing.done()
    closing.result()
    assert releases == [True] and stream.closes == 1 and stream.closed.is_set()


@pytest.mark.parametrize("family", ["yaesu", "rigctld"])
@pytest.mark.parametrize("dead", [False, True])
async def test_close_during_inflight_write(family, dead, virtual_clock):
    transport, stream = make_transport(family)
    stream.drain_gate = asyncio.Event()

    async def release():
        await write(transport, family, False)

    transport.set_close_hook(TransportCloseHook(release))
    writing = asyncio.create_task(write(transport, family, True))
    await virtual_clock.elapse(0)
    assert stream.drain_entered.is_set()
    closing = asyncio.create_task(transport.close())
    await virtual_clock.elapse(4.9 if dead else 0)
    assert not stream.closes and not closing.done()
    if not dead:
        stream.drain_gate.set()
    await virtual_clock.elapse(0.2 if dead else 0)
    assert closing.done()
    closing.result()
    assert stream.closes == 1 and stream.closed.is_set()
    if not dead:
        assert not stream.keyed
    writing.cancel()
    await virtual_clock.elapse(0)
    await asyncio.gather(writing, return_exceptions=True)


@pytest.mark.parametrize("family", ["yaesu", "rigctld"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_stuck_unkey_does_not_extend_release_budget(
    family, cancel, virtual_clock
):
    transport, stream = make_transport(family)
    await write(transport, family, True)
    stream.drain_gate = asyncio.Event()
    stream.resist_drain_cancel = True

    async def release():
        await write(transport, family, False)

    transport.set_close_hook(TransportCloseHook(release))
    closing = asyncio.create_task(transport.close())
    await virtual_clock.elapse(4.9)
    assert not stream.closes and not closing.done()
    if cancel:
        closing.cancel()
        await virtual_clock.elapse(0)
        closing.cancel()
    await virtual_clock.elapse(0.2)
    assert closing.done() and stream.closes == 1 and stream.closed.is_set()
    result = await asyncio.gather(closing, return_exceptions=True)
    assert isinstance(result[0], asyncio.CancelledError) if cancel else result == [None]
    stream.drain_gate.set()
    await virtual_clock.elapse(0)


@pytest.mark.parametrize(
    ("phase", "failure"),
    [("read", failure) for failure in ("cancel", "eof", "oserror", "timeout")]
    + [("stale", failure) for failure in ("cancel", "eof", "oserror")]
    + [("write", failure) for failure in ("cancel", "oserror", "timeout")]
    + [("resync", failure) for failure in ("cancel", "eof", "oserror")],
)
async def test_rigctld_interruption_releases_outside_gate_and_lifecycle_lock(
    phase, failure, virtual_clock
):
    transport, stream = make_transport("rigctld")
    releases = []
    allowed = asyncio.Event()

    async def release():
        assert not transport._lifecycle_lock.locked()
        releases.append(True)
        await allowed.wait()
        await write(transport, "rigctld", False)

    transport.set_close_hook(TransportCloseHook(release))
    stream.keyed = True
    generation = []
    transport.bind_provider_generation(advance=lambda: generation.append(True) or 1)
    attribute = {"read": "read", "resync": "read", "stale": "stale", "write": "drain"}[
        phase
    ]
    if phase == "resync":
        stream.stray_first = True
    if failure == "cancel":
        setattr(stream, f"{attribute}_gate", asyncio.Event())
    else:
        setattr(
            stream,
            f"fail_{attribute}",
            {
                "eof": b"",
                "oserror": OSError("lost"),
                "timeout": TimeoutError(),
            }[failure],
        )
    operation = (
        transport.command("F 1")
        if phase == "resync"
        else transport.query("f", response_lines=1)
    )
    request = asyncio.create_task(operation)
    await virtual_clock.elapse(0)
    if failure == "cancel":
        request.cancel()
    await virtual_clock.elapse(0)
    assert releases == [True]
    assert not stream.closes and not generation and not request.done()
    stream.drain_gate = None
    stream.read_gate = stream.stale_gate = None
    allowed.set()
    await virtual_clock.elapse(0)
    assert request.done()
    result = await asyncio.gather(request, return_exceptions=True)
    assert isinstance(result[0], BaseException)
    assert not stream.keyed and stream.closes == 1 and generation == [True]
    assert stream.events[-2:] == [b"T 0\n", "close"]
    await transport.close()


@pytest.mark.parametrize("family", ["yaesu", "rigctld"])
@pytest.mark.parametrize("identity_kind", ["radio", "writer"])
@pytest.mark.parametrize("public_disconnect", [False, True])
async def test_real_composition_releases_before_direct_transport_close(
    family, identity_kind, public_disconnect, tmp_path, virtual_clock
):
    transport, stream = make_transport(family)
    if family == "yaesu":
        radio = YaesuCatRadio("/nonexistent/mor4936")
        transport = radio._transport
        transport._connected = True
        transport._reader = transport._writer = stream
    else:
        radio = RigctldClientRadio(host="fake", transport=transport)
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    store = StateStore()
    store.begin_provider_generation()
    await composition.bind_state_store(store)

    async def complete(operation):
        task = asyncio.create_task(operation)
        await virtual_clock.elapse(0)
        assert task.done()
        return task.result()

    try:
        await complete(
            composition.transport_ready(radio if identity_kind == "radio" else stream)
        )
        keyed = await composition.authority.submit_ptt(True, "owner")
        await complete(keyed.wait_settlement())
        assert stream.keyed
        await complete(radio.disconnect() if public_disconnect else transport.close())
        assert not stream.keyed and stream.closes == 1 and stream.closed.is_set()
    finally:
        termination = asyncio.Event()
        termination.set()
        await complete(composition.shutdown(termination))
        await complete(transport.close())


@pytest.mark.parametrize("family", ["yaesu", "rigctld"])
async def test_close_joins_an_already_running_managed_shutdown(
    family, tmp_path, virtual_clock
):
    transport, stream = make_transport(family)
    if family == "yaesu":
        radio = YaesuCatRadio("/nonexistent/mor4936")
        transport = radio._transport
        transport._connected = True
        transport._reader = transport._writer = stream
    else:
        radio = RigctldClientRadio(host="fake", transport=transport)
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    store = StateStore()
    await composition.bind_state_store(store)
    ready = asyncio.create_task(composition.transport_ready(radio))
    await virtual_clock.elapse(0)
    ready.result()
    keyed = await composition.authority.submit_ptt(True, "owner")
    await virtual_clock.elapse(0)
    await keyed.wait_settlement()
    stream.drain_gate = asyncio.Event()
    termination = asyncio.Event()
    shutdown = asyncio.create_task(composition.shutdown(termination))
    closing = None
    try:
        await virtual_clock.elapse(0)
        assert not shutdown.done()
        closing = asyncio.create_task(transport.close())
        await virtual_clock.elapse(0)
        assert not stream.closes and not closing.done()
        stream.drain_gate.set()
        await virtual_clock.elapse(0)
        assert closing.done() and shutdown.done()
        closing.result()
        shutdown.result()
        assert stream.closes == 1 and stream.closed.is_set()
    finally:
        stream.drain_gate.set()
        termination.set()
        await virtual_clock.elapse(6)
        tasks = [shutdown] + ([] if closing is None else [closing])
        assert all(task.done() for task in tasks)
        await asyncio.gather(*tasks, return_exceptions=True)
        await transport.close()


@pytest.mark.parametrize(
    ("family", "operation"),
    [
        ("yaesu", ActuationOperation.FORCE_RECEIVE),
        ("yaesu", AbortOperation.STOP_CW),
        ("yaesu", AbortOperation.STOP_TUNE),
        ("rigctld", ActuationOperation.FORCE_RECEIVE),
    ],
)
async def test_old_managed_release_task_does_not_wait_on_close_it_caused(
    family, operation, virtual_clock
):
    transport, stream = make_transport(family)
    radio = (
        YaesuCatRadio("/nonexistent/mor4936")
        if family == "yaesu"
        else RigctldClientRadio(host="fake", transport=transport)
    )
    if family == "yaesu":
        transport = radio._transport
        transport._connected = True
        transport._reader = transport._writer = stream
    start = asyncio.Event()
    written = asyncio.Event()

    async def failing_unkey(*args, **kwargs):
        await transport.close()
        written.set()

    if family == "yaesu":
        radio._write = failing_unkey
    else:
        radio._set_ptt = failing_unkey
    radio.read_ptt = AsyncMock(return_value=False)
    radio._read_ptt = AsyncMock(return_value=False)

    async def old_effect():
        await start.wait()
        await radio.actuate(
            EffectToken(1, 1, "off"),
            operation,
            is_current=lambda: True,
        )

    effect = asyncio.create_task(old_effect())

    async def release():
        start.set()
        await effect

    transport.set_close_hook(radio._transport_close_hook)
    radio._transport_close_hook._release = release
    closing = asyncio.create_task(transport.close())
    await virtual_clock.elapse(0)
    assert closing.done() and written.is_set()
    closing.result()
    await effect


@pytest.mark.parametrize("family", ["yaesu", "rigctld"])
async def test_pending_close_refuses_queued_keying(family, virtual_clock):
    transport, stream = make_transport(family)
    stream.drain_gate = asyncio.Event()
    release_started = asyncio.Event()

    async def release():
        release_started.set()
        await write(transport, family, False)

    transport.set_close_hook(TransportCloseHook(release))
    first = asyncio.create_task(write(transport, family, True))
    await virtual_clock.elapse(0)
    second = asyncio.create_task(write(transport, family, True))
    closing = asyncio.create_task(transport.close())
    await virtual_clock.elapse(0)
    assert release_started.is_set()
    stream.drain_gate.set()
    await virtual_clock.elapse(0)
    results = await asyncio.gather(first, second, closing, return_exceptions=True)
    assert results[0] is None and results[2] is None
    assert isinstance(results[1], Exception)
    expected = (
        [b"TX1;", b"TX0;", "close"]
        if family == "yaesu"
        else [b"T 1\n", b"T 0\n", "close"]
    )
    assert stream.events == expected


@pytest.mark.parametrize("family", ["yaesu", "rigctld"])
async def test_replacement_during_release_is_not_closed(family, virtual_clock):
    transport, stream = make_transport(family)
    replacement = Stream()

    async def release():
        await write(transport, family, False)
        await transport.close()
        transport._reader = transport._writer = replacement
        if family == "yaesu":
            transport._connected = True
        else:
            transport._connection_retired = False

    transport.set_close_hook(TransportCloseHook(release))
    closing = asyncio.create_task(transport.close())
    await virtual_clock.elapse(0)
    assert closing.done()
    closing.result()
    assert stream.closes == 1 and stream.closed.is_set()
    assert transport._writer is replacement and not replacement.closes
    with transport._close_hook.release_scope():
        await transport.close()


@pytest.mark.parametrize("family", ["yaesu", "rigctld"])
async def test_reentry_can_retire_two_connections_without_double_close(
    family, virtual_clock
):
    transport, stream = make_transport(family)
    replacement = Stream()

    async def release():
        await transport.close()
        transport._reader = transport._writer = replacement
        if family == "yaesu":
            transport._connected = True
        else:
            transport._connection_retired = False
        await transport.close()

    transport.set_close_hook(TransportCloseHook(release))
    closing = asyncio.create_task(transport.close())
    await virtual_clock.elapse(0)
    assert closing.done()
    closing.result()
    assert stream.closes == replacement.closes == 1


@pytest.mark.parametrize("family", ["yaesu", "rigctld"])
async def test_stale_connect_releases_before_replacement(
    family, monkeypatch, virtual_clock
):
    transport, stream = make_transport(family)
    replacement = Stream()

    async def release():
        if family == "rigctld":
            assert not transport._lifecycle_lock.locked()
        await write(transport, family, False)

    async def reopen(*args, **kwargs):
        assert not stream.keyed and stream.closes == 1 and stream.closed.is_set()
        return replacement, replacement

    transport.set_close_hook(TransportCloseHook(release))
    await write(transport, family, True)
    if family == "yaesu":
        from rigplane.backends.yaesu_cat import transport as module

        transport._link_health.record_failure()
        monkeypatch.setattr(module, "_require_pyserial_asyncio", lambda: None)
        monkeypatch.setattr(module, "open_serial_port", reopen)
    else:
        monkeypatch.setattr(type(transport), "connected", property(lambda self: False))
        monkeypatch.setattr(asyncio, "open_connection", reopen)
    connecting = asyncio.create_task(transport.connect())
    await virtual_clock.elapse(0)
    assert connecting.done()
    connecting.result()
    assert transport._writer is replacement
    with transport._close_hook.release_scope():
        await transport.close()


async def test_yaesu_connect_joins_physical_retirement(monkeypatch, virtual_clock):
    from rigplane.backends.yaesu_cat import transport as module

    transport, stream = make_transport("yaesu")
    stream.close_gate = asyncio.Event()
    replacement = Stream()
    opens = []

    async def reopen(*args, **kwargs):
        opens.append(True)
        return replacement, replacement

    monkeypatch.setattr(module, "_require_pyserial_asyncio", lambda: None)
    monkeypatch.setattr(module, "open_serial_port", reopen)
    closing = asyncio.create_task(transport.close())
    await virtual_clock.elapse(0)
    assert stream.closes == 1 and not closing.done()
    connecting = asyncio.create_task(transport.connect())
    try:
        await virtual_clock.elapse(0)
        assert not opens and not connecting.done()
        stream.close_gate.set()
        await virtual_clock.elapse(0)
        closing.result()
        connecting.result()
        assert opens == [True] and transport._writer is replacement
    finally:
        stream.close_gate.set()
        await virtual_clock.elapse(0)
        await asyncio.gather(closing, connecting, return_exceptions=True)
        await transport.close()


async def test_rigctld_close_waits_for_pending_open(monkeypatch, virtual_clock):
    transport = RigctldTransport(host="fake")
    stream = Stream()
    opened = asyncio.Event()

    async def open_connection(*args, **kwargs):
        await opened.wait()
        return stream, stream

    async def release():
        assert not transport._lifecycle_lock.locked()
        await write(transport, "rigctld", False)

    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    transport.set_close_hook(TransportCloseHook(release))
    connecting = asyncio.create_task(transport.connect())
    await virtual_clock.elapse(0)
    closing = asyncio.create_task(transport.close())
    await virtual_clock.elapse(0)
    opened.set()
    await virtual_clock.elapse(0)
    connecting.result()
    closing.result()
    try:
        assert stream.closes == 1 and stream.closed.is_set()
        assert stream.events == [b"T 0\n", "close"]
        assert not transport.connected
    finally:
        await transport.close()


async def test_yaesu_reconnect_releases_before_provider_invalidation(
    tmp_path, virtual_clock
):
    radio = YaesuCatRadio("/nonexistent/mor4936")
    transport, stream = radio._transport, Stream()
    transport._connected = True
    transport._reader = transport._writer = stream
    replacement = Stream()

    async def reopen():
        transport._connected = True
        transport._reader = transport._writer = replacement
        transport._closing_writer = None
        transport._stats.record_success()

    transport.connect = reopen
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    store = StateStore()
    await composition.bind_state_store(store)

    async def complete(operation, elapsed=0):
        task = asyncio.create_task(operation)
        await virtual_clock.elapse(elapsed)
        assert task.done()
        return task.result()

    await complete(composition.transport_ready(radio))
    poller = radio.create_observation_poller(callback=lambda observations: None)

    def advance():
        assert not stream.keyed and not stream.closes
        stream.events.append("advance")
        return store.begin_provider_generation()

    poller.bind_provider_generation(
        capture=lambda: store.provider_generation, advance=advance
    )
    poller.bind_managed_tx_authority(composition.authority)
    try:
        keyed = await composition.authority.submit_ptt(True, "owner")
        await complete(keyed.wait_settlement())
        assert stream.keyed
        for _ in range(5):
            transport._stats.record_error("link failed")
        await complete(poller._try_reconnect(), 1)
        assert (
            stream.events.index(b"TX0;")
            < stream.events.index("advance")
            < stream.events.index("close")
        )
        assert stream.closes == 1 and transport._writer is replacement
    finally:
        termination = asyncio.Event()
        termination.set()
        await complete(composition.shutdown(termination))
        await complete(transport.close())
