"""MOR-6805: a transmission asked for in a network cut does not start after it.

What waited in the network arrives in one burst when the link returns. The
transmissions nobody holds (``transmit_on``, CW text, a tune) would then start
seconds after the operator saw them fail. They are refused while the lease's
heartbeats do not prove the link, judged when the request is received.
A held PTT, its release and every CAT line stay as they were.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from test_controller_sessions import ACCEPTED, close, open_session, stack
from test_rigctl_ws_channel import managed_ingress  # noqa: F401
from test_rigctld_handler import make_mock_radio
from test_tx_release_order import desk  # noqa: F401
from test_web_controller import Writer, request, station  # noqa: F401
from test_web_managed_tx_ingress import heartbeat_channel  # noqa: F401

from rigplane.capabilities import CAP_CW, CAP_TUNER
from rigplane.runtime.controller_authority import (
    ControllerAuthority,
    received_in_doubt,
)
from rigplane.runtime.local_tx_work import received_work_is_current
from rigplane.runtime.managed_tx_state import ActuationOperation, ManagedTxOutcome
from rigplane.testing.timing import VirtualClock
from rigplane.web.api_channel import (
    ApiChannelHandler,
    ApiFrame,
    ApiMessageType,
    ApiRequestHead,
)
from rigplane.ws import WS_OP_BINARY

_TRANSMIT = "/api/v1/managed-transmit/command"
_STARTS = [("send_cw_text", {"text": "CQ"}), ("set_tuner_status", {"value": 2})]


@pytest.mark.parametrize("mode", ["local", "remote"])
@pytest.mark.parametrize(
    ("beats", "asked", "doubt"),
    [
        ((), 5.0, False),
        ((0,), 3.5, False),
        ((0,), 3.6, True),
        ((0, 3, 5), 5.0, False),
        ((0, 5), 5.0, True),
        ((0, 5, 5.1, 5.2), 5.3, True),
        ((0, 5, 5.1), 7.0, True),
        ((0, 5, 5.1, 6.6), 6.6, False),
    ],
    ids=[
        "before-the-first-beat",
        "one-beat-lost",
        "gap",
        "slow-beat",
        "beat-that-ends-the-gap",
        "burst-of-late-beats",
        "time-alone-proves-nothing",
        "next-real-beat",
    ],
)
async def test_heartbeats_tell_a_cut_link(
    mode: str, beats: tuple[float, ...], asked: float, doubt: bool
) -> None:
    clock, controller, managed, _ = stack()
    try:
        if mode == "remote":
            await controller.set_mode("remote")
        _, ticket = open_session(controller, "a")
        start = clock.now
        for at in beats:
            clock.now = start + at
            controller.heartbeat(ticket)
        clock.now = start + asked
        assert controller.link_in_doubt(ticket) is doubt
        with controller.bind(ticket):
            assert controller.link_in_doubt() is doubt
        # Local CAT, TCI and a page without a session have no lease to judge.
        assert controller.link_in_doubt() is False
    finally:
        await close(controller, managed)


@pytest.mark.timeout(5)
@pytest.mark.parametrize("worker", ["free", "held"])
@pytest.mark.parametrize(("name", "params"), _STARTS, ids=["cw", "tune"])
async def test_a_start_sent_in_a_cut_is_refused_and_never_runs_later(
    heartbeat_channel: SimpleNamespace,  # noqa: F811
    virtual_clock: VirtualClock,
    name: str,
    params: dict[str, Any],
    worker: str,
) -> None:
    channel, radio = heartbeat_channel, heartbeat_channel.radio
    radio.capabilities |= {CAP_CW, CAP_TUNER}
    radio.send_cw_text = AsyncMock()
    radio.stop_cw_text = AsyncMock()
    read = asyncio.Event()

    async def slow_read() -> tuple[int, int]:
        await read.wait()
        return 12, 0

    radio.get_system_time = AsyncMock(side_effect=slow_read)

    async def send(cmd_id: str, command: str, values: dict[str, Any]) -> None:
        channel.send({"type": "cmd", "id": cmd_id, "name": command, "params": values})
        await virtual_clock.elapse(0)

    async def beat() -> None:
        channel.send({"type": "controller_heartbeat"})
        await virtual_clock.elapse(0)

    def runs() -> int:
        queued: int = channel.server.command_queue.pending_count
        awaited: int = radio.send_cw_text.await_count
        return queued + awaited

    await beat()
    if worker == "held":
        # Received in doubt stays refused when the worker reaches it later.
        await send("read", "get_system_time", {})
    await virtual_clock.elapse(5)
    await send("stop-in-gap", "stop_cw_text", {})
    await send("in-gap", name, params)
    await beat()
    await send("in-doubt", name, params)
    if worker == "free":  # else it would supersede the starts that still wait
        await send("stop-in-doubt", "stop_cw_text", {})
        assert radio.stop_cw_text.await_count == 2
    else:
        radio.stop_cw_text.assert_awaited_once()
    await virtual_clock.elapse(2)
    await beat()
    read.set()
    await virtual_clock.elapse(0)
    replies = {m["id"]: m for _, m in channel.sent if m["type"] == "response"}
    for cmd_id in ("in-gap", "in-doubt"):
        assert replies[cmd_id]["ok"] is False
        assert replies[cmd_id]["message"] == "controller_not_ready"
    assert runs() == 0

    await send("live", name, params)
    assert runs() == 1


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (_TRANSMIT, {"operation": "transmit_on"}),
        ("/api/v1/radio/cw/send", {"text": "CQ"}),
        *(("/api/v1/commands", {"name": n, "params": p}) for n, p in _STARTS),
    ],
    ids=["transmit_on", "cw-send", "cw-command", "tune-command"],
)
async def test_an_http_start_received_in_doubt_is_refused(
    station: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    body: dict[str, Any],
) -> None:
    server, managed = station
    controller = server._controller
    now = [100.0]
    monkeypatch.setattr(controller, "_clock", lambda: now[0])
    radio = make_mock_radio()
    radio._controller_authority = controller
    radio.capabilities = {CAP_CW, CAP_TUNER}
    monkeypatch.setattr(server, "_radio", radio)
    server.command_queue.bind_connection_generation(lambda: 1)
    key, ticket = open_session(controller, "a")
    controller.heartbeat(ticket)
    for moment in ("gap", "doubt"):
        if moment == "gap":
            now[0] += 5
        else:
            controller.heartbeat(ticket)
        response = await request(server, "POST", path, body, key=key)
        assert response.status == 503, moment
        assert response.payload["error"] == "controller_not_ready", moment
    radio.send_cw_text.assert_not_awaited()
    assert server.command_queue.drain() == []
    assert managed.tx_holder_nowait() is None


@pytest.mark.parametrize("route", ["transmit_on", "cw-over-api-channel"])
async def test_a_heartbeat_handled_before_the_request_runs_does_not_admit_it(
    station: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    server, managed = station
    controller = server._controller
    now = [100.0]
    monkeypatch.setattr(controller, "_clock", lambda: now[0])
    radio = make_mock_radio()
    radio._controller_authority = controller
    radio.capabilities = {CAP_CW}
    monkeypatch.setattr(server, "_radio", radio)
    server.command_queue.bind_connection_generation(lambda: 1)
    key, ticket = open_session(controller, "a")
    controller.heartbeat(ticket)
    now[0] += 5
    controller.heartbeat(ticket)
    headers = {"x-rigplane-controller": key}
    sent: list[bytes] = []

    def prove_the_link() -> None:
        now[0] += 2
        controller.heartbeat(ticket)
        assert not controller.link_in_doubt(ticket)

    if route == "transmit_on":
        body = b'{"operation":"transmit_on"}'
        headers["content-length"] = str(len(body))
        reader, writer = asyncio.StreamReader(), Writer()
        running = asyncio.create_task(
            server._handle_http(writer, "POST", _TRANSMIT, headers, reader)
        )
        await asyncio.sleep(0)
        prove_the_link()
        reader.feed_data(body)
        reader.feed_eof()
        await running
        status, payload = writer.status, writer.payload
    else:

        async def send_binary(data: bytes) -> None:
            sent.append(data)

        handler = ApiChannelHandler(
            SimpleNamespace(send_binary=send_binary), server, ("stub", 0)
        )
        head = ApiRequestHead("POST", "/api/v1/radio/cw/send", {}, headers).encode()
        for kind, data in (
            (ApiMessageType.REQ_HEAD, head),
            (ApiMessageType.REQ_BODY, b'{"text":"CQ"}'),
            (ApiMessageType.END, b""),
        ):
            await handler._handle_message(
                WS_OP_BINARY, ApiFrame(kind, 1, data).encode()
            )
        running = handler._requests[1].task
        prove_the_link()
        await running
        frames = [ApiFrame.parse(data) for data in sent]
        status = json.loads(frames[0].payload)["status"]
        payload = json.loads(frames[1].payload)
    assert status == 503
    assert payload["error"] == "controller_not_ready"
    radio.send_cw_text.assert_not_awaited()
    assert managed.tx_holder_nowait() is None


async def test_a_session_opened_by_an_offer_sent_in_a_gap_does_not_keep_the_doubt(
    station: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, _ = station
    controller = server._controller
    now = [100.0]
    monkeypatch.setattr(controller, "_clock", lambda: now[0])
    monkeypatch.setattr(server, "_config", replace(server._config, webrtc_enabled=True))
    monkeypatch.setattr("rigplane.web.server.webrtc_available", lambda: True)
    key, ticket = open_session(controller, "a")
    controller.heartbeat(ticket)
    now[0] += 5
    assert controller.link_in_doubt(ticket)
    seen: list[tuple[bool, object]] = []

    async def channel_task() -> None:
        seen.append((received_in_doubt.get(), received_work_is_current.get()))

    async def negotiate(*_: Any, **__: Any) -> dict[str, str]:
        await asyncio.create_task(channel_task())
        return {"sdp": "answer", "type": "answer"}

    monkeypatch.setattr(
        server, "_webrtc_session_manager", lambda: SimpleNamespace(negotiate=negotiate)
    )
    offer = "/api/v1/transport/webrtc/offer"
    await request(server, "POST", offer, {"sdp": "offer"}, key=key)
    assert seen == [(False, None)]


@pytest.mark.parametrize("sender", ["new-session", "no-session", "proved-link"])
async def test_transmit_on_starts_when_nothing_doubts_its_sender(
    station: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    sender: str,
) -> None:
    server, managed = station
    controller = server._controller
    now = [100.0]
    monkeypatch.setattr(controller, "_clock", lambda: now[0])

    async def admit(*, ready: Any, submission: Any, **_: Any) -> Any:
        ready.set_result(None)
        return await submission

    monkeypatch.setattr(server, "enqueue_managed_positive_tx", admit)
    server.command_queue.bind_connection_generation(lambda: 1)
    cut_key, cut = open_session(controller, "cut")
    controller.heartbeat(cut)
    now[0] += 5
    controller.heartbeat(cut)
    key: str | None = None
    if sender == "new-session":
        key, _ = open_session(controller, "new")
    elif sender == "proved-link":
        now[0] += 2
        controller.heartbeat(cut)
        key = cut_key
    on = await request(server, "POST", _TRANSMIT, {"operation": "transmit_on"}, key=key)
    assert on.status == 202
    assert await managed.force_off() is ACCEPTED


@pytest.mark.parametrize("moment", ["gap", "doubt"])
@pytest.mark.parametrize("release", ["ptt_up", "force_off"])
async def test_a_key_held_before_the_cut_is_released_in_it_and_after_it(
    moment: str, release: str
) -> None:
    clock, controller, managed, lane = stack()
    try:
        _, ticket = open_session(controller, "a")
        controller.heartbeat(ticket)
        with controller.bind(ticket):
            assert await managed.ptt_down(ticket.tx_owner) is ACCEPTED
            clock.now += 5
            if moment == "doubt":
                controller.heartbeat(ticket)
            assert controller.link_in_doubt()
            assert managed.tx_holder_nowait() == ticket.tx_owner
            if release == "ptt_up":
                assert await managed.ptt_up(ticket.tx_owner) is ACCEPTED
            else:
                assert await managed.force_off() is ACCEPTED
        assert lane.effects[-1].operation is ActuationOperation.FORCE_RECEIVE
        assert managed.tx_holder_nowait() is None
    finally:
        await close(controller, managed)


@pytest.mark.timeout(30)
@pytest.mark.parametrize("moment", ["gap", "doubt"])
async def test_a_cat_key_is_accepted_and_its_release_ends_it(
    desk: SimpleNamespace,  # noqa: F811
    virtual_clock: VirtualClock,
    moment: str,
) -> None:
    """A CAT program that is refused stops its whole run, so CAT is left alone."""

    async def released(_owner: str) -> ManagedTxOutcome:
        return ACCEPTED

    controller = ControllerAuthority(
        ready=lambda: True,
        cleanup=AsyncMock(),
        clock=virtual_clock,
        release_session=released,
    )
    desk.authority.bind_controller(controller)
    _, ticket = open_session(controller, "a")
    controller.heartbeat(ticket)
    with controller.bind(ticket):
        cat = desk.cat(ticket.tx_owner)
    await virtual_clock.elapse(5)
    if moment == "doubt":
        controller.heartbeat(ticket)
    assert controller.link_in_doubt(ticket)
    await cat.send("T 1")
    assert desk.holder() == ticket.tx_owner
    await cat.send("T 0")
    assert desk.holder() is None
    assert cat.ws.sent == ["RPRT 0\n", "RPRT 0\n"]
    assert desk.operations() == [
        ActuationOperation.PTT_ON,
        ActuationOperation.FORCE_RECEIVE,
    ]
    controller.revoke()
    await controller.settle()
