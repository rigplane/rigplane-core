"""MOR-4936: bounded release at the physical close funnels."""

import asyncio

import pytest

from rigplane.core.transport import IcomTransport
from rigplane.core.transport_close import TransportCloseHook
from test_serial_civ_link import _FakeReader, _FakeWriter, _make_link, _OFF, _QUERY


async def test_release_reentry_and_external_join(virtual_clock):
    events = []
    gate = asyncio.Event()

    async def release():
        events.append("release")
        await asyncio.create_task(hook.before_close())
        events.append("reentered")
        await gate.wait()

    hook = TransportCloseHook(release)
    first = asyncio.create_task(hook.before_close())
    await virtual_clock.elapse(0)
    second = asyncio.create_task(hook.before_close())
    await virtual_clock.elapse(0)
    assert events == ["release", "reentered"]
    assert not first.done() and not second.done()
    gate.set()
    await virtual_clock.elapse(0)
    await asyncio.gather(first, second)


async def test_release_scope_does_not_bypass_another_hooks_barrier():
    releases = []

    async def release_first():
        releases.append("first")
        await first.before_close()
        await second.before_close()

    async def release_second():
        releases.append("second")

    first = TransportCloseHook(release_first)
    second = TransportCloseHook(release_second)
    await first.before_close()
    assert releases == ["first", "second"]


async def test_serial_link_down_publishes_loss_before_waiting_for_release(
    virtual_clock,
):
    from rigplane.backends.icom7610 import Icom7610SerialRadio
    from rigplane.runtime._connection_state import RadioConnectionState
    from test_icom7610_serial_radio import _FakeSerialCivLink, _FakeUsbAudioDriver

    audio = _FakeUsbAudioDriver()
    link = _FakeSerialCivLink()
    radio = Icom7610SerialRadio(
        device="/nonexistent/mor4936",
        civ_link=link,
        audio_driver=audio,
    )
    entered, gate = asyncio.Event(), asyncio.Event()
    release = radio._release_tx_before_close

    async def parked_release():
        await release()
        entered.set()
        await gate.wait()

    declaring = None
    try:
        connecting = asyncio.create_task(radio.connect())
        await virtual_clock.elapse(1)
        connecting.result()
        await radio._stop_civ_data_watchdog()
        await radio.start_rx(lambda _: None)
        radio._managed_transport_close_hook = TransportCloseHook(parked_release)
        declaring = asyncio.create_task(radio._declare_serial_link_down())
        await virtual_clock.elapse(0)
        assert entered.is_set() and audio.rx_running
        assert radio.conn_state is RadioConnectionState.RECONNECTING
        assert not radio.connected
        assert not radio.radio_ready
        assert not declaring.done()
        assert link.connected

        gate.set()
        await virtual_clock.elapse(0)
        declaring.result()
        assert radio.conn_state is RadioConnectionState.RECONNECTING
        assert not audio.rx_running
        assert not link.connected
    finally:
        gate.set()
        if declaring is not None:
            await declaring
        stopping = asyncio.create_task(radio.disconnect())
        await virtual_clock.elapse(5)
        stopping.result()


async def test_release_bound_does_not_join_resistant_cancellation(
    virtual_clock, monkeypatch
):
    gate = asyncio.Event()
    cancelled = asyncio.Event()

    async def release():
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await gate.wait()

    hook = TransportCloseHook(release)
    closing = asyncio.create_task(hook.before_close())
    await virtual_clock.elapse(4.9)
    assert not closing.done()
    await virtual_clock.elapse(0.2)
    assert closing.done()
    closing.result()
    assert cancelled.is_set()
    gate.set()
    await virtual_clock.elapse(0)


class _YieldingWriter(_FakeWriter):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.closed_on_loop = asyncio.Event()
        self.closes = 0

    def close(self):
        self.closes += 1
        super().close()
        asyncio.get_running_loop().call_soon(self.closed_on_loop.set)

    async def wait_closed(self):
        await self.closed_on_loop.wait()
        await super().wait_closed()


@pytest.mark.parametrize("cancel_write", [False, True])
async def test_serial_close_during_inflight_write(cancel_write, virtual_clock):
    drain = asyncio.Event()
    release_started = asyncio.Event()
    release_allowed = asyncio.Event()
    events = []
    writer = _YieldingWriter(drain_gate=drain)
    link, _, _ = await _make_link(writer=writer)

    async def release():
        events.append("release")
        release_started.set()
        await release_allowed.wait()
        await link.send_written(_OFF)
        events.append("off-written")

    link.set_close_hook(TransportCloseHook(release))
    writing = asyncio.create_task(link.send_written(_QUERY))
    await writer.drain_started.wait()
    if cancel_write:
        writing.cancel()
        closing = writing
    else:
        closing = asyncio.create_task(link.disconnect())
    await virtual_clock.elapse(0)
    assert release_started.is_set()
    assert not writer.closed
    assert not closing.done()
    drain.set()
    release_allowed.set()
    await virtual_clock.elapse(0)
    result = await asyncio.gather(closing, writing, return_exceptions=True)
    assert events == ["release", "off-written"]
    assert writer.writes[-1].endswith(_OFF + b"\xfd")
    assert writer.closed and writer.closed_on_loop.is_set()
    if cancel_write:
        assert isinstance(result[0], asyncio.CancelledError)


