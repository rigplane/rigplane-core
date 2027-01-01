"""MOR-6982: a command that crossed a break of the link does not run after it.

A client that stamps what it sends gets each message judged when it arrives:
sent before the end of the latest silence of its peer and at least 0.3 s old
means refused. Reads, releases and stops always run, and so does everything
from a client without stamps.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from test_controller_sessions import open_session
from test_rigctl_ws_channel import managed_ingress  # noqa: F401
from test_rigctld_handler import make_mock_radio
from test_tx_release_order import desk  # noqa: F401
from test_web_controller import station  # noqa: F401
from test_webrtc_attach_path import (
    _acquire_session,
    _DcControlClient,
    _stand_up_stack,
    _tear_down_stack,
    _webrtc,
)
from test_webrtc_datachannel_connection import _negotiate

from rigplane.capabilities import CAP_CW
from rigplane.rigctld.contract import RigctldCommand
from rigplane.rigctld.handler import runs_late
from rigplane.runtime.managed_tx_state import ActuationOperation
from rigplane.testing.timing import await_until
from rigplane.web.api_channel import (
    ApiChannelHandler,
    ApiFrame,
    ApiMessageType,
    ApiRequestHead,
)
from rigplane.web.channel_attach import encode_sent_mark
from rigplane.web.transport.peer_link import Arrival, PeerLink
from rigplane.web.transport.webrtc import WebRtcDataChannelConnection
from rigplane.web.web_routing import api_runs_late
from rigplane.ws import WS_OP_BINARY, WS_OP_TEXT

_STALE = Arrival(age_ms=1800, stale=True)
_FRESH = Arrival(age_ms=20, stale=False)


class _Peer:
    """A peer whose clock runs ``skew`` s apart.

    A busy one gets sound and is heard 50 times a second, else once.
    """

    def __init__(
        self, *, busy: bool = True, skew: float = -900.0, stamps: bool = True
    ) -> None:
        self.busy = busy
        self.now = 1000.0
        self.skew = skew
        self.link = PeerLink(clock=lambda: self.now)
        self.link.heard()
        if stamps:  # the first one only shows the offset
            assert self.link.judge(self.stamp(age=0)) is None

    def run(self, seconds: float, *, heard: bool = True) -> None:
        for tick in range(round(seconds * 50)):
            self.now += 0.02
            if self.busy:
                self.link.offer_media()
            if heard and (self.busy or tick % 50 == 0):
                self.link.heard()

    def stamp(self, *, age: float) -> int:
        """Of a message sent ``age`` s ago; the path itself takes 40 ms."""
        return round((self.now - age - 0.04 + self.skew) * 1000)

    def arrives(self, *, age: float) -> Arrival:
        self.link.heard()
        arrival = self.link.judge(self.stamp(age=age))
        assert arrival is not None
        return arrival


def _after_a_cut(seconds: float, *, busy: bool = True) -> _Peer:
    peer = _Peer(busy=busy)
    peer.run(2)
    peer.arrives(age=0)  # what a heartbeat does: the offset is known
    peer.run(seconds, heard=False)
    return peer


@pytest.mark.parametrize("sampled", [False, True], ids=["burst", "after-a-sample"])
@pytest.mark.parametrize("busy", [False, True], ids=["quiet", "busy"])
def test_what_waited_in_a_cut_is_stale(busy: bool, sampled: bool) -> None:
    peer = _after_a_cut(3, busy=busy)
    if sampled:
        peer.run(0.1)
    old = peer.arrives(age=2)
    assert old.stale
    assert old.age_ms == pytest.approx(2000, abs=2)


def test_a_short_cut_of_a_busy_link_is_seen() -> None:
    peer = _after_a_cut(1)
    peer.run(0.7)
    assert peer.arrives(age=1).stale


@pytest.mark.parametrize("first_frame_s", [0.0, 0.01])
@pytest.mark.parametrize(
    ("busy", "silence", "stale"),
    [
        (True, 0.51, True),
        (True, 0.49, False),
        (False, 2.01, True),
        (False, 1.99, False),
    ],
    ids=["busy-cut", "busy-pause", "quiet-cut", "quiet-pause"],
)
def test_a_silence_is_measured_from_packet_to_packet(
    busy: bool, silence: float, stale: bool, first_frame_s: float
) -> None:
    peer = _Peer(busy=busy)
    peer.run(1.1)
    peer.arrives(age=0)
    ends_at = peer.now + silence
    peer.now += first_frame_s
    while busy and peer.now < ends_at:
        peer.link.offer_media()
        peer.now += 0.02
    peer.now = ends_at
    assert peer.arrives(age=0.4).stale is stale


def test_a_stamp_without_an_earlier_one_is_not_judged() -> None:
    peer = _Peer(stamps=False)
    peer.run(3)
    peer.link.heard()
    assert peer.link.judge(peer.stamp(age=0)) is None
    assert peer.arrives(age=0) == Arrival(0, stale=False)


def test_first_stamps_that_come_after_a_cut_are_stale() -> None:
    """All of them may have waited: none shows the offset for another."""
    peer = _Peer(stamps=False)
    peer.run(1)
    peer.run(2, heard=False)
    assert peer.arrives(age=1.5) == Arrival(None, stale=True)
    assert peer.arrives(age=1.5) == Arrival(None, stale=True)
    peer.run(2.1)
    peer.link.heard()
    assert peer.link.judge(peer.stamp(age=0)) is None
    assert peer.arrives(age=0) == Arrival(0, stale=False)


def test_first_stamps_show_nothing_over_a_second_cut_either() -> None:
    peer = _Peer(stamps=False)
    peer.run(1)
    peer.run(1.1, heard=False)
    assert peer.arrives(age=1).stale
    peer.run(0.7, heard=False)
    assert peer.arrives(age=1).stale


@pytest.mark.parametrize("pause", [1.0, 1.9])
def test_a_station_that_stalls_with_its_sound_does_not_make_a_break(
    pause: float,
) -> None:
    peer = _Peer()
    peer.run(2)
    peer.now += pause
    peer.link.offer_media()
    assert not peer.arrives(age=pause - 0.1).stale


def test_a_second_cut_soon_after_the_first_is_seen() -> None:
    peer = _after_a_cut(1)
    peer.run(0.3)
    peer.run(1, heard=False)
    assert peer.arrives(age=0.8).stale


@pytest.mark.parametrize("sound", ["never", "switched-off"])
def test_a_last_write_lost_on_a_healthy_link_runs_when_it_is_sent_again(
    sound: str,
) -> None:
    """The knob is heard often, then only the timer of the lost packet speaks."""
    peer = _Peer(busy=sound == "switched-off")
    peer.run(2)
    peer.arrives(age=0)
    peer.busy = False
    for _ in range(10):
        peer.link.heard()
        peer.run(0.1)
    peer.run(1.0, heard=False)
    assert peer.arrives(age=1.0) == Arrival(1000, stale=False)


def test_sound_that_starts_in_a_silence_does_not_make_it_a_break() -> None:
    peer = _after_a_cut(0.6, busy=False)
    peer.busy = True
    peer.run(0.2, heard=False)
    assert not peer.arrives(age=0.9).stale


@pytest.mark.parametrize("busy", [False, True], ids=["quiet", "busy"])
def test_a_fresh_command_that_ends_the_silence_runs(busy: bool) -> None:
    peer = _after_a_cut(3, busy=busy)
    assert not peer.arrives(age=0).stale


def test_a_command_sent_after_the_return_runs_however_late_it_is() -> None:
    peer = _after_a_cut(3)
    peer.run(1.0)
    assert peer.arrives(age=1.5).stale
    assert not peer.arrives(age=0.6).stale


@pytest.mark.parametrize(
    ("silence", "busy"), [(0.4, True), (0.8, False)], ids=["busy", "quiet"]
)
def test_an_ordinary_silence_makes_nothing_stale(silence: float, busy: bool) -> None:
    peer = _after_a_cut(silence, busy=busy)
    assert not peer.arrives(age=silence).stale


def test_a_slow_healthy_link_makes_nothing_stale() -> None:
    peer = _Peer()
    peer.run(1)
    peer.arrives(age=0)
    peer.run(5)
    late = peer.arrives(age=1.5)
    assert late == Arrival(1500, stale=False)


def test_clocks_that_drift_apart_do_not_age_fresh_commands() -> None:
    peer = _Peer()
    peer.run(1)
    for _ in range(180):  # an hour at 200 ppm: 0.72 s in all
        peer.arrives(age=0)
        peer.run(20)
        peer.skew -= 0.004
    peer.run(3, heard=False)
    assert not peer.arrives(age=0).stale
    assert peer.arrives(age=1).stale


def test_nothing_is_judged_when_the_packets_are_not_noted() -> None:
    link = PeerLink(clock=lambda: 1000.0)
    assert [link.judge(5_000), link.judge(3_000)] == [None, None]


async def test_a_mark_judges_the_next_text_and_never_reaches_the_handler() -> None:
    pytest.importorskip("aiortc")
    client_pc, server_pc, client, server = await _negotiate()
    try:
        judged: list[int] = []

        def judge(sent_ms: int) -> Arrival:
            judged.append(sent_ms)
            return _STALE

        conn = WebRtcDataChannelConnection(
            await server,
            server_pc,
            peer_link=SimpleNamespace(judge=judge),  # type: ignore[arg-type]
        )
        conn.sent_clock = True
        await await_until(
            lambda: client.readyState == "open", timeout=15.0, description="open"
        )
        for message in (encode_sent_mark(7), "one", "two", b"odd", "three"):
            client.send(message)
        got = []
        for _ in range(3):
            got.append((await asyncio.wait_for(conn.recv(), 15), conn.arrival))
        assert got == [
            ((WS_OP_TEXT, b"one"), _STALE),
            ((WS_OP_TEXT, b"two"), None),
            ((WS_OP_TEXT, b"three"), None),
        ]
        assert judged == [7]
    finally:
        await client_pc.close()
        await server_pc.close()


@pytest.mark.parametrize("at_station", [True, False])
async def test_a_mark_in_one_burst_with_the_attach_frame_counts(
    at_station: bool,
) -> None:
    """The first command can come in before the attach frame is read; and a client
    keeps the compressed text that comes in one burst with the hello."""
    listeners: dict[str, Any] = {}
    channel = SimpleNamespace(
        label="control", readyState="open", on=listeners.__setitem__
    )
    conn = WebRtcDataChannelConnection(
        channel,  # type: ignore[arg-type]
        SimpleNamespace(connectionState="connected"),  # type: ignore[arg-type]
        peer_link=SimpleNamespace(judge=lambda _sent_ms: _STALE)  # type: ignore[arg-type]
        if at_station
        else None,
    )
    for message in ("attach", encode_sent_mark(7), "one", "two"):
        listeners["message"](message)
    got = [(await conn.recv(), conn.arrival) for _ in range(3)]
    if not at_station:
        assert got[1] == ((WS_OP_BINARY, encode_sent_mark(7)), None)
        return
    assert got == [
        ((WS_OP_TEXT, b"attach"), None),
        ((WS_OP_TEXT, b"one"), _STALE),
        ((WS_OP_TEXT, b"two"), None),
    ]


# ── control channel ──────────────────────────────────────────────────────


async def test_control_refuses_stale_commands_in_their_turn(
    desk: SimpleNamespace,  # noqa: F811
) -> None:
    web = desk.web("web")
    web.ws.arrival = _STALE
    await web.receive("ptt_on")
    await web.receive("set_freq", freq=14_074_000)
    web.ws.arrival = _FRESH
    await web.receive("ptt_on")
    await web.dispatch()
    first, second, third = web.replies
    for reply in (first, second):
        assert (reply["ok"], reply["message"]) == (False, "controller_not_ready")
    assert [first["id"], second["id"]] == ["ptt_on", "set_freq"]
    assert third["ok"] is True
    assert desk.operations() == [ActuationOperation.PTT_ON]


@pytest.mark.parametrize(
    ("command", "data", "late"),
    [
        (0x17, "FF", True),
        (0x29, "0017FF", True),
        (0x17, "4351", False),
        (0x29, "001743", False),
    ],
)
async def test_a_stale_raw_cw_stop_goes_on_from_the_control_channel(
    desk: SimpleNamespace,  # noqa: F811
    command: int,
    data: str,
    late: bool,
) -> None:
    web = desk.web("web")
    web.ws.arrival = _STALE
    await web.receive("send_civ", command=command, data=data)
    await web.dispatch()
    (reply,) = web.replies
    assert reply["ok"] is late, reply
    assert late or reply["message"] == "controller_not_ready"
    assert [
        (entry.command.command, entry.command.data)
        for entry in desk.rig.drained_entries
    ] == ([(command, bytes.fromhex(data))] if late else [])


async def test_a_stale_press_leaves_the_waiting_one_alone(
    desk: SimpleNamespace,  # noqa: F811
) -> None:
    web = desk.web("web")
    web.ws.arrival = _FRESH
    await web.receive("ptt_on")
    web.ws.arrival = _STALE
    await web.receive("ptt_on")
    await web.dispatch()
    assert sorted(reply["ok"] for reply in web.replies) == [False, True]
    assert desk.holder() is not None


@pytest.mark.parametrize("release", ["ptt_off", "ptt-false"])
async def test_a_held_key_survives_a_stale_command_and_a_stale_release_ends_it(
    desk: SimpleNamespace,  # noqa: F811
    release: str,
) -> None:
    web = desk.web("web")
    await web.key()
    web.ws.arrival = _STALE
    await web.receive("set_freq", freq=14_074_000)
    await web.dispatch()
    assert desk.holder() is not None
    if release == "ptt_off":
        await web.receive("ptt_off")
    else:
        await web.receive("ptt", state=False)
    await web.dispatch()
    assert desk.holder() is None
    assert desk.operations()[-1] is ActuationOperation.FORCE_RECEIVE


# ── CAT ──────────────────────────────────────────────────────────────────


async def test_cat_refuses_stale_writes_and_still_releases(
    desk: SimpleNamespace,  # noqa: F811
) -> None:
    cat = desk.cat()
    cat.ws.arrival = _STALE
    await cat.send("T 1\nF 14074000")
    assert cat.ws.sent == ["RPRT -9\n", "RPRT -9\n"]
    assert desk.operations() == []
    cat.ws.arrival = _FRESH
    await cat.send("T 1")
    cat.ws.arrival = _STALE
    await cat.send("F 14074000")
    assert desk.holder() is not None
    await cat.send("T 0")
    assert cat.ws.sent[2:] == ["RPRT 0\n", "RPRT -9\n", "RPRT 0\n"]
    assert desk.holder() is None


async def test_a_stale_raw_cw_stop_goes_on_to_the_radio(
    desk: SimpleNamespace,  # noqa: F811
) -> None:
    desk.rig.radio._send_civ_raw = send = AsyncMock(return_value=None)
    cat = desk.cat()
    cat.ws.arrival = _STALE
    await cat.send("w FE FE 94 E0 17 43 51 FD")
    assert cat.ws.sent == ["RPRT -9\n"]
    send.assert_not_awaited()
    await cat.send("w FE FE 94 E0 17 FF FD")
    assert send.await_args is not None
    assert send.await_args.args[0] == bytes.fromhex("FEFE94E017FFFD")


@pytest.mark.parametrize(
    ("command", "late"),
    [
        (RigctldCommand("f", "get_freq", is_set=False), True),
        (RigctldCommand("F", "set_freq", ("14074000",), is_set=True), False),
        (RigctldCommand("T", "set_ptt", ("1",), is_set=True), False),
        (RigctldCommand("T", "set_ptt", ("0",), is_set=True), True),
        (RigctldCommand("U", "set_func", ("TUNER", "1"), is_set=True), False),
        (RigctldCommand("U", "set_func", ("TUNER", "0"), is_set=True), True),
        (RigctldCommand("U", "set_func", ("tuner", "00"), is_set=True), True),
        (RigctldCommand("U", "set_func", ("NB", "0"), is_set=True), False),
        # ``w`` is not marked as a write, yet it can key the radio.
        (
            RigctldCommand("w", "send_raw", tuple("FE FE 94 E0 1C 00 01 FD".split())),
            False,
        ),
        (
            RigctldCommand("w", "send_raw", tuple("FE FE 94 E0 1C 00 00 FD".split())),
            True,
        ),
        *(
            (RigctldCommand("w", "send_raw", tuple(frame.split())), late)
            for frame, late in (
                ("FE FE 94 E0 1C 01 00 FD", True),
                ("FE FE 94 E0 28 00 00 FD", True),
                ("FE FE 94 E0 17 FF FD", True),
                ("FE FE 98 E0 29 00 17 FF FD", True),
                ("FE FE 98 E0 29 00 1C 00 00 FD", True),
                ("FE FE 98 E0 29 00 1C 01 00 FD", True),
                ("FE FE 98 E0 29 00 28 00 00 FD", True),
                ("FE FE 94 E0 17 43 51 FD", False),
                ("FE FE 94 E0 17 FF 43 FD", False),
                ("FE FE 98 E0 29 00 17 43 FD", False),
                ("FE FE 94 E0 1C 01 02 FD", False),
            )
        ),
        (RigctldCommand("w", "send_raw", ("junk",)), False),
    ],
    ids=lambda value: (
        " ".join((value.long_cmd, *value.args))
        if isinstance(value, RigctldCommand)
        else None
    ),
)
def test_which_cat_commands_run_late(command: RigctldCommand, late: bool) -> None:
    assert runs_late(command) is late


# ── api channel ──────────────────────────────────────────────────────────

_TRANSMIT = "/api/v1/managed-transmit/command"


@pytest.mark.parametrize(
    ("method", "path", "body", "late"),
    [
        ("GET", "/api/v1/info", None, True),
        ("POST", "/api/v1/controller", {"kind": "pro"}, True),
        ("POST", "/api/v1/radio/cw/stop", {}, True),
        ("POST", "/api/v1/radio/cw/send", {"text": "CQ"}, False),
        ("POST", _TRANSMIT, {"operation": "transmit_on"}, False),
        ("POST", _TRANSMIT, {"operation": "force_off"}, True),
        ("POST", "/api/v1/commands", {"name": "set_freq", "params": {}}, False),
        ("POST", "/api/v1/commands", {"name": "ptt_off", "params": {}}, True),
        (
            "POST",
            "/api/v1/commands",
            {"name": "set_tuner_status", "params": {"value": 0}},
            True,
        ),
        (
            "POST",
            "/api/v1/commands",
            {"name": "set_tuner_status", "params": {"value": 2}},
            False,
        ),
        ("POST", "/api/v1/commands", {"name": "stop_cw_text", "params": {}}, True),
        ("POST", "/api/v1/commands", {"name": "stop_cw_text"}, True),
        ("POST", "/api/v1/commands", {"name": "get_tuner_status"}, True),
        ("POST", "/api/v1/commands", {"name": "send_cw_text", "params": {}}, False),
        ("POST", "/api/v1/commands", ["junk"], False),
    ],
)
def test_which_api_requests_run_late(
    method: str, path: str, body: object, late: bool
) -> None:
    assert api_runs_late(method, path, body) is late


@pytest.mark.parametrize(
    ("arrival", "beats", "admitted"),
    [
        (_STALE, "steady", False),
        (_FRESH, "steady", True),
        (_FRESH, "gap", True),  # a stamp knows better than the heartbeats
        (None, "steady", True),
        (None, "gap", False),
    ],
    ids=["stale", "fresh", "fresh-after-a-gap", "no-stamp", "no-stamp-after-a-gap"],
)
async def test_an_api_command_is_judged_by_its_stamp(
    station: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    arrival: Arrival | None,
    beats: str,
    admitted: bool,
) -> None:
    server, _ = station
    controller = server._controller
    now = [100.0]
    monkeypatch.setattr(controller, "_clock", lambda: now[0])
    radio = make_mock_radio()
    radio._controller_authority = controller
    radio.capabilities = {CAP_CW}
    radio.send_cw_text = AsyncMock()
    monkeypatch.setattr(server, "_radio", radio)
    server.command_queue.bind_connection_generation(lambda: 1)
    key, ticket = open_session(controller, "a")
    controller.heartbeat(ticket)
    now[0] += 5 if beats == "gap" else 1
    controller.heartbeat(ticket)
    link = PeerLink()
    monkeypatch.setattr(link, "judge", lambda _ms: arrival)
    sent: list[bytes] = []

    async def send_binary(data: bytes) -> None:
        sent.append(data)

    handler = ApiChannelHandler(
        SimpleNamespace(send_binary=send_binary, peer_link=link),  # type: ignore[arg-type]
        server,
        ("stub", 0),
    )
    head = ApiRequestHead(
        "POST",
        "/api/v1/radio/cw/send",
        {},
        {"x-rigplane-controller": key},
        sent_ms=None if arrival is None else 7,
    )
    for kind, data in (
        (ApiMessageType.REQ_HEAD, head.encode()),
        (ApiMessageType.REQ_BODY, b'{"text":"CQ"}'),
        (ApiMessageType.END, b""),
    ):
        await handler._handle_message(WS_OP_BINARY, ApiFrame(kind, 1, data).encode())
    await handler._requests[1].task
    frames = [ApiFrame.parse(data) for data in sent]
    status = json.loads(frames[0].payload)["status"]
    assert (status < 300) is admitted, frames
    if not admitted:
        assert status == 503
        assert json.loads(frames[1].payload)["error"] == "controller_not_ready"
    assert radio.send_cw_text.await_count == int(admitted)


@pytest.mark.parametrize(
    ("stamps", "cut", "admitted"),
    [
        (True, "none", True),
        (True, "before-the-end", False),
        (False, "none", True),
        (True, "heartbeats-only", True),
        (False, "heartbeats-only", False),
        (False, "before-the-head", False),
        (True, "before-the-head", False),
        (False, "long-before-the-end", False),
    ],
)
async def test_an_api_request_is_judged_with_its_head_and_its_end(
    station: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    stamps: bool,
    cut: str,
    admitted: bool,
) -> None:
    """A break can part them; and a late head must not vouch for its own end.

    Nor does the first stamp of a peer: the gap in its heartbeats still counts.
    """
    server, _ = station
    radio = make_mock_radio()
    radio._controller_authority = server._controller
    radio.capabilities = {CAP_CW}
    radio.send_cw_text = AsyncMock()
    monkeypatch.setattr(server, "_radio", radio)
    server.command_queue.bind_connection_generation(lambda: 1)
    now = [100.0]
    monkeypatch.setattr(server._controller, "_clock", lambda: now[0])
    key, ticket = open_session(server._controller, "a")
    server._controller.heartbeat(ticket)
    now[0] += 5 if cut == "heartbeats-only" else 1
    server._controller.heartbeat(ticket)
    peer = _Peer(stamps=stamps)
    peer.run(1)
    sent: list[bytes] = []

    async def send_binary(data: bytes) -> None:
        sent.append(data)

    handler = ApiChannelHandler(
        SimpleNamespace(send_binary=send_binary, peer_link=peer.link),  # type: ignore[arg-type]
        server,
        ("stub", 0),
    )
    head = ApiRequestHead(
        "POST",
        "/api/v1/radio/cw/send",
        {},
        {"x-rigplane-controller": key},
        sent_ms=peer.stamp(age=0),
    )

    async def receive(kind: ApiMessageType, data: bytes) -> None:
        peer.link.heard()
        await handler._handle_message(WS_OP_BINARY, ApiFrame(kind, 1, data).encode())

    if cut in ("before-the-head", "long-before-the-end"):
        peer.run(3, heard=False)
    await receive(ApiMessageType.REQ_HEAD, head.encode())
    if cut == "long-before-the-end":
        peer.run(2.5)  # by now the end alone would pass
    if cut == "before-the-end":
        peer.run(3, heard=False)
    task = handler._requests[1].task
    await receive(ApiMessageType.REQ_BODY, b'{"text":"CQ"}')
    await receive(ApiMessageType.END, b"")
    await task
    if cut == "long-before-the-end":
        # The late stamp vouches for nothing: a request that waited in the
        # next cut has no earlier one to be fresh against.
        late = peer.stamp(age=0.45)
        peer.run(0.8, heard=False)
        peer.link.heard()
        verdict = peer.link.judge(late)
        assert verdict is not None and verdict.stale
    status = json.loads(ApiFrame.parse(sent[0]).payload)["status"]
    assert status == (200 if admitted else 503)
    assert radio.send_cw_text.await_count == int(admitted)


# ── the whole station ────────────────────────────────────────────────────


@_webrtc
@pytest.mark.timeout(120)
@pytest.mark.realtime(
    reason="a real aiortc link, whose clock the station compares the stamps with"
)
async def test_a_station_judges_control_and_cat_by_the_link_of_their_peer(
    tmp_path: Any,
) -> None:
    stack = await _stand_up_stack(tmp_path)
    peer = _DcControlClient()

    def now_ms() -> int:
        return round(time.monotonic() * 1000)

    async def command(command_id: str, name: str, *, age_ms: int = 0) -> Any:
        peer._channel.send(encode_sent_mark(now_ms() - age_ms))  # noqa: SLF001
        return await peer.command(command_id, name)

    try:
        await peer.connect_via_http(stack.web.port, host_only=True, web=stack.web)
        key = await _acquire_session(stack.web.port)
        await peer.attach(key, sent_clock=True)
        (session,) = stack.web._webrtc_sessions._sessions.values()  # noqa: SLF001
        link = session.peer_link
        await await_until(
            lambda: link._heard_at is not None,  # noqa: SLF001
            timeout=10.0,
            description="the peer's packets are noted",
        )
        assert (await command("on", "ptt_on"))["ok"] is True
        assert (await command("off", "ptt_off"))["ok"] is True

        cat = peer._pc.createDataChannel("rigctl", ordered=True)  # noqa: SLF001
        frames: list[Any] = []
        cat.on("message", frames.append)
        await await_until(
            lambda: cat.readyState == "open", timeout=10.0, description="rigctl open"
        )
        cat.send(json.dumps({"type": "attach", "v": 2, "controller_key": key}))
        await await_until(lambda: frames, timeout=10.0, description="rigctl attached")
        assert json.loads(frames.pop())["type"] == "attached"

        await peer.heartbeat()
        # The next packet ends a silence of three seconds.
        link._heard_at = time.monotonic() - 3  # noqa: SLF001
        old = await command("late", "ptt_on", age_ms=2000)
        assert (old["ok"], old["message"]) == (False, "controller_not_ready")
        for line, age_ms in (("T 1\n", 2000), ("T 0\n", 2000), ("f\n", 2000)):
            cat.send(encode_sent_mark(now_ms() - age_ms))
            cat.send(line)
        await await_until(
            lambda: len(frames) == 3, timeout=10.0, description="CAT answers"
        )
        assert frames == ["RPRT -9\n", "RPRT 0\n", "14074000\n"]
        assert stack.sim.ptt_on is False
        assert (await command("again", "ptt_on"))["ok"] is True
        assert (await command("end", "ptt_off", age_ms=2000))["ok"] is True
    finally:
        await peer.close()
        await _tear_down_stack(stack)
