"""Mode buttons for a radio behind an external rigctld (MOR-6175).

A radio used through an external rigctld has no RigPlane profile, so the
capabilities document carried no mode list and the browser drew no mode
buttons. The client now asks the daemon ``M ?`` -- read-only, answered by
rigctld from its own mode table -- once per connection and states the list
through :class:`ModeCatalogCapable`; the web capabilities take ``modes``
from it when no profile resolves.

The same file pins one rule of MOR-6176: a filter NUMBER (what the Radio
protocol's ``filter_width`` means on a profiled radio) must never reach
this daemon as a passband in Hz. The daemon's ``M`` takes Hz, so a 2 there
is a 2 Hz passband. Every entry point that can carry a number into this
backend's ``set_mode`` is driven here -- the backend itself, the web
command queue, the HTTP and WebSocket control handlers, and the bundled
Hamlib-compatible server -- and the rule lives in one place: the backend's
own ``set_mode``.

Real sockets throughout (the loopback fake daemon and a started web
server). Every wait is an :func:`await_until` on a real event.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

import rigplane.core.radio_protocol as canonical_radio_protocol
from fake_rigctld import FakeRigctldBehavior, FakeRigctldServer
from rigplane.backends.rigctld_client import RigctldClientRadio
from rigplane.cli import _ManagedTxRadioSession
from rigplane.core.command_service import (
    CommandExecutionResult,
    CommandService,
    command_intent_from_request,
)
from rigplane.core.radio_protocol import ModeCatalogCapable, provider_mode_catalog
from rigplane.core.state_store import StateStore
from rigplane.rig_loader import load_rig
from rigplane.rigctld.contract import RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.rigctld.protocol import parse_line
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.runtime.managed_tx_state import ManagedTxOutcome
from rigplane.runtime._poller_types import CommandQueue, SetFilter, SetMode
from rigplane.testing.timing import await_until
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import (
    attach_managed_tx_composition,
    prepare_managed_tx_observation_generation,
)
from test_serial_backend_smoke import _ws_connect, _ws_recv_frame
from testkit.test_sim_cw_text_entry_points import _ws_send_text
from testkit.test_sim_ftx1_send_cw_text import _request

_RIGS = Path(__file__).parents[1] / "rigs"

#: What rigctld 4.7.2 answered to ``M ?`` for its ``dummy`` rig (measured
#: 2026-12): one line, the daemon's order, the daemon's own spelling.
_MEASURED = ("AM", "CW", "USB", "LSB", "RTTY", "FM", "WFM", "CWR", "RTTYR")

_FREQ = "receiver.main.active.freq_mode.freq_hz"
_REFUSED_FILTER = "SetFilter is not supported by external rigctld"


async def _ws_send_command(reader, writer, name: str, params: dict) -> None:
    """Send one command on an open socket and wait for its acknowledgement."""
    command_id = f"mor6175-{name}"
    await _ws_send_text(
        writer,
        json.dumps({"type": "cmd", "id": command_id, "name": name, "params": params}),
    )
    for _ in range(200):
        _op, payload = await _ws_recv_frame(reader)
        message = json.loads(payload.decode("utf-8"))
        if message.get("type") == "response" and message.get("id") == command_id:
            assert message["ok"] is True, message
            return
    raise AssertionError(f"no response to {command_id}")


def _mode_writes(fake: FakeRigctldServer) -> list[str]:
    """Every ``M`` the daemon received except the read-only mode-list query."""
    return [
        command
        for command in fake.commands_seen
        if command.startswith("M ") and command != "M ?"
    ]


def _failed_messages(server: WebServer) -> list[str]:
    return [
        event.message or ""
        for event in server.command_service.lifecycle_events()
        if event.state == "failed"
    ]


async def _modes(port: int, route: str = "/api/v1/capabilities") -> list[str]:
    status, payload = await _request(port, "GET", route)
    assert status == 200, payload
    document = payload["capabilities"] if route.endswith("/info") else payload
    return document["modes"]


class _QueuedExecutor:
    """The web layer's own enqueue: it records the command, the queue writes."""

    async def execute(self, intent: object) -> CommandExecutionResult:
        del intent
        return CommandExecutionResult(details={"queued": True})