async def test_serial_release_cancel_retires_without_recursive_release(virtual_clock):
    drain = asyncio.Event()
    writer = _YieldingWriter(drain_gate=drain)
    link, _, _ = await _make_link(writer=writer)
    releases = []

    async def release():
        releases.append(True)
        with hook.release_scope():
            off = asyncio.create_task(link.send_written(_OFF))
        await writer.drain_started.wait()
        off.cancel()
        await asyncio.gather(off, return_exceptions=True)

    hook = TransportCloseHook(release)
    link.set_close_hook(hook)
    closing = asyncio.create_task(link.disconnect())
    await virtual_clock.elapse(0)
    assert closing.done()
    closing.result()
    assert releases == [True]
    assert writer.closed_on_loop.is_set()


@pytest.mark.parametrize("cancel", [False, True])
async def test_lan_waits_for_release_and_yielding_close(cancel, virtual_clock):
    transport = IcomTransport()
    transport._udp_close_event = asyncio.Event()
    release_started = asyncio.Event()
    gate = asyncio.Event()
    events = []

    class Udp:
        def close(self):
            events.append("close")
            asyncio.get_running_loop().call_soon(transport._udp_close_event.set)

    async def release():
        events.append("release")
        release_started.set()
        await gate.wait()
        events.append("off-written")

    transport._udp_transport = Udp()
    transport.set_close_hook(TransportCloseHook(release))
    closing = asyncio.create_task(transport.disconnect())
    await virtual_clock.elapse(0)
    assert release_started.is_set()
    if cancel:
        closing.cancel()
    await virtual_clock.elapse(0)
    assert events == ["release"]
    assert not closing.done()
    gate.set()
    result = await asyncio.gather(closing, return_exceptions=True)
    assert events == ["release", "off-written", "close"]
    assert transport._udp_close_event.is_set()
    assert isinstance(result[0], asyncio.CancelledError) if cancel else result == [None]


async def test_serial_reentrant_close_retires_once(virtual_clock):
    writer = _YieldingWriter()
    link, _, _ = await _make_link(writer=writer)

    async def release():
        await link.send_written(_OFF)
        await link.disconnect()

    link.set_close_hook(TransportCloseHook(release))
    closing = asyncio.create_task(link.disconnect())
    await virtual_clock.elapse(0)
    assert closing.done()
    closing.result()
    assert writer.closes == 1
    assert writer.closed_on_loop.is_set()


async def test_serial_stuck_write_waits_for_release_budget(virtual_clock):
    drain = asyncio.Event()
    writer = _YieldingWriter(drain_gate=drain)
    link, _, _ = await _make_link(writer=writer)
    release_started = asyncio.Event()

    async def release():
        release_started.set()
        await link.send_written(_OFF)

    link.set_close_hook(TransportCloseHook(release))
    writing = asyncio.create_task(link.send_written(_QUERY))
    await writer.drain_started.wait()
    closing = asyncio.create_task(link.disconnect())
    await virtual_clock.elapse(4.9)
    assert release_started.is_set()
    assert not writer.closed
    assert not closing.done()
    await virtual_clock.elapse(0.2)
    assert closing.done()
    closing.result()
    assert writer.closed_on_loop.is_set()
    await asyncio.gather(writing, return_exceptions=True)


