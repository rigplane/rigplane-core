"""External provider polling through the production managed composition."""

import asyncio

from collections.abc import Awaitable, Callable

from fake_rigctld import FakeRigctldBehavior, FakeRigctldServer
from rigplane.backends.rigctld_client.radio import RigctldClientRadio
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.web import server as web_server
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import (
    attach_managed_tx_composition,
    prepare_managed_tx_observation_generation,
)
from rigplane.testing.timing import (
    VirtualClock,
    await_until,
    await_until_released,
)


import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from rigplane import cli
from rigplane.backends.rigctld_client import radio as provider_module
from rigplane.core.command_dispatch import (
    enqueue_command_intent,
    prepare_command_intent,
)
from rigplane.core.priority_exchange import ExchangeTier
from rigplane.exceptions import CommandError
from rigplane.rigctld.contract import RigctldConfig
from rigplane.rigctld.server import RigctldServer
from rigplane.runtime._poller_types import CommandQueue, PttOff, PttOn, SetNB
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.runtime.managed_tx_effect_lane import ManagedTxEffectLane
from rigplane.runtime.managed_tx_authority import ShutdownResult
from rigplane.runtime.managed_tx_state import (
    ManagedTxEffect,
    ActuationOperation,
    ActuationResult,
    EffectToken,
    ManagedTxOutcome,
)
from integration.test_tx_under_fault_matrix import _RigctldKeyClient, _http_json


async def test_external_provider_managed_web_startup(tmp_path):
    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
        install_managed_tx_composition(radio, composition)
        await radio.connect()
        server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        prepare_managed_tx_observation_generation(server)
        await composition.transport_ready(radio)
        await composition.bind_state_store(server.command_state_store)
        attach_managed_tx_composition(server, composition)
        try:
            await server.start()
            assert server._state_poller._managed_tx_authority is composition.authority
            assert (
                server.command_queue.capture_connection_generation()
                is radio._transport._writer
            )
        finally:
            await composition.shutdown(asyncio.Event())
            await server.stop()
            await radio.disconnect()


@pytest.fixture
async def managed(tmp_path):
    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
        install_managed_tx_composition(radio, composition)
        await radio.connect()
        server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        prepare_managed_tx_observation_generation(server)
        await composition.transport_ready(radio)
        await composition.bind_state_store(server.command_state_store)
        attach_managed_tx_composition(server, composition)
        queue = server.command_queue
        queue.register_session("operator")
        poller = radio.create_observation_poller(
            callback=lambda _: None, command_queue=queue
        )
        poller.bind_managed_tx_authority(composition.authority)
        poller.bind_provider_generation(
            capture=lambda: server.command_state_store.provider_generation
        )
        rig = SimpleNamespace(
            fake=fake,
            radio=radio,
            composition=composition,
            authority=composition.authority,
            server=server,
            queue=queue,
            poller=poller,
        )
        try:
            yield rig
        finally:
            await composition.shutdown(asyncio.Event())
            await poller.stop()
            await radio.disconnect()


def _enqueue_intent(rig):
    intent = replace(
        prepare_command_intent(
            rig.radio,
            "set_af_level",
            {"level": 128, "receiver": 0},
            source="websocket",
            command_id="rich-envelope",
            session_id="operator",
        ),
        timeout=10.0,
    )
    reply = asyncio.get_running_loop().create_future()
    enqueue_command_intent(
        rig.queue,
        intent,
        future=reply,
        command_id=intent.id,
        source=intent.source,
        session_id="operator",
        command_service=rig.server.command_service,
        timeout=intent.timeout,
        expires_at_monotonic=time.monotonic() + 10,
        provider_generation=rig.server.command_state_store.provider_generation,
        connection_generation=rig.queue.capture_connection_generation(),
    )
    return intent, reply


@pytest.mark.parametrize(
    "change", ["none", "deny", "provider", "connection", "session", "expiry"]
)
async def test_rich_intent_shared_leaf_rechecks_currency(managed, monkeypatch, change):
    rig = managed
    intent, reply = _enqueue_intent(rig)
    seen = []
    leaf = provider_module.execute_command_intent
    admit = rig.authority.admit_managed_write

    async def admission(received):
        assert received is intent
        if change == "provider":
            rig.server.command_state_store.begin_provider_generation()
        elif change == "connection":
            await rig.radio.disconnect()
            await rig.radio.connect()
        elif change == "session":
            rig.queue.unregister_session("operator")
        elif change == "expiry":
            rig.poller._clock = lambda: time.monotonic() + 20
        return False if change == "deny" else await admit(received)

    async def observed_leaf(radio, received, **kwargs):
        seen.append((radio, received, kwargs))
        await leaf(radio, received, **kwargs)

    monkeypatch.setattr(rig.authority, "admit_managed_write", admission)
    monkeypatch.setattr(provider_module, "execute_command_intent", observed_leaf)
    await rig.poller._drain_commands()
    if change == "none":
        await reply
        assert (
            len([cmd for cmd in rig.fake.commands_seen if cmd.startswith("L AF ")]) == 1
        )
    else:
        with pytest.raises(CommandError):
            await reply
        assert not any(cmd.startswith("L AF ") for cmd in rig.fake.commands_seen)
    assert len(seen) == 1
    assert seen[0][0] is rig.radio and seen[0][1] is intent
    assert seen[0][2]["managed_tx_authority"] is rig.authority
    assert callable(seen[0][2]["validate_currency"])