# ---------------------------------------------------------------------------
# 1. The mode list
# ---------------------------------------------------------------------------


async def test_connect_reads_the_mode_list_once_and_keeps_the_daemon_tokens() -> None:
    """``M ?`` is asked once per connection and its tokens are kept exactly as
    the daemon named them. The query is a read, and the ``RPRT`` status that
    closes its reply is consumed with it, so the next command is answered in
    step instead of by that leftover line."""
    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        await radio.connect()
        try:
            assert isinstance(radio, ModeCatalogCapable)
            assert provider_mode_catalog(radio) == _MEASURED
            assert radio.provider_modes == _MEASURED
            assert fake.commands_seen.count("M ?") == 1
            # Read-only: the radio's mode and passband are as they were.
            assert (fake.state.mode, fake.state.passband_hz) == ("USB", 2400)

            # The reply's closing status did not stay behind: both reads are
            # answered in step, and the list is not asked for again.
            assert await radio.get_freq() == 14_074_000
            assert await radio.get_mode() == ("USB", 2400)
            assert fake.commands_seen.count("M ?") == 1

            # A listed token goes back to the daemon as it was named: no
            # mapping, no re-casing, and the passband kept.
            await radio.set_mode(radio.provider_modes[6])
            assert _mode_writes(fake) == ["M WFM -1"]
            assert (fake.state.mode, fake.state.passband_hz) == ("WFM", 2400)
        finally:
            await radio.disconnect()

    # The last list stays while disconnected.
    assert radio.provider_modes == _MEASURED


def test_provider_mode_catalog_is_the_one_typed_lookup() -> None:
    """Every radio class answers the lookup; only a tuple of strings is a
    statement (the rule :func:`provider_state_vfo_scheme` set for the VFO
    scheme, so a test double's ``Mock`` never reaches ``json.dumps``)."""
    assert "ModeCatalogCapable" in canonical_radio_protocol.__all__
    assert provider_mode_catalog(RigctldClientRadio(host="127.0.0.1", port=0)) == ()
    assert provider_mode_catalog(MagicMock()) is None
    assert provider_mode_catalog(SimpleNamespace(model="Mystery Rig")) is None
    assert provider_mode_catalog(SimpleNamespace(provider_modes=MagicMock())) is None
    assert provider_mode_catalog(SimpleNamespace(provider_modes=["USB"])) is None
    assert provider_mode_catalog(SimpleNamespace(provider_modes=("USB", "LSB"))) == (
        "USB",
        "LSB",
    )


#: How a daemon can fail the mode-list query without going silent.
_DAEMON_FAILURES: dict[str, Any] = {
    "unsupported": lambda: FakeRigctldBehavior(unsupported_commands={"M ?"}),
    "refused": lambda: FakeRigctldBehavior(malformed_responses={"M ?": b"RPRT -1\n"}),
    # ``RPRT 0`` alone: the daemon names nothing.
    "names-nothing": lambda: FakeRigctldBehavior(
        malformed_responses={"M ?": b"RPRT 0\n"}
    ),
    "not-a-name": lambda: FakeRigctldBehavior(
        malformed_responses={"M ?": b"0\nRPRT 0\n"}
    ),
    "not-tokens": lambda: FakeRigctldBehavior(
        malformed_responses={"M ?": b"AM, CW\nRPRT 0\n"}
    ),
    "non-ascii": lambda: FakeRigctldBehavior(
        malformed_responses={"M ?": b"\xff\nRPRT 0\n"}
    ),
    "overlong": lambda: FakeRigctldBehavior(
        malformed_responses={"M ?": b"A" * 70000 + b"\nRPRT 0\n"}
    ),
    # The daemon closes the socket on the query.
    "dropped": lambda: FakeRigctldBehavior(disconnect_commands={"M ?"}),
}


