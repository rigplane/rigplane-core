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

import pytest

from rigplane.rigctld.contract import HamlibError, RigctldConfig, RigctldResponse
from rigplane.rigctld.handler import RigctldHandler
from rigplane.rigctld.protocol import parse_line
from rigplane.runtime.controller_authority import ControllerError
from rigplane.runtime.managed_tx_composition import ManagedTxComposition
from rigplane.runtime.managed_tx_submission import ManagedPttTracker
from rigplane.testing.timing import await_until
from rigplane.web.handlers.control import ControlHandler, _ManagedPttRefused
from rigplane.web.server import WebServer
from test_managed_tx_failed_arm import ArmReadRadio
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