@pytest.mark.parametrize(
    "change", ["none", "provider", "connection", "session", "expiry", "poison"]
)
async def test_positive_submission_uses_current_shared_executor(managed, change):
    rig = managed
    loop = asyncio.get_running_loop()
    ready = loop.create_future()
    expiry = loop.time() + 10
    submission = rig.authority.start_ptt_submission(
        True, "operator", ready=ready, expires_at_monotonic=expiry
    )
    joined = asyncio.create_task(
        rig.server.enqueue_managed_positive_tx(
            ready=ready,
            submission=submission,
            source="websocket",
            session_id="operator",
            expires_at_monotonic=expiry,
            connection_generation=rig.queue.capture_connection_generation(),
        )
    )
    await rig.queue.wait(1)
    if change == "provider":
        rig.server.command_state_store.begin_provider_generation()
    elif change == "connection":
        await rig.radio.disconnect()
        await rig.radio.connect()
    elif change == "session":
        rig.queue.unregister_session("operator")
    elif change == "expiry":
        rig.poller._clock = lambda: time.monotonic() + 20
    elif change == "poison":
        await rig.authority.provider_unavailable()
        await rig.composition.transport_unavailable(rig.radio)
        await rig.composition.transport_ready(object())
    await rig.poller._drain_commands()
    await rig.poller._drain_commands()
    if change == "none":
        receipt = await joined
        assert receipt.outcome is ManagedTxOutcome.ACCEPTED
        assert rig.fake.commands_seen.count("T 1") == 1
        off = await rig.authority.submit_ptt(False, "operator")
        await off.wait_settlement()
        assert rig.fake.commands_seen.count("T 0") == 1
        await rig.composition.shutdown(asyncio.Event())
        # Nothing of ours is left on the air, so quitting writes no release.
        assert rig.fake.commands_seen.count("T 0") == 1
    else:
        with pytest.raises((CommandError, asyncio.CancelledError)):
            await joined
        assert "T 1" not in rig.fake.commands_seen
    assert submission.done()


async def test_managed_legacy_on_denied_and_off_reachable(managed):
    rig = managed
    with pytest.raises(RuntimeError, match="already bound"):
        rig.poller.bind_managed_tx_authority(rig.authority)
    on, off = (asyncio.get_running_loop().create_future() for _ in range(2))
    rig.queue.put_ordered(PttOn(), future=on)
    rig.queue.put_ordered(PttOff(), future=off)
    await rig.poller._drain_commands()
    with pytest.raises(CommandError, match="positive TX queue submission"):
        await on
    await off
    assert "T 1" not in rig.fake.commands_seen
    assert "T 0" in rig.fake.commands_seen


async def _finish_with_clock(
    operation: Awaitable[object], clock: VirtualClock, *, description: str
) -> None:
    """Advance the loop clock until the operation finishes or the real deadline expires."""
    task = asyncio.ensure_future(operation)
    try:
        await await_until_released(task.done, clock, description=description)
        await task
    finally:
        if not task.done():
            task.cancel()


async def _stop_cat_case(
    rig: SimpleNamespace,
    cat: RigctldServer,
    close_client: Callable[[], Awaitable[None]],
    tasks: list[asyncio.Task],
    clock: VirtualClock,
    reply_delay: float,
) -> None:
    for task in tasks:
        task.cancel()
    try:
        # Clearing the fake's delay configuration leaves sleeps already in flight.
        await clock.elapse(reply_delay)
        await _finish_with_clock(
            asyncio.gather(*tasks, return_exceptions=True),
            clock,
            description="cancelled CAT test tasks",
        )
    finally:
        try:
            await _finish_with_clock(
                close_client(), clock, description="CAT client close"
            )
        finally:
            try:
                await _finish_with_clock(
                    cat.stop(), clock, description="CAT server stop"
                )
            finally:
                await _finish_with_clock(
                    rig.poller.stop(), clock, description="external poller stop"
                )