@pytest.mark.parametrize("failure", sorted(_DAEMON_FAILURES))
async def test_a_failed_mode_list_is_empty_and_the_radio_still_connects(
    failure: str,
) -> None:
    """A refusal, a malformed reply or a dropped connection gives an empty
    list. Connect never fails on it, a surviving connection is answered in
    step, and -- none of these being a timeout -- the next connection asks
    again and gets the list once the daemon answers."""
    behavior: FakeRigctldBehavior = _DAEMON_FAILURES[failure]()
    async with FakeRigctldServer(behavior=behavior) as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        await radio.connect()
        try:
            assert radio.provider_modes == ()
            assert fake.commands_seen.count("M ?") == 1
            assert radio.connected
            assert await radio.get_freq() == 14_074_000

            # The daemon is fine from here; the next connection asks again.
            behavior.unsupported_commands.clear()
            behavior.malformed_responses.clear()
            behavior.disconnect_commands.clear()
            await radio.disconnect()
            assert radio.provider_modes == ()
            await radio.connect()
            assert radio.provider_modes == _MEASURED
            assert fake.commands_seen.count("M ?") == 2
        finally:
            await radio.disconnect()


async def test_a_silent_mode_list_is_asked_once_and_polling_recovers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A timeout is the one failure the client's own recovery must not repeat.

    The transport retires a connection on an unanswered read. Asking again
    on that reconnect would retire it too, forever, and nothing else would
    ever be polled. So after one silent ``M ?`` the recovery reopens and
    polls without the list, the demotion says so once, and only the
    operator's explicit connect asks again -- the transmit-state read's
    rule."""
    async with FakeRigctldServer(
        behavior=FakeRigctldBehavior(command_delays={"M ?": 30.0})
    ) as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port, timeout=0.5)
        backend_logger = "rigplane.backends.rigctld_client.radio"
        with caplog.at_level("WARNING", logger=backend_logger):
            await radio.connect()  # never raises
            try:
                assert radio.provider_modes == ()
                # The failed read is followed by an immediate reopen.
                assert radio.connected
                assert fake.commands_seen.count("M ?") == 1

                # The poll loop's own recovery reopens the transport.
                observed: list[Any] = []
                poller = radio.create_observation_poller(callback=observed.extend)
                await poller._reconnect_transport()  # noqa: SLF001
                assert radio.connected
                await poller._poll_medium()  # noqa: SLF001
                assert any(
                    str(item.path) == _FREQ and item.value == 14_074_000
                    for item in observed
                )
                # Not asked again on that reconnect: it would have retired it.
                assert fake.commands_seen.count("M ?") == 1
                assert radio.provider_modes == ()

                # The operator's explicit connect asks again, and with the
                # daemon answering by now the list arrives.
                fake.behavior.command_delays.clear()
                await radio.disconnect()
                await radio.connect()
                assert fake.commands_seen.count("M ?") == 2
                assert radio.provider_modes == _MEASURED
            finally:
                await radio.disconnect()

        demotions = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING
            and "mode list read demoted" in record.getMessage()
        ]
        assert len(demotions) == 1, [record.getMessage() for record in caplog.records]
        assert "M ?" in demotions[0]


async def test_a_reconnect_reads_the_list_again_and_replaces_the_old_one() -> None:
    """The last list stays while the connection is gone, so a page that asks
    in between keeps its mode buttons. The poll loop's own recovery reads the
    new connection's list and replaces it, and so does the operator's
    explicit reconnect."""
    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        await radio.connect()
        try:
            assert radio.provider_modes == _MEASURED

            # The daemon now offers other modes, and the link drops.
            fake.state.modes = ("LSB", "USB", "CW")
            await radio._transport.close()  # noqa: SLF001
            assert radio.provider_modes == _MEASURED

            observed: list[Any] = []
            poller = radio.create_observation_poller(callback=observed.extend)
            await poller._reconnect_transport()  # noqa: SLF001
            # Recovery sends nothing optional: the poll cycle asks.
            assert fake.commands_seen.count("M ?") == 1
            await poller._poll_medium()  # noqa: SLF001
            assert radio.provider_modes == ("LSB", "USB", "CW")
            assert any(str(item.path) == _FREQ for item in observed)

            # The operator's disconnect/connect reads it too.
            fake.state.modes = ("FM",)
            await radio.disconnect()
            assert radio.provider_modes == ("LSB", "USB", "CW")
            await radio.connect()
            assert radio.provider_modes == ("FM",)
            assert fake.commands_seen.count("M ?") == 3
        finally:
            await radio.disconnect()


@pytest.mark.parametrize("failure", sorted([*_DAEMON_FAILURES, "silent"]))
async def test_a_new_connection_without_a_list_empties_the_old_one(
    failure: str,
) -> None:
    """A new connection that refuses ``M ?``, answers it wrongly or stays
    silent may belong to another radio: no list from before survives."""
    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port, timeout=0.5)
        await radio.connect()
        try:
            assert radio.provider_modes == _MEASURED

            if failure == "silent":
                fake.behavior.command_delays["M ?"] = 30.0
            else:
                broken: FakeRigctldBehavior = _DAEMON_FAILURES[failure]()
                fake.behavior.unsupported_commands |= broken.unsupported_commands
                fake.behavior.malformed_responses.update(broken.malformed_responses)
                fake.behavior.disconnect_commands |= broken.disconnect_commands
            await radio._transport.close()  # noqa: SLF001
            poller = radio.create_observation_poller(callback=lambda _batch: None)
            await poller._reconnect_transport()  # noqa: SLF001
            await poller._poll_medium()  # noqa: SLF001

            assert radio.provider_modes == ()
        finally:
            await radio.disconnect()


async def test_an_operator_disconnect_during_the_mode_read_stays_disconnected(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The operator's own disconnect cuts a pending ``M ?``. The read must
    not reopen the connection, empty the list or demote itself over it."""
    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        await radio.connect()
        try:
            poller = radio.create_observation_poller(callback=lambda _batch: None)
            fake.behavior.command_delays["M ?"] = 1.0
            await radio._transport.close()  # noqa: SLF001
            await poller._reconnect_transport()  # noqa: SLF001
            cycle = asyncio.ensure_future(poller._poll_medium())  # noqa: SLF001
            await await_until(
                lambda: fake.commands_seen.count("M ?") == 2,
                timeout=10.0,
                description="the poll cycle asking for the mode list",
            )
            with caplog.at_level("WARNING"):
                await radio.disconnect()
                await cycle

            assert not radio.connected
            assert radio.provider_modes == _MEASURED
            assert "mode list read demoted" not in caplog.text
        finally:
            await radio.disconnect()


