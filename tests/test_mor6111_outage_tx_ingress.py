"""MOR-6111: a press made while the link is down never keys on return.

``test_outage_press_and_release_never_key_on_return`` covered only the
latched HTTP button. The operator has three doors onto the same managed
authority, and the outage must refuse all three: the latched HTTP button
(``transmit_on`` / ``force_off``), the momentary WebSocket key
(``ptt_on`` / ``ptt_off`` through the product ``ControlHandler``), and
the digital program (``T 1`` / ``T 0`` through the product
``RigctldHandler`` bound to the same managed authority, driven the way
the TCP server drives it: one ``ManagedPttTracker`` per connection).

Per ingress the press runs twice while the radio is gone -- once right
after the session attaches, once more after another fact-free
generation -- and each time the requester gets a refusal (409, a raised
``_ManagedPttRefused``, ``ERJCTED``), never silence, while the wire
stays clean. The press is still held when the radio returns; the idle
release then is accepted by the unconditional seats and refused, again
explicitly, by the momentary WebSocket seat. Only a new press made
after the return keys, and its release unkeys.

Red proof: with ``ManagedTxComposition._provider_generation_changed``
no longer poisoning the provider, every press below is admitted and the
wire keys during the outage (see the MOR-6111 report). The refusal the
test pins lives in ``ManagedTxAuthority._begin_positive_operation``,
shared by all three ingresses.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from rigplane.rigctld.contract import HamlibError, RigctldConfig, RigctldResponse
from rigplane.rigctld.handler import RigctldHandler
from rigplane.rigctld.protocol import parse_line
from rigplane.runtime.controller_authority import ControllerError
from rigplane.runtime.managed_tx_composition import ManagedTxComposition
from rigplane.runtime.managed_tx_state import (
    ManagedTxOutcome,
    ManagedTxRefusalReason,
)
from rigplane.runtime.managed_tx_submission import ManagedPttTracker
from rigplane.testing.timing import await_until
from rigplane.web.handlers.control import ControlHandler, _ManagedPttRefused
from rigplane.web.server import WebServer
from test_managed_tx_failed_arm import ArmReadRadio
from test_managed_tx_web_projection import _gate_authority
from test_mor6111_outage_keeps_sockets import (
    _attach,
    _freeze_store_clock,
    _radio_answers,
    _start_tx_stack,
    _stop_tx_stack,
    _tx_raw,
    _tx_stack,
)
from test_managed_tx_production_fake_wire import (
    _EofWebSocket,
    _HttpWriter,
    _drain_managed_positive_queue,
    _http_tx_command,
    _IcomActuator,
)

_WS_SESSION = "websocket-mor6111"
_RIGCTLD_SESSION = "rigctld-mor6111"


class _IngressContext:
    """One shared stack plus the two session ingresses bound to it."""

    def __init__(
        self,
        server: WebServer,
        radio: ArmReadRadio,
        actuator: _IcomActuator,
        composition: ManagedTxComposition,
    ) -> None:
        self.server = server
        self.radio = radio
        self.actuator = actuator
        self.composition = composition
        self.ws = ControlHandler(
            ws=_EofWebSocket(),  # type: ignore[arg-type]
            radio=actuator,  # type: ignore[arg-type]
            server_version="test",
            radio_model="IC-9700",
            server=server,
            session_id=_WS_SESSION,
            managed_tx_authority=composition.authority,
        )
        self.rigctld = RigctldHandler(
            radio,  # type: ignore[arg-type]
            RigctldConfig(),
            state_store=server.command_state_store,
            managed_tx_authority=composition.authority,
            command_queue=server.command_queue,
            command_service=server._http_command_service,
        )
        self.tracker = ManagedPttTracker()


async def _restart_drain(
    drain: asyncio.Task[None], server: WebServer
) -> asyncio.Task[None]:
    """Start a fresh fake drain: a refused press kills the shared one."""
    drain.cancel()
    await asyncio.gather(drain, return_exceptions=True)
    return asyncio.create_task(_drain_managed_positive_queue(server))


async def _rigctld_key(ctx: _IngressContext) -> RigctldResponse:
    """Key through the product rigctld handler, the way the TCP server does."""
    loop = asyncio.get_running_loop()
    submission, ready = ctx.tracker.begin_key(
        ctx.composition.authority,
        owner=_RIGCTLD_SESSION,
        on=True,
        expires_at_monotonic=loop.time() + 10.0,
        connection_generation=ctx.radio,
    )
    return await ctx.rigctld.execute(
        parse_line(b"T 1"),
        session_id=_RIGCTLD_SESSION,
        ptt_submission=submission,
        ptt_ready=ready,
    )


async def _rigctld_unkey(ctx: _IngressContext) -> RigctldResponse:
    """Unkey through the product rigctld handler on the same connection."""
    loop = asyncio.get_running_loop()
    submission, _ready = ctx.tracker.begin_key(
        ctx.composition.authority,
        owner=_RIGCTLD_SESSION,
        on=False,
        expires_at_monotonic=loop.time() + 10.0,
        connection_generation=None,
    )
    return await ctx.rigctld.execute(
        parse_line(b"T 0"),
        session_id=_RIGCTLD_SESSION,
        ptt_submission=submission,
    )


async def _press_refused(ingress: str, ctx: _IngressContext) -> None:
    """Press through the product ingress: refused, and the wire stays clean."""
    if ingress == "http":
        status, body = await _tx_raw(ctx.server, "transmit_on")
        assert True not in ctx.actuator.wire
        assert status == 409
        assert b"authority_unavailable" in body
    elif ingress == "ws":
        with pytest.raises(
            _ManagedPttRefused, match="managed transmit authority unavailable"
        ):
            await ctx.ws._enqueue_command("ptt_on", {})  # noqa: SLF001
        assert True not in ctx.actuator.wire
    else:
        assert ingress == "rigctld"
        response = await _rigctld_key(ctx)
        assert True not in ctx.actuator.wire
        assert response.error == HamlibError.ERJCTED


async def _release_idle(ingress: str, ctx: _IngressContext) -> None:
    """Release while nothing is held: the wire stays clean on every ingress.

    The unconditional seats (latched HTTP, rigctld) accept an idle release;
    the momentary WebSocket seat refuses it -- there is no held PTT to end --
    with an explicit admission refusal, not silence.
    """
    if ingress == "http":
        await _http_tx_command(ctx.server, "force_off")
    elif ingress == "ws":
        with pytest.raises(_ManagedPttRefused, match="managed PTT admission rejected"):
            await ctx.ws._enqueue_command("ptt_off", {})  # noqa: SLF001
    else:
        assert ingress == "rigctld"
        assert (await _rigctld_unkey(ctx)).error == HamlibError.OK
    assert True not in ctx.actuator.wire


async def _release_held(ingress: str, ctx: _IngressContext) -> None:
    """Release a held press; the caller checks the unkey on the wire."""
    if ingress == "http":
        await _http_tx_command(ctx.server, "force_off")
    elif ingress == "ws":
        assert await ctx.ws._enqueue_command("ptt_off", {}) == {}  # noqa: SLF001
    else:
        assert ingress == "rigctld"
        assert (await _rigctld_unkey(ctx)).error == HamlibError.OK


async def _press_keys(ingress: str, ctx: _IngressContext) -> None:
    """A press made after the return keys."""
    if ingress == "http":
        await _http_tx_command(ctx.server, "transmit_on")
    elif ingress == "ws":
        assert await ctx.ws._enqueue_command("ptt_on", {}) == {}  # noqa: SLF001
    else:
        assert ingress == "rigctld"
        assert (await _rigctld_key(ctx)).error == HamlibError.OK
    await await_until(
        lambda: True in ctx.actuator.wire, description="the returned radio keying"
    )


async def _release_unkeys(ingress: str, ctx: _IngressContext) -> None:
    """Its release unkeys."""
    falses = ctx.actuator.wire.count(False)
    await _release_held(ingress, ctx)
    await await_until(
        lambda: ctx.actuator.wire.count(False) > falses,
        description="the later press releasing",
    )


@pytest.mark.timeout(30)
@pytest.mark.parametrize("ingress", ["http", "ws", "rigctld"])
async def test_outage_press_and_release_never_key_on_return(
    tmp_path, monkeypatch: pytest.MonkeyPatch, ingress: str
) -> None:
    """An outage press is refused on every ingress; a later press keys."""
    radio, actuator, composition, server = _tx_stack(tmp_path, blocking=False)
    _freeze_store_clock(server, monkeypatch)
    drain = await _start_tx_stack(radio, composition, server)
    ctx = _IngressContext(server, radio, actuator, composition)
    try:
        _, first = _attach(server, "first")
        _radio_answers(server.command_state_store)
        server.command_state_store.begin_provider_generation()
        with pytest.raises(ControllerError):
            server._controller.validate(first)
        _, second = _attach(server, "second")

        await _press_refused(ingress, ctx)
        drain = await _restart_drain(drain, server)

        server.command_state_store.begin_provider_generation()
        server._controller.validate(second)
        await _press_refused(ingress, ctx)
        drain = await _restart_drain(drain, server)
        assert True not in ctx.actuator.wire
        server._controller.validate(second)

        server.command_state_store.begin_provider_generation()
        await composition.transport_ready(object())
        _radio_answers(server.command_state_store)
        assert True not in ctx.actuator.wire
        server._controller.validate(second)

        await _release_idle(ingress, ctx)
        server._controller.validate(second)

        drain = await _restart_drain(drain, server)
        await _press_keys(ingress, ctx)
        await _release_unkeys(ingress, ctx)
        server._controller.validate(second)
    finally:
        await _stop_tx_stack(drain, composition, server)


async def _tx_raw_payload(server: WebServer, payload: dict) -> tuple[int, bytes]:
    """POST one managed-transmit command with an explicit JSON body."""
    raw = json.dumps(payload).encode()
    reader = asyncio.StreamReader()
    reader.feed_data(raw)
    reader.feed_eof()
    writer = _HttpWriter()
    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/managed-transmit/command",
        headers={"content-length": str(len(raw))},
        reader=reader,
    )
    return writer.status, bytes(writer.buffer).partition(b"\r\n\r\n")[2]


async def _press_http_generation(
    server: WebServer, generation: int | None, *, absent: bool = False
) -> tuple[int, bytes]:
    """Press the latched HTTP button with a press-time provider generation."""
    payload = {"operation": "transmit_on"}
    if not absent:
        payload["providerGeneration"] = generation  # type: ignore[assignment]
    return await _tx_raw_payload(server, payload)


async def _release_http_generation(server: WebServer, generation: int) -> int:
    """Release the latched HTTP button; the generation never refuses it."""
    status, _ = await _tx_raw_payload(
        server, {"operation": "force_off", "providerGeneration": generation}
    )
    assert status == 202
    return status


async def _press_stale_refused(ingress: str, ctx: _IngressContext, stale: int) -> None:
    """A press from a past provider generation is refused; the wire stays clean."""
    if ingress == "http":
        status, body = await _press_http_generation(ctx.server, stale)
        assert status == 409
        assert b"authority_unavailable" in body
    else:
        assert ingress == "ws"
        try:
            await ctx.ws._enqueue_command(  # noqa: SLF001
                "ptt_on", {"providerGeneration": stale}
            )
        except _ManagedPttRefused as exc:
            assert exc.reason is ManagedTxRefusalReason.AUTHORITY_UNAVAILABLE
        else:
            raise AssertionError("a stale-generation press must be refused")
    assert True not in ctx.actuator.wire


async def _release_stale_accepted(
    ingress: str, ctx: _IngressContext, stale: int
) -> None:
    """A release is never refused for its generation, with or without the field."""
    if ingress == "http":
        await _release_http_generation(ctx.server, stale)
    else:
        assert ingress == "ws"
        with pytest.raises(_ManagedPttRefused, match="managed PTT admission rejected"):
            await ctx.ws._enqueue_command(  # noqa: SLF001
                "ptt_off", {"providerGeneration": stale}
            )
    assert True not in ctx.actuator.wire


async def _press_fresh_keys(
    ingress: str, ctx: _IngressContext, current: int, stale: int
) -> None:
    """A press from the current generation keys; a stale release still unkeys it."""
    if ingress == "http":
        status, _ = await _press_http_generation(ctx.server, current)
        assert status == 202
    else:
        assert ingress == "ws"
        assert (
            await ctx.ws._enqueue_command(  # noqa: SLF001
                "ptt_on", {"providerGeneration": current}
            )
            == {}
        )
    await await_until(
        lambda: True in ctx.actuator.wire, description="the fresh press keying"
    )
    falses = ctx.actuator.wire.count(False)
    if ingress == "http":
        await _release_http_generation(ctx.server, stale)
    else:
        assert (
            await ctx.ws._enqueue_command(  # noqa: SLF001
                "ptt_off", {"providerGeneration": stale}
            )
            == {}
        )
    await await_until(
        lambda: ctx.actuator.wire.count(False) > falses,
        description="the stale release unkeying",
    )


async def _press_absent_keys(ingress: str, ctx: _IngressContext) -> None:
    """A press without the field (older client) keys after the return."""
    if ingress == "http":
        status, _ = await _press_http_generation(ctx.server, None, absent=True)
        assert status == 202
    else:
        assert ingress == "ws"
        assert await ctx.ws._enqueue_command("ptt_on", {}) == {}  # noqa: SLF001
    await await_until(
        lambda: True in ctx.actuator.wire, description="the fieldless press keying"
    )
    falses = ctx.actuator.wire.count(False)
    if ingress == "http":
        status, _ = await _tx_raw_payload(ctx.server, {"operation": "force_off"})
        assert status == 202
    else:
        assert await ctx.ws._enqueue_command("ptt_off", {}) == {}  # noqa: SLF001
    await await_until(
        lambda: ctx.actuator.wire.count(False) > falses,
        description="the fieldless press releasing",
    )


async def _outage_then_return(
    ctx: _IngressContext, server: WebServer
) -> tuple[int, object]:
    """Take the radio away and back; return the press generation and ticket."""
    _, first = _attach(server, "first")
    _radio_answers(server.command_state_store)
    press_generation = server.command_state_store.provider_generation
    server.command_state_store.begin_provider_generation()
    with pytest.raises(ControllerError):
        server._controller.validate(first)
    _, second = _attach(server, "second")
    server.command_state_store.begin_provider_generation()
    await ctx.composition.transport_ready(object())
    _radio_answers(server.command_state_store)
    server._controller.validate(second)
    return press_generation, second


@pytest.mark.timeout(30)
@pytest.mark.parametrize("ingress", ["http", "ws"])
async def test_stale_press_generation_refused_after_return(
    tmp_path, monkeypatch: pytest.MonkeyPatch, ingress: str
) -> None:
    """A press made under one provider generation never keys under the next.

    The page sends the generation it knew at the press (before the
    microphone opens); the radio returns while the microphone is still
    opening. The late request is refused with ``authority_unavailable``,
    the wire stays clean, and a release with any generation stays
    unconditional. Only a new press from the current generation keys --
    with or without the field.
    """
    radio, actuator, composition, server = _tx_stack(tmp_path, blocking=False)
    _freeze_store_clock(server, monkeypatch)
    drain = await _start_tx_stack(radio, composition, server)
    ctx = _IngressContext(server, radio, actuator, composition)
    try:
        stale, second = await _outage_then_return(ctx, server)
        assert True not in actuator.wire

        await _press_stale_refused(ingress, ctx, stale)
        drain = await _restart_drain(drain, server)

        await _release_stale_accepted(ingress, ctx, stale)

        current = server.command_state_store.provider_generation
        await _press_fresh_keys(ingress, ctx, current, stale)
        server._controller.validate(second)
    finally:
        await _stop_tx_stack(drain, composition, server)


@pytest.mark.timeout(30)
@pytest.mark.parametrize("ingress", ["http", "ws"])
async def test_fieldless_press_keys_after_return(
    tmp_path, monkeypatch: pytest.MonkeyPatch, ingress: str
) -> None:
    """An older client without the field keeps the previous behaviour."""
    radio, actuator, composition, server = _tx_stack(tmp_path, blocking=False)
    _freeze_store_clock(server, monkeypatch)
    drain = await _start_tx_stack(radio, composition, server)
    ctx = _IngressContext(server, radio, actuator, composition)
    try:
        _, second = await _outage_then_return(ctx, server)
        assert True not in actuator.wire
        drain = await _restart_drain(drain, server)
        await _press_absent_keys(ingress, ctx)
        server._controller.validate(second)
    finally:
        await _stop_tx_stack(drain, composition, server)


@pytest.mark.timeout(30)
@pytest.mark.realtime(
    reason="the late body must arrive on the real clock after the return"
)
async def test_slow_body_after_return_refused(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP headers from the outage with a body read after the return: refused.

    A client without the field posts while the radio is away; the body
    arrives only after the return. The server judges the request by the
    generation captured when it arrived, before the body was read.
    """
    radio, actuator, composition, server = _tx_stack(tmp_path, blocking=False)
    _freeze_store_clock(server, monkeypatch)
    drain = await _start_tx_stack(radio, composition, server)
    ctx = _IngressContext(server, radio, actuator, composition)
    try:
        _, first = _attach(server, "first")
        _radio_answers(server.command_state_store)
        server.command_state_store.begin_provider_generation()
        with pytest.raises(ControllerError):
            server._controller.validate(first)
        _, second = _attach(server, "second")

        body = json.dumps({"operation": "transmit_on"}).encode()
        reader = asyncio.StreamReader()
        writer = _HttpWriter()
        task = asyncio.create_task(
            server._handle_http(  # noqa: SLF001
                writer,  # type: ignore[arg-type]
                "POST",
                "/api/v1/managed-transmit/command",
                headers={"content-length": str(len(body))},
                reader=reader,
            )
        )
        await asyncio.sleep(0.05)
        assert not task.done()

        server.command_state_store.begin_provider_generation()
        await composition.transport_ready(object())
        _radio_answers(server.command_state_store)
        server._controller.validate(second)
        reader.feed_data(body)
        reader.feed_eof()
        await asyncio.wait_for(task, 10)

        assert writer.status == 409
        assert b"authority_unavailable" in bytes(writer.buffer)
        assert True not in actuator.wire
        drain = await _restart_drain(drain, server)
        server._controller.validate(second)
        assert True not in ctx.actuator.wire
    finally:
        await _stop_tx_stack(drain, composition, server)


async def test_unbound_store_does_not_refuse_a_generation_carrying_press() -> None:
    """An authority with no bound store admits a press that carries a generation.

    MOR-6111: the press-time check needs the composition's store capture;
    standalone authorities bind none, and the HTTP path always carries a
    generation (the arrival-time one when the page sent no field), so
    refusing on an unbound store would brick every transmit. The check is
    skipped instead and the request is judged by the legacy arrival-time
    capture.
    """
    managed = _gate_authority()
    try:
        assert managed._store_generation_capture is None  # noqa: SLF001
        loop = asyncio.get_running_loop()
        ready: asyncio.Future[None] = loop.create_future()
        task = managed.start_transmit_on_submission(
            ready=ready,
            expires_at_monotonic=loop.time() + 10.0,
            request_provider_generation=3,
        )
        ready.set_result(None)
        submission = await task
        assert submission.outcome is ManagedTxOutcome.ACCEPTED
        await managed.force_off()
    finally:
        await managed.close()