@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    ("on", "confirm"),
    [(True, False), (False, False), (True, True)],
    ids=["key", "release", "key-with-confirmation"],
)
async def test_cat_ptt_latency_with_both_external_polls_waiting(
    managed, monkeypatch, on, confirm
):
    rig = managed
    confirmed = asyncio.Event()
    if confirm:
        actuate = rig.radio.actuate

        async def actuate_and_confirm(token, operation, *, is_current):
            result = await actuate(token, operation, is_current=is_current)
            if operation is ActuationOperation.PTT_ON:
                # The effect lane needs an ordinary read while the consumer
                # is waiting for it and another queue entry remains pending.
                rig.queue.put_ordered(SetNB(on=True))
                if await rig.radio.get_ptt():
                    confirmed.set()
            return result

        monkeypatch.setattr(rig.radio, "actuate", actuate_and_confirm)

    cat = RigctldServer(
        rig.radio,
        RigctldConfig(host="127.0.0.1", port=0),
        allow_not_ready=True,
        managed_tx_authority=rig.authority,
        command_queue=rig.queue,
        command_service=rig.server.command_service,
    )
    await cat.start()
    client = _RigctldKeyClient("127.0.0.1", cat._server.sockets[0].getsockname()[1])
    gate = rig.radio._transport._exchange_gate
    tasks = []
    delay = 0.25
    async with VirtualClock.on_running_loop() as clock:
        try:
            await _finish_with_clock(
                client.connect(), clock, description="CAT client connect"
            )
            if not on:
                # Prime the CAT session's lease before introducing polling traffic.
                key = asyncio.create_task(client.key())
                tasks.append(key)
                await await_until(lambda: rig.queue.has_commands)
                drain = asyncio.create_task(rig.poller._drain_commands())
                tasks.append(drain)
                await await_until_released(lambda: key.done() and drain.done(), clock)
                assert await key
                await drain

            rig.fake.behavior.response_delay = delay
            rig.fake.behavior.command_delays["T"] = 0.0
            offset = len(rig.fake.commands_seen)
            active_read = asyncio.create_task(rig.radio.get_mode())
            tasks.append(active_read)
            await await_until_released(
                lambda: len(rig.fake.commands_seen) > offset, clock, step=0.005
            )
            assert rig.fake.commands_seen[offset:] == ["m"]
            await rig.poller.start()
            await await_until(lambda: len(gate._waiters[ExchangeTier.ORDINARY]) == 2)

            request = asyncio.create_task(client.key() if on else client.unkey())
            tasks.append(request)
            if on:
                await await_until(
                    lambda: (
                        rig.queue.has_commands
                        or bool(gate._waiters[ExchangeTier.URGENT])
                    ),
                    description="CAT key reaching the command queue or exchange gate",
                )
            else:
                await await_until(
                    lambda: bool(gate._waiters[ExchangeTier.FORCE_RELEASE]),
                    description="CAT unkey reaching the exchange gate",
                )

            command = f"T {int(on)}"
            # Keying can miss the next slot while the consumer dispatches it.
            # Release is already waiting at the gate in this row.
            max_reads = 2 if on else 1
            wire_deadline = clock() + max_reads * delay + 0.05
            await await_until_released(
                lambda: (
                    command in rig.fake.commands_seen[offset:]
                    or clock() >= wire_deadline
                ),
                clock,
                step=0.005,
                description="the PTT write on the wire",
            )
            assert command in rig.fake.commands_seen[offset : offset + max_reads + 1]
            await await_until_released(
                active_read.done, clock, step=0.005, description="the delayed mode read"
            )
            await active_read

            completion_deadline = clock() + 2.0
            await await_until_released(
                lambda: (
                    (
                        request.done()
                        and (not confirm or "U NB 1" in rig.fake.commands_seen[offset:])
                    )
                    or clock() >= completion_deadline
                ),
                clock,
                step=0.01,
                description="the CAT reply and any command queued behind confirmation",
            )
            if confirm:
                assert confirmed.is_set()
                assert "U NB 1" in rig.fake.commands_seen[offset:]
            assert request.done()
            assert await request
            if on:
                assert rig.fake.state.ptt == 1
                request = asyncio.create_task(client.unkey())
                tasks.append(request)
                await await_until_released(request.done, clock, step=0.005)
                assert await request
            await await_until_released(
                lambda: not rig.composition.release_required, clock, step=0.005
            )
            assert rig.fake.state.ptt == 0
            if not on:
                # The next slot may already have been handed to a poll when
                # the release ACK arrives and the confirmation queues.
                assert "t" in rig.fake.commands_seen[offset + 2 : offset + 4]
        finally:
            rig.fake.behavior.response_delay = 0.0
            await _stop_cat_case(rig, cat, client.close, tasks, clock, delay)


@pytest.mark.timeout(30)
async def test_cat_unkey_retires_key_waiting_behind_external_read(managed):
    rig = managed
    cat = RigctldServer(
        rig.radio,
        RigctldConfig(host="127.0.0.1", port=0),
        allow_not_ready=True,
        managed_tx_authority=rig.authority,
        command_queue=rig.queue,
        command_service=rig.server.command_service,
    )
    await cat.start()
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", cat._server.sockets[0].getsockname()[1]
    )
    gate = rig.radio._transport._exchange_gate
    delay = 0.25
    rig.fake.behavior.command_delays["m"] = delay
    offset = len(rig.fake.commands_seen)
    tasks = []

    async def read_replies():
        return await reader.readline(), await reader.readline()

    async def close_client() -> None:
        writer.close()
        await writer.wait_closed()

    async with VirtualClock.on_running_loop() as clock:
        try:
            active_read = asyncio.create_task(rig.radio.get_mode())
            tasks.append(active_read)
            await await_until_released(
                lambda: len(rig.fake.commands_seen) > offset, clock, step=0.005
            )
            assert rig.fake.commands_seen[offset:] == ["m"]
            await rig.poller.start()

            writer.write(b"T 1\n")
            await writer.drain()
            await await_until(
                lambda: bool(gate._waiters[ExchangeTier.URGENT]),
                description="the CAT key waiting for the active read",
            )
            writer.write(b"T 0\n")
            await writer.drain()
            await await_until(
                lambda: bool(gate._waiters[ExchangeTier.FORCE_RELEASE]),
                description="the CAT release waiting for the active read",
            )
            assert rig.fake.commands_seen[offset:] == ["m"]

            replies = asyncio.create_task(read_replies())
            tasks.append(replies)
            await await_until_released(
                lambda: "T 0" in rig.fake.commands_seen[offset:],
                clock,
                step=0.005,
                description="the CAT release on the wire",
            )
            await await_until_released(
                replies.done, clock, step=0.005, description="both CAT replies"
            )
            _, unkey_reply = await replies
            assert unkey_reply == b"RPRT 0\n"
            await await_until_released(
                active_read.done, clock, step=0.005, description="the delayed mode read"
            )
            await active_read

            # Let the next exchange run after the release and the delayed read.
            late_key_deadline = clock() + 2 * delay
            await await_until_released(
                lambda: clock() >= late_key_deadline,
                clock,
                step=0.01,
                description="the window for a late CAT key",
            )
            assert "T 1" not in rig.fake.commands_seen[offset:]
            assert rig.fake.state.ptt == 0
        finally:
            rig.fake.behavior.command_delays.pop("m", None)
            await _stop_cat_case(rig, cat, close_client, tasks, clock, delay)