async def test_a_mode_list_cut_off_before_its_status_line_ends_is_no_list() -> None:
    """``RPRT 0`` without its newline, then a closed socket, is a truncated
    reply: nothing is published and the client is on a working connection."""
    behavior = FakeRigctldBehavior(partial_replies={"M ?": b"USB CW\nRPRT 0"})
    async with FakeRigctldServer(behavior=behavior) as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        await radio.connect()
        try:
            assert radio.provider_modes == ()
            assert radio.connected
            assert await radio.get_freq() == 14_074_000
        finally:
            await radio.disconnect()


async def test_an_unreadable_vfo_reply_still_costs_no_connection() -> None:
    """Retiring the socket on an unreadable reply belongs to the mode-list
    read alone: a non-ASCII ``v`` answer leaves the connection as before."""
    behavior = FakeRigctldBehavior(malformed_responses={"v": b"\xff\n"})
    async with FakeRigctldServer(behavior=behavior) as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        await radio.connect()
        try:
            writer = radio._transport._writer  # noqa: SLF001
            assert writer is not None
            assert radio.provider_modes == _MEASURED
            assert await radio.get_freq() == 14_074_000
            assert radio._transport._writer is writer  # noqa: SLF001
        finally:
            await radio.disconnect()


async def test_the_web_capabilities_carry_the_daemon_modes_for_a_rigctld_radio() -> (
    None
):
    """Through the real server: with no profile, ``modes`` is the daemon's
    list -- in ``/api/v1/capabilities`` and in its ``/api/v1/info``
    sibling alike -- exactly as named, with the rest of the profile-less
    document as it was."""
    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        fake.state.modes = ("USB", "FM-D", "AM-D", "D-STAR")
        await radio.connect()
        web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        try:
            await web.start()
            assert await _modes(web.port) == list(fake.state.modes)
            await radio.set_mode("D-STAR")
            assert "M D-STAR -1" in fake.commands_seen
            assert await _modes(web.port, "/api/v1/info") == list(fake.state.modes)
            status, payload = await _request(web.port, "GET", "/api/v1/capabilities")
            assert status == 200, payload
            assert payload["model"] == "External rigctld"
            assert payload["modeFamilies"] == {}
            assert payload["filters"] == []
        finally:
            await web.stop()
            await radio.disconnect()