@pytest.mark.parametrize("mounted", [False, True], ids=["legacy", "composition"])
async def test_real_serial_link_close_releases_managed_lease(
    mounted, tmp_path, monkeypatch, virtual_clock
):
    from rigplane.backends.icom7610 import Icom7610SerialRadio
    from rigplane.core.state_store import StateStore
    from rigplane.core.tx_safety import TxOwner, TxSource
    from rigplane.runtime.managed_tx_composition import (
        ManagedTxComposition,
        install_managed_tx_composition,
    )
    from test_serial_managed_tx_teardown import _TxLink
    from test_icom7610_serial_radio import _FakeUsbAudioDriver

    monkeypatch.setenv("RIGPLANE_MANAGED_TX", "1")
    responder = _TxLink()
    await responder.connect()
    reader = _FakeReader()
    responses = []

    class Writer(_YieldingWriter):
        def write(self, frame):
            super().write(frame)

            async def respond():
                await responder.send(frame)
                while not responder._responses.empty():
                    reader.push(responder._responses.get_nowait())

            responses.append(asyncio.create_task(respond()))

    writer = Writer()
    link, _, _ = await _make_link(writer=writer, reader=reader)
    radio = Icom7610SerialRadio(
        device="/nonexistent/mor4936",
        civ_link=link,
        audio_driver=_FakeUsbAudioDriver(),
    )

    async def complete(operation):
        task = asyncio.create_task(operation)
        await virtual_clock.elapse(6)
        assert task.done()
        return task.result()

    composition = None
    if mounted:
        composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
        install_managed_tx_composition(radio, composition)
        store = StateStore()
        store.begin_provider_generation()
        await composition.bind_state_store(store)
    try:
        await complete(radio.connect())
        await radio._stop_civ_data_watchdog()
        if mounted:
            keyed = await composition.authority.submit_ptt(True, "owner")
            await complete(keyed.wait_settlement())
        else:
            await complete(radio.rearm_managed_tx())
            await complete(
                radio._managed_tx_runtime.request_on(
                    TxOwner(TxSource.WEBSOCKET, "owner")
                )
            )
        assert responder.ptt
        await complete(link.disconnect())
        assert not responder.ptt
        assert writer.closed_on_loop.is_set()
        assert writer.closes == 1
    finally:
        await complete(radio.disconnect())
        if composition is not None:
            termination = asyncio.Event()
            termination.set()
            await complete(composition.shutdown(termination))
        await asyncio.gather(*responses)


async def test_serial_replacement_during_release_keeps_new_writer(virtual_clock):
    from test_serial_civ_link import _install_replacement

    writer = _YieldingWriter()
    replacement = _YieldingWriter()
    link, _, _ = await _make_link(writer=writer)
    old_worker = link._writer_task

    async def release():
        _install_replacement(link, replacement)

    link.set_close_hook(TransportCloseHook(release))
    closing = asyncio.create_task(link.disconnect())
    await virtual_clock.elapse(0)
    assert closing.done()
    closing.result()
    assert writer.closed_on_loop.is_set()
    assert old_worker.done()
    assert not replacement.closed
    assert link._writer is replacement
    with link._close_hook.release_scope():
        await link.disconnect()


@pytest.mark.parametrize("replace", [False, True], ids=["reentry", "replacement"])
async def test_lan_release_keeps_resource_identity(replace, virtual_clock):
    transport = IcomTransport()
    closed = asyncio.Event()
    transport._udp_close_event = closed
    closes = []
    replacement = object()

    class Udp:
        def close(self):
            closes.append(self)
            asyncio.get_running_loop().call_soon(closed.set)

    original = Udp()
    transport._udp_transport = original

    async def release():
        if replace:
            transport._udp_transport = replacement
        else:
            await transport.disconnect()

    transport.set_close_hook(TransportCloseHook(release))
    closing = asyncio.create_task(transport.disconnect())
    await virtual_clock.elapse(0)
    assert closing.done()
    closing.result()
    assert closes == [original]
    assert closed.is_set()
    assert transport._udp_transport is (replacement if replace else None)


@pytest.mark.parametrize("release", [False, True])
async def test_queued_managed_release_carries_reentry_scope(release):
    from rigplane.commands.commander import Priority
    from rigplane.runtime.radio import CoreRadio, RadioConnectionState

    radio = CoreRadio("192.0.2.1", "user", "password", model="IC-7610")
    radio._conn_state = RadioConnectionState.CONNECTED
    radio._civ_transport = object()
    calls = []

    async def release_tx():
        calls.append("release")

    radio._managed_transport_close_hook = TransportCloseHook(release_tx)

    async def execute(*args, **kwargs):
        await radio._park_managed_tx()

    class Commander:
        async def send(self, *args, dispatch=None, **kwargs):
            assert dispatch is not None
            # A previously started worker does not inherit the submitter's context.
            return await asyncio.create_task(dispatch())

    radio._commander = Commander()
    radio._civ_runtime._execute_civ_raw = execute
    try:
        await radio._send_civ_raw(
            b"\xfe\xfe\x98\xe0\x17\xff\xfd",
            priority=Priority.ABORT if release else Priority.IMMEDIATE,
            is_current=lambda: True,
            reply_timeout=None if release else 0.1,
        )
        assert calls == ([] if release else ["release"])
    finally:
        radio._commander = None
        radio._civ_transport = None
        radio._conn_state = RadioConnectionState.DISCONNECTED
        await radio.disconnect()