_COMMAND_PATH = "/api/v1/managed-transmit/command"
# Production's transport timeout. Longer than the authority's attempt deadline
# (``ATTEMPT_TIMEOUT_S``, 3 s), which is what makes the managed-TX effect lane
# cancel a read that rigctld never answers before the transport times out.
_TRANSPORT_TIMEOUT_S = 5.0
_RECOVER_S = 30.0
_STOP_S = 10.0


async def _command(port: int, operation: str) -> tuple[int, dict]:
    return await _http_json(port, "POST", _COMMAND_PATH, {"operation": operation})


def _assert_accepted(status: int, body: dict, operation: str) -> None:
    assert (status, body) == (
        202,
        {"ok": True, "operation": operation, "result": "accepted"},
    )


def _unkey(radio: RigctldClientRadio, attempt: int) -> Awaitable[ActuationResult]:
    """One managed unkey straight at the actuator, as the effect lane dispatches it."""
    return radio.actuate(
        EffectToken(
            provider_generation=1, effect_epoch=attempt, attempt_id=f"m6174-{attempt}"
        ),
        ActuationOperation.FORCE_RECEIVE,
        is_current=lambda: True,
    )


async def _shutdown(composition: ManagedTxComposition) -> None:
    """Bounded composition shutdown: a release that cannot drain must not hang the test."""
    termination = asyncio.Event()
    try:
        await asyncio.wait_for(composition.shutdown(termination), timeout=_STOP_S)
    except TimeoutError:
        termination.set()
        await asyncio.wait_for(composition.shutdown(termination), timeout=_STOP_S)


@pytest.mark.timeout(60)
async def test_unkey_read_cancelled_unanswered_demotes_and_the_retry_settles():
    """MOR-6174: an unkey verification read cancelled unanswered is a timeout.

    rigctld silent on ``t``, transport timeout longer than the managed-TX
    attempt deadline (the production defaults). The effect lane cancels the
    read at its deadline; the cancelled exchange retires the socket. The
    cancellation must latch the transmit-state demotion, so the retry that
    follows the reconnect sends ``T 0`` and settles on ``RPRT 0``. Without
    the latch every retry asks the same silent ``t`` and retires the
    socket again. Fails on code that demotes only on a raised timeout.
    """
    behavior = FakeRigctldBehavior(silent_commands={"t"})
    async with FakeRigctldServer(behavior=behavior) as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port, timeout=60.0)
        try:
            await radio.connect()
            asked = fake.commands_seen.count("t")
            # The lane's own deadline, long before the transport timeout: only
            # this phase runs on virtual time.
            async with VirtualClock.on_running_loop() as clock:
                lane = ManagedTxEffectLane(radio, clock=clock)
                unkey = asyncio.create_task(
                    lane.settle(
                        ManagedTxEffect(
                            ActuationOperation.FORCE_RECEIVE,
                            EffectToken(1, 1, "deadline"),
                        ),
                        deadline_monotonic=clock.now + 30,
                    )
                )
                # The transport's own stale-byte drain sits on a loop timer.
                await await_until_released(
                    lambda: fake.commands_seen.count("t") > asked,
                    clock,
                    step=0.01,
                    timeout=10.0,
                    description="the unkey verification read reaching rigctld",
                )
                await clock.elapse(31)
                await unkey
            assert radio._ptt_read_demoted  # noqa: SLF001
            assert fake.commands_seen[-1] == "t"
            assert not radio.connected

            # The poller's own reopen. ``connect()`` is the operator's
            # explicit reconnect and retires the demotion by design.
            await radio._transport.connect()  # noqa: SLF001
            seen = len(fake.commands_seen)
            retry = await asyncio.wait_for(_unkey(radio, 2), timeout=5.0)
            assert retry is ActuationResult.ACCEPTED
            assert fake.commands_seen[seen:] == ["T 0"]
        finally:
            await radio.disconnect()


async def test_unkey_cancelled_during_unanswered_read_does_not_demote():
    async with FakeRigctldServer(
        behavior=FakeRigctldBehavior(silent_commands={"t"})
    ) as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port, timeout=60.0)
        try:
            await radio.connect()
            unkey = asyncio.create_task(_unkey(radio, 1))
            await await_until(
                lambda: "t" in fake.commands_seen,
                timeout=10.0,
                description="unanswered verification read",
            )
            unkey.cancel()
            with pytest.raises(asyncio.CancelledError):
                await unkey
            assert not radio.connected
            assert not radio._ptt_read_demoted  # noqa: SLF001
        finally:
            await radio.disconnect()