async def test_a_radio_with_a_profile_keeps_serving_the_profile_modes() -> None:
    """A configured model that resolves to a profile changes nothing: the
    daemon's list is read, and the documents keep serving the profile's own
    modes, as before MOR-6175."""
    profile = load_rig(_RIGS / "ft991a.toml")
    assert list(profile.modes) != list(_MEASURED)
    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port, model=profile.model)
        await radio.connect()
        try:
            assert radio.provider_modes == _MEASURED
            web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
            try:
                await web.start()
                assert await _modes(web.port) == list(profile.modes)
                assert await _modes(web.port, "/api/v1/info") == list(profile.modes)
            finally:
                await web.stop()
        finally:
            await radio.disconnect()


async def test_the_web_capabilities_follow_the_daemon_through_a_reconnect() -> None:
    """The browser refetches the capabilities document when the provider
    epoch changes, which losing the connection is. That request can arrive
    while nothing is connected: it gets the last list, so the mode buttons
    stay, and the new connection's answer replaces it."""
    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        await radio.connect()
        web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        try:
            await web.start()
            assert await _modes(web.port) == list(_MEASURED)

            status, body = await _request(web.port, "POST", "/api/v1/radio/disconnect")
            assert status == 200, body
            assert await _modes(web.port) == list(_MEASURED)

            fake.state.modes = ("LSB", "USB", "CW")
            status, body = await _request(web.port, "POST", "/api/v1/radio/connect")
            assert status == 200, body
            assert await await_until(
                lambda: fake.commands_seen.count("M ?") == 2,
                timeout=10.0,
                description="the reconnect reading the daemon's new mode list",
            )
            assert await _modes(web.port) == ["LSB", "USB", "CW"]
        finally:
            await web.stop()
            await radio.disconnect()


# ---------------------------------------------------------------------------
# 2. A filter number is not a passband
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("filter_number", [1, 2, 3])
async def test_a_filter_number_never_goes_on_the_wire_as_a_passband(
    filter_number: int,
) -> None:
    """The backend itself, where every entry point lands. A number in 1..3
    is the Radio protocol's filter NUMBER; the mode changes and the
    passband is kept. A real width in Hz still goes through as Hz."""
    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        await radio.connect()
        try:
            await radio.set_mode("LSB", filter_number)
            assert _mode_writes(fake) == ["M LSB -1"]
            assert (fake.state.mode, fake.state.passband_hz) == ("LSB", 2400)

            await radio.set_mode("LSB", 1800)
            assert _mode_writes(fake) == ["M LSB -1", "M LSB 1800"]
            assert await radio.get_mode() == ("LSB", 1800)
        finally:
            await radio.disconnect()