@pytest.mark.timeout(60)
async def test_unkey_cancelled_before_its_read_demotes_nothing():
    """MOR-6174: only an unanswered read demotes, not any cancellation.

    The same unkey cancelled while ``T 0`` itself is unanswered: no ``t`` was
    ever asked, so nothing is known about the transmit-state read and the
    latch stays off. A shutdown's cancellation takes the same path.
    """
    behavior = FakeRigctldBehavior(command_delays={"T 0": 60.0})
    async with FakeRigctldServer(behavior=behavior) as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port, timeout=60.0)
        try:
            await radio.connect()
            unkey = asyncio.create_task(_unkey(radio, 1))
            await await_until(
                lambda: "T 0" in fake.commands_seen,
                timeout=10.0,
                description="the unkey reaching rigctld",
            )
            unkey.cancel()
            with pytest.raises(asyncio.CancelledError):
                await unkey
            assert "t" not in fake.commands_seen
            assert not radio._ptt_read_demoted  # noqa: SLF001
        finally:
            await radio.disconnect()


@pytest.mark.parametrize("entry", ["poller-reconnect", "connect"])
@pytest.mark.timeout(60)
async def test_provider_publication_honours_the_demotion_latch(
    tmp_path, entry, monkeypatch
):
    """MOR-6174: the publication probe honours the transmit-state demotion.

    Every provider publication ends in ``read_transmit_state``: the poller's
    reconnect and the explicit ``connect()`` both reach it through
    ``_publish_managed_tx_command_path``. With the read demoted the probe
    returns its failure form without sending ``t``. Asking again on a rigctld
    silent on ``t`` cost a full transport timeout per publication and retired
    the writer the publication stood on, so ``transmit_on`` stayed refused.
    """
    behavior = FakeRigctldBehavior(silent_commands={"t"})
    async with FakeRigctldServer(behavior=behavior) as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port, timeout=0.5)
        composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
        install_managed_tx_composition(radio, composition)
        server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        prepare_managed_tx_observation_generation(server)
        await composition.bind_state_store(server.command_state_store)
        attach_managed_tx_composition(server, composition)

        def generation():
            return composition.authority.snapshot_nowait().provider_generation

        # As the poller binds it in production: a retired socket advances
        # the store's provider generation, which retires the provider.
        radio.bind_provider_generation(
            advance=server.command_state_store.begin_provider_generation
        )
        try:
            # The first probe meets the silent ``t``, times out, reopens
            # the socket and demotes: the state a restart finds.
            await radio.connect()
            assert radio._ptt_read_demoted  # noqa: SLF001
            assert generation() is not None
            await radio._transport.close()  # noqa: SLF001
            asked = fake.commands_seen.count("t")
            if entry == "poller-reconnect":
                await radio._transport.connect()  # noqa: SLF001
                await radio._publish_managed_tx_command_path()  # noqa: SLF001
            else:
                # An explicit connect retires the demotion by design
                # (MOR-4456). The latch is set again between that reset and
                # the publication, as it is when a replayed release's
                # verification read is cancelled during a reconnect.
                probe = radio._probe_vfo_support  # noqa: SLF001

                async def probe_then_latch() -> None:
                    await probe()
                    radio._demote_ptt_read_after_timeout(  # noqa: SLF001
                        cause="attempt cancelled"
                    )

                monkeypatch.setattr(radio, "_probe_vfo_support", probe_then_latch)
                await radio.connect()
            assert radio._ptt_read_demoted  # noqa: SLF001
            assert fake.commands_seen.count("t") == asked
            assert generation() is not None
        finally:
            await _shutdown(composition)
            await radio.disconnect()