async def test_a_queued_mode_change_with_a_filter_number_keeps_the_passband() -> None:
    """The web command queue, drained by the poller: the entry the control
    handler builds for ``set_mode`` with a recalled filter, and the one it
    builds for a bare ``set_filter``. The first keeps the passband; the
    second is refused on the existing path -- the command's lifecycle ends
    ``failed`` with the backend's "not supported" message -- and neither
    puts a number on the wire."""
    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        await radio.connect()
        try:
            queue = CommandQueue()
            service = CommandService(
                executor=_QueuedExecutor(), state_store=StateStore()
            )
            # The control handler acknowledges each command before the queue
            # carries it; that is the lifecycle the failure later ends.
            for command_id, params in (
                ("mor6175-mode", {"mode": "LSB", "filter": 2, "receiver": 0}),
                ("mor6175-filter", {"filter": "FIL3", "receiver": 0}),
            ):
                await service.execute(
                    command_intent_from_request(
                        "set_mode" if command_id == "mor6175-mode" else "set_filter",
                        params,
                        source="websocket",
                        command_id=command_id,
                    )
                )
            queue.put(
                SetMode("LSB", filter_width=2, receiver=0),
                command_id="mor6175-mode",
                source="websocket",
                session_id=None,
                command_service=service,
            )
            queue.put(
                SetFilter(3, receiver=0),
                command_id="mor6175-filter",
                source="websocket",
                session_id=None,
                command_service=service,
            )
            poller = radio.create_observation_poller(
                callback=lambda _observations: None, command_queue=queue
            )

            await poller._drain_commands()  # noqa: SLF001

            assert _mode_writes(fake) == ["M LSB -1"]
            assert (fake.state.mode, fake.state.passband_hz) == ("LSB", 2400)
            failed = [
                event for event in service.lifecycle_events() if event.state == "failed"
            ]
            assert [(event.command_id, event.message) for event in failed] == [
                ("mor6175-filter", _REFUSED_FILTER)
            ]
        finally:
            await radio.disconnect()


async def test_the_web_control_handlers_put_no_filter_number_on_the_wire() -> None:
    """The real entry points, through a started server.

    HTTP (``POST /api/v1/commands``) runs a queued command to completion,
    so a bare ``set_filter`` is answered with the existing refusal: the
    error envelope carrying the backend's "not supported" message. The
    WebSocket commands a browser sends -- a mode button with its recalled
    filter, a preset, the filter control -- are acknowledged at enqueue,
    and the refused one ends its command lifecycle ``failed`` with the
    same message, the frame the browser is delivered. None of them puts a
    number on the wire."""
    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        await radio.connect()
        web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        try:
            await web.start()

            status, result = await _request(
                web.port,
                "POST",
                "/api/v1/commands",
                {
                    "id": "mor6175-http-mode",
                    "name": "set_mode",
                    "params": {"mode": "LSB", "filter": 2},
                },
            )
            assert (status, result["ok"]) == (200, True), result
            assert _mode_writes(fake) == ["M LSB -1"]

            status, result = await _request(
                web.port,
                "POST",
                "/api/v1/commands",
                {
                    "id": "mor6175-http-filter",
                    "name": "set_filter",
                    "params": {"filter": "FIL3"},
                },
            )
            assert (status, result) == (
                500,
                {"ok": False, "error": "command_failed", "message": _REFUSED_FILTER},
            )
            assert _mode_writes(fake) == ["M LSB -1"]

            # One open socket, as a browser holds it: closing it cancels the
            # commands still queued for its session.
            reader, writer = await _ws_connect("127.0.0.1", web.port, "/api/v1/ws")
            try:
                offered = (await _modes(web.port))[1]  # not the current mode
                assert offered == "CW"
                await _ws_send_command(
                    reader, writer, "set_mode", {"mode": offered, "filter": 1}
                )
                await await_until(
                    lambda: _mode_writes(fake) == ["M LSB -1", "M CW -1"],
                    timeout=10.0,
                    description="WebSocket mode command reaching rigctld",
                )
                mode_path = "receiver.main.active.freq_mode.mode"
                await await_until(
                    lambda: (
                        web.command_state_store.snapshot().field(mode_path).value
                        == offered
                    ),
                    timeout=10.0,
                    description="the selected mode observed back from rigctld",
                )
                status, state = await _request(web.port, "GET", "/api/v1/state")
                assert (status, state["main"]["mode"]) == (200, offered)
                await _ws_send_command(reader, writer, "set_filter", {"filter": "FIL3"})
                await await_until(
                    lambda: len(_failed_messages(web)) == 2,
                    timeout=10.0,
                    description="both refused set_filter commands ending their lifecycle",
                )
            finally:
                writer.close()
            assert _mode_writes(fake) == ["M LSB -1", "M CW -1"]
            assert _failed_messages(web) == [_REFUSED_FILTER, _REFUSED_FILTER]
            # Nothing moved the passband: the daemon kept 2400 Hz throughout.
            assert (fake.state.mode, fake.state.passband_hz) == ("CW", 2400)
        finally:
            await web.stop()
            await radio.disconnect()