@pytest.mark.parametrize(
    "silent_ptt_read", [False, True], ids=["answering-t", "silent-t"]
)
@pytest.mark.timeout(120)
async def test_transmit_recovers_after_rigctld_restart(tmp_path, silent_ptt_read):
    """MOR-6174: a rigctld restart must not wedge managed transmit.

    Through the real API: the WebServer owns the poller as production does,
    and keying and releasing go through ``POST
    /api/v1/managed-transmit/command``. A release submitted during the
    outage is kept for the provider's return. Once the daemon is back,
    receive state, an accepted key and an accepted release must all come
    back without the operator reconnecting, and the release held through
    the outage must reach the new daemon.

    With the daemon back but silent on ``t`` (its rig not ready yet), the
    replayed release's verification read is cancelled by the effect lane
    before the transport timeout. That cancellation has to latch the
    transmit-state demotion, or every reconnect replays the same unanswered
    ``t``, retires the socket and leaves the release owed for good. The
    publication probe then has to honour the latch, or the next publication
    asks the silent ``t`` again.
    """
    silent = {"t"} if silent_ptt_read else set()
    async with FakeRigctldServer() as fake:
        host, port = fake.host, fake.port
        radio = RigctldClientRadio(host=host, port=port, timeout=_TRANSPORT_TIMEOUT_S)
        composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
        install_managed_tx_composition(radio, composition)
        await radio.connect()
        server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        prepare_managed_tx_observation_generation(server)
        await composition.bind_state_store(server.command_state_store)
        attach_managed_tx_composition(server, composition)
        authority = composition.authority

        def generation():
            return authority.snapshot_nowait().provider_generation

        def release_owed():
            return authority.snapshot_nowait().state.release_required

        def replacement_daemon() -> FakeRigctldServer:
            """A daemon started on the old one's port, silent on ``t`` or not."""
            return FakeRigctldServer(
                host=host,
                port=port,
                behavior=FakeRigctldBehavior(silent_commands=silent),
            )

        replacement = None
        try:
            await asyncio.wait_for(server.start(), timeout=60.0)
            await await_until(
                lambda: generation() is not None,
                timeout=_RECOVER_S,
                description="the initial managed-TX provider",
            )

            # --- First restart, with a release submitted during the outage ---
            before = generation()
            await fake.stop()
            await await_until(
                lambda: not radio.connected and generation() is None,
                timeout=_RECOVER_S,
                description="the poller noticing the drop",
            )
            status, body = await _command(server.port, "force_off")
            assert (status, body) == (
                202,
                {"ok": True, "operation": "force_off", "result": "pending"},
            )
            replacement = replacement_daemon()
            await replacement.start()
            # The old provider is gone; wait for a different one, not for any.
            await await_until(
                lambda: generation() not in (None, before),
                timeout=_RECOVER_S,
                description="a new managed-TX provider after the restart",
            )
            # Receive state comes from the replacement.
            frequency = FieldPath.active("main", "freq_mode", "freq_hz")
            await await_until(
                # The store is empty until the replacement is first polled.
                lambda: any(
                    field.path == frequency
                    and field.value == replacement.state.frequency_hz
                    for field in server.command_state_store.snapshot().fields
                ),
                timeout=_RECOVER_S,
                description="receive state from the replacement daemon",
            )
            # The release held through the outage settles on the new daemon.
            await await_until(
                lambda: not release_owed(),
                timeout=_RECOVER_S,
                description="the release held through the outage settling",
            )
            assert "T 0" in replacement.commands_seen
            assert "T 1" not in replacement.commands_seen
            status, body = await _command(server.port, "transmit_on")
            _assert_accepted(status, body, "transmit_on")
            await await_until(
                lambda: "T 1" in replacement.commands_seen,
                timeout=_RECOVER_S,
                description="the key reaching the replacement daemon",
            )
            status, body = await _command(server.port, "force_off")
            _assert_accepted(status, body, "force_off")
            await await_until(
                lambda: not release_owed(),
                timeout=_RECOVER_S,
                description="the release settling",
            )
            assert replacement.commands_seen.count("T 0") >= 2

            # --- Second restart: nothing owed, so the publication probes PTT ---
            settled = generation()
            await replacement.stop()
            second = replacement_daemon()
            replacement = second
            await second.start()
            await await_until(
                lambda: generation() not in (None, settled),
                timeout=_RECOVER_S,
                description="a new managed-TX provider after the second restart",
            )
            # The probe asks ``t`` only while the read is not demoted.
            assert ("t" in second.commands_seen) is (not silent_ptt_read)
            status, body = await _command(server.port, "transmit_on")
            _assert_accepted(status, body, "transmit_on")
            await await_until(
                lambda: "T 1" in second.commands_seen,
                timeout=_RECOVER_S,
                description="the key reaching the second replacement daemon",
            )
            status, body = await _command(server.port, "force_off")
            _assert_accepted(status, body, "force_off")
            await await_until(
                lambda: not release_owed(),
                timeout=_RECOVER_S,
                description="the release settling on the second replacement daemon",
            )
        finally:
            # Bounded, and each step in its own ``finally``: a regression
            # fails the test instead of hanging CI.
            try:
                await asyncio.wait_for(server.stop(), timeout=_STOP_S)
            finally:
                try:
                    # Shutdown sends a release of its own, so the daemon
                    # outlives it; a release that cannot drain is terminated.
                    await _shutdown(composition)
                finally:
                    try:
                        await asyncio.wait_for(radio.disconnect(), timeout=_STOP_S)
                    finally:
                        for daemon in (replacement, fake):
                            if daemon is not None:
                                await daemon.stop()


class _TrackedRigctld(FakeRigctldServer):
    """Record the socket handling each PTT write while it is still open."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.ptt_writers = []

    def _response_for(self, line, key):
        if line in ("T 0", "T 1"):
            self.ptt_writers.append((line, tuple(self._writers)))
        return super()._response_for(line, key)


@pytest.mark.timeout(60)
async def test_clean_restart_silent_ptt_read_recovers_receive_and_transmit(tmp_path):
    async with FakeRigctldServer() as fake:
        host, port = fake.host, fake.port
        radio = RigctldClientRadio(host=host, port=port, timeout=0.5)
        composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
        install_managed_tx_composition(radio, composition)
        await radio.connect()
        server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        prepare_managed_tx_observation_generation(server)
        await composition.bind_state_store(server.command_state_store)
        attach_managed_tx_composition(server, composition)
        replacement = None
        try:
            await server.start()
            await await_until(
                lambda: (
                    composition.authority.snapshot_nowait().provider_generation
                    is not None
                ),
                timeout=_RECOVER_S,
                description="initial provider",
            )
            assert not radio._ptt_read_demoted
            assert not composition.release_required
            before = composition.authority.snapshot_nowait().provider_generation
            await fake.stop()
            await await_until(
                lambda: (
                    not radio.connected
                    and composition.authority.snapshot_nowait().provider_generation
                    is None
                ),
                timeout=_RECOVER_S,
                description="provider disconnected",
            )
            assert not radio._ptt_read_demoted
            replacement = _TrackedRigctld(
                host=host,
                port=port,
                behavior=FakeRigctldBehavior(silent_commands={"t"}),
            )
            replacement.state.frequency_hz = 14_123_000
            await replacement.start()
            await await_until(
                lambda: (
                    composition.authority.snapshot_nowait().provider_generation
                    not in (None, before)
                ),
                timeout=_RECOVER_S,
                description="replacement provider",
            )
            frequency = FieldPath.active("main", "freq_mode", "freq_hz")
            await await_until(
                lambda: any(
                    field.path == frequency and field.value == 14_123_000
                    for field in server.command_state_store.snapshot().fields
                ),
                timeout=_RECOVER_S,
                description="replacement receive state",
            )
            status, state = await _http_json(server.port, "GET", "/api/v1/state")
            assert status == 200 and state["main"]["freqHz"] == 14_123_000
            assert "t" in replacement.commands_seen
            _assert_accepted(*await _command(server.port, "transmit_on"), "transmit_on")
            await await_until(
                lambda: replacement.state.ptt == 1,
                timeout=_RECOVER_S,
                description="replacement keyed",
            )
            _assert_accepted(*await _command(server.port, "force_off"), "force_off")
            await await_until(
                lambda: not composition.release_required and replacement.state.ptt == 0,
                timeout=_RECOVER_S,
                description="replacement released",
            )
            writes = [
                (line, writers)
                for line, writers in replacement.ptt_writers
                if line in ("T 1", "T 0")
            ]
            on_index = next(i for i, (line, _) in enumerate(writes) if line == "T 1")
            off_index = next(
                i
                for i, (line, _) in enumerate(writes)
                if i > on_index and line == "T 0"
            )
            assert len(writes[on_index][1]) == 1
            assert writes[on_index][1] == writes[off_index][1]
        finally:
            try:
                await _shutdown(composition)
            finally:
                try:
                    await asyncio.wait_for(server.stop(), timeout=_STOP_S)
                finally:
                    await radio.disconnect()
                    if replacement is not None:
                        await replacement.stop()


@pytest.mark.timeout(60)
async def test_shutdown_drains_keyed_radio_after_poller_reconnect(
    tmp_path, monkeypatch
):
    """The order the CLI closes in: the signal starts the drain, then
    ``serve_forever`` stops the server -- and with it the only poller that
    can bring the lost link back."""
    signals: list = []
    monkeypatch.setattr(
        web_server,
        "_install_shutdown_signal_handlers",
        lambda _loop, handler: signals.append(handler),
    )
    async with FakeRigctldServer() as fake:
        host, port = fake.host, fake.port
        radio = RigctldClientRadio(host=host, port=port, timeout=_TRANSPORT_TIMEOUT_S)
        composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
        install_managed_tx_composition(radio, composition)
        server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))

        async def serve() -> None:
            await server.serve_forever(
                on_shutdown_signal=backstop.arm,
                on_tx_release=backstop.protect,
                before_cancel_all=backstop.wait_for_releases,
            )

        replacement = None
        serving = None
        backstop = None
        session = None
        try:
            await radio.connect()
            prepare_managed_tx_observation_generation(server)
            await composition.bind_state_store(server.command_state_store)
            attach_managed_tx_composition(server, composition)
            serving = asyncio.create_task(serve())
            backstop = cli._ShutdownBackstop(serving, bound_s=60)
            session = cli._ManagedTxRadioSession(radio, composition, backstop)
            await await_until(
                lambda: (
                    bool(signals)
                    and composition.authority.snapshot_nowait().provider_generation
                    is not None
                ),
                timeout=_RECOVER_S,
                description="serving with a provider",
            )
            _assert_accepted(*await _command(server.port, "transmit_on"), "transmit_on")
            await await_until(
                lambda: fake.state.ptt == 1,
                timeout=_RECOVER_S,
                description="radio keyed",
            )
            await fake.stop()
            await await_until(
                lambda: (
                    not radio.connected
                    and composition.authority.snapshot_nowait().provider_generation
                    is None
                ),
                timeout=_RECOVER_S,
                description="provider disconnected",
            )
            assert fake.state.ptt == 1
            signals[0]()
            await await_until(
                lambda: composition._shutdown_task is not None,
                timeout=_RECOVER_S,
                description="shutdown under way",
            )
            assert composition.release_required
            replacement = _TrackedRigctld(host=host, port=port, state=fake.state)
            await replacement.start()
            await await_until(
                lambda: serving.done(),
                timeout=_RECOVER_S,
                description="server stopped",
            )
            result = await asyncio.wait_for(
                composition.shutdown(asyncio.Event()), timeout=_RECOVER_S
            )
            assert result is ShutdownResult.DRAINED
            assert replacement.state.ptt == 0
            assert "T 0" in replacement.commands_seen
            assert "T 1" not in replacement.commands_seen
        finally:
            if serving is not None and not serving.done():
                serving.cancel()
                await asyncio.gather(serving, return_exceptions=True)
            if backstop is not None:
                backstop.disarm()
            if session is not None:
                await session.shutdown()
            await server.stop()
            await radio.disconnect()
            if replacement is not None:
                await replacement.stop()


@pytest.mark.timeout(60)
async def test_yaesu_shutdown_drains_keyed_radio_after_poller_reconnect(
    tmp_path, monkeypatch
):
    from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
    from rigplane_testkit.yaesu import FakeCatRadio
    from test_yaesu_audio import FakeAudioDriver

    signals: list = []
    monkeypatch.setattr(
        web_server,
        "_install_shutdown_signal_handlers",
        lambda _loop, handler: signals.append(handler),
    )
    old = FakeCatRadio()
    replacement = FakeCatRadio()
    await old.start()
    radio = YaesuCatRadio(
        old.device_url, profile="ftx1", audio_driver=FakeAudioDriver()
    )
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
    reconnect_started = asyncio.Event()
    allow_reconnect = asyncio.Event()
    reconnect = radio._transport.reconnect

    async def gated_reconnect():
        reconnect_started.set()
        await allow_reconnect.wait()
        await reconnect()

    monkeypatch.setattr(radio._transport, "reconnect", gated_reconnect)

    async def serve():
        await server.serve_forever(
            on_shutdown_signal=backstop.arm,
            on_tx_release=backstop.protect,
            before_cancel_all=backstop.wait_for_releases,
        )

    serving = None
    backstop = None
    session = None
    try:
        await radio.connect()
        prepare_managed_tx_observation_generation(server)
        await composition.bind_state_store(server.command_state_store)
        attach_managed_tx_composition(server, composition)
        serving = asyncio.create_task(serve())
        backstop = cli._ShutdownBackstop(serving, bound_s=60)
        session = cli._ManagedTxRadioSession(radio, composition, backstop)
        await await_until(
            lambda: (
                bool(signals)
                and composition.authority.snapshot_nowait().provider_generation
                is not None
            ),
            timeout=_RECOVER_S,
            description="serving Yaesu with a provider",
        )
        _assert_accepted(*await _command(server.port, "transmit_on"), "transmit_on")
        await await_until(
            lambda: old.ptt, timeout=_RECOVER_S, description="Yaesu keyed"
        )
        assert "TX1;" in old.commands
        await old.stop()
        await asyncio.wait_for(reconnect_started.wait(), timeout=_RECOVER_S)
        await await_until(
            lambda: composition.authority.snapshot_nowait().provider_generation is None,
            timeout=_RECOVER_S,
            description="Yaesu provider disconnected",
        )
        signals[0]()
        await await_until(
            lambda: composition._shutdown_task is not None,
            timeout=_RECOVER_S,
            description="Yaesu shutdown under way",
        )
        assert composition.release_required
        # A key requested now is never written. With the link down it gets no
        # answer before the server stops, so it runs alongside the drain.
        late_key = asyncio.create_task(_command(server.port, "transmit_on"))
        await replacement.start()
        replacement._ptt = True  # The same radio remained keyed across link loss.
        radio._transport._device = replacement.device_url
        allow_reconnect.set()
        await asyncio.wait_for(serving, timeout=_RECOVER_S)
        result = await asyncio.wait_for(
            composition.shutdown(asyncio.Event()), timeout=_RECOVER_S
        )
        assert result is ShutdownResult.DRAINED
        assert not replacement.ptt
        assert "TX0;" in replacement.commands
        assert "TX1;" not in replacement.commands
        (answer,) = await asyncio.gather(late_key, return_exceptions=True)
        if not isinstance(answer, BaseException):
            assert answer[0] != 200, answer
    finally:
        allow_reconnect.set()
        if serving is not None and not serving.done():
            serving.cancel()
            await asyncio.gather(serving, return_exceptions=True)
        if backstop is not None:
            backstop.disarm()
        if session is not None:
            await session.shutdown()
        await server.stop()
        await radio.disconnect()
        await replacement.stop()
        await old.stop()


async def test_unmanaged_provider_ptt_and_connection_binding_lifecycle():
    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        await radio.connect()
        queue = CommandQueue()
        poller = radio.create_observation_poller(
            callback=lambda _: None, command_queue=queue
        )
        try:
            assert queue.capture_connection_generation() is radio._transport._writer
            queue.put_ordered(PttOn())
            queue.put_ordered(PttOff())
            await poller._drain_commands()
            assert [cmd for cmd in fake.commands_seen if cmd.startswith("T ")] == [
                "T 1",
                "T 0",
            ]
            await poller.stop()
            with pytest.raises(RuntimeError, match="not bound"):
                queue.capture_connection_generation()
            await poller.start()
            assert queue.capture_connection_generation() is radio._transport._writer
        finally:
            await poller.stop()
            await radio.disconnect()


@pytest.mark.timeout(30)
async def test_stop_with_write_in_flight_does_not_send_queued_ptt_on():
    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        await radio.connect()
        queue = CommandQueue()
        poller = radio.create_observation_poller(
            callback=lambda _: None, command_queue=queue
        )
        fake.behavior.silent_commands.add("U NB 1")
        reply = asyncio.get_running_loop().create_future()
        queue.put_ordered(SetNB(on=True), future=reply)
        queue.put_ordered(PttOn())
        async with VirtualClock.on_running_loop() as clock:
            try:
                await poller.start()
                await await_until_released(
                    lambda: "U NB 1" in fake.commands_seen,
                    clock,
                    step=0.005,
                    description="the first queued write on the wire",
                )
                assert not reply.done()
                assert queue.pending_count == 1
                await _finish_with_clock(
                    poller.stop(),
                    clock,
                    description="poller stop with a write in flight",
                )
                assert reply.cancelled()
                assert "T 1" not in fake.commands_seen
                assert fake.state.ptt == 0
            finally:
                fake.behavior.silent_commands.discard("U NB 1")
                try:
                    await _finish_with_clock(
                        poller.stop(), clock, description="poller cleanup"
                    )
                finally:
                    await _finish_with_clock(
                        radio.disconnect(), clock, description="provider disconnect"
                    )