@pytest.mark.parametrize(
    ("line", "mode"),
    [
        (b"M CW 500", "CW"),  # the server's narrowest filter: number 3
        (b"M AM 3000", "AM"),  # its widest: number 1
        (b"M FM", "FM"),  # no passband: no filter at all
    ],
)
async def test_the_bundled_rigctld_server_puts_no_filter_number_on_the_wire(
    line: bytes, mode: str
) -> None:
    """The Hamlib-compatible server fronting this radio turns a client's
    passband into a filter number before it calls ``set_mode`` (its own
    IC-7610 conversion). On this backend that number used to become a
    passband of as many Hz; now the mode changes and the passband is kept."""
    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        await radio.connect()
        try:
            handler = RigctldHandler(radio, RigctldConfig())
            response = await handler.execute(parse_line(line))
            assert response.ok, response
        finally:
            await radio.disconnect()
        assert _mode_writes(fake) == [f"M {mode} -1"]
        assert (fake.state.mode, fake.state.passband_hz) == (mode, 2400)


@pytest.mark.parametrize(
    "behavior",
    [
        FakeRigctldBehavior(command_delays={"M ?": 30.0}),
        FakeRigctldBehavior(disconnect_commands={"M ?"}),
    ],
    ids=["silent", "drops-the-connection"],
)
async def test_a_mode_list_read_that_costs_the_connection_does_not_cost_transmit(
    tmp_path: Path, behavior: FakeRigctldBehavior
) -> None:
    """The mode list is optional; transmit is not. The production session,
    composition and poller against a daemon that never answers ``M ?``."""
    async with FakeRigctldServer(behavior=behavior) as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port, timeout=2.0)
        composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
        install_managed_tx_composition(radio, composition)
        await _ManagedTxRadioSession(radio, composition).__aenter__()
        server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        prepare_managed_tx_observation_generation(server)
        await composition.bind_state_store(server.command_state_store)
        attach_managed_tx_composition(server, composition)
        poller = radio.create_observation_poller(
            callback=lambda _: None, command_queue=server.command_queue
        )
        poller.bind_managed_tx_authority(composition.authority)
        poller.bind_provider_generation(
            capture=lambda: server.command_state_store.provider_generation
        )
        try:
            await poller.start()
            await await_until(
                lambda: radio.connected and "f" in fake.commands_seen,
                timeout=20.0,
                description="the poll loop running on an open connection",
            )
            outcome = await composition.authority.ptt_down("press")
            assert outcome is ManagedTxOutcome.ACCEPTED
            await await_until(
                lambda: fake.state.ptt == 1,
                timeout=20.0,
                description="the daemon keyed",
            )
            assert fake.commands_seen.count("M ?") == 1
        finally:
            await composition.shutdown(asyncio.Event())
            await poller.stop()
            await radio.disconnect()
