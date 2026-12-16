"""Recall of a memory channel (MOR-3627, MOR-4219): ``set_memory_mode`` with a group.

IC-705: ``08 A0 gggg`` selects the memory group, ``08 cccc`` the channel, and
the bare ``08`` switches the radio to the Memory mode; the channel-addressed
radios (IC-7300, IC-7610) send ``08 cccc`` and the bare ``08``. Every frame is
answered with an ACK. Before MOR-4219 the bare ``08`` was never sent, so a
radio in the VFO mode acknowledged both selects and stayed where it was. The
operation writes no contents and sends no transmit-start command.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from _helpers import CIV_HEADER_SIZE, wrap_civ_in_udp
from rigplane.backends.yaesu_cat.observations import YaesuObservationAdapter
from rigplane.backends.yaesu_cat.poller import YaesuCatPoller
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.commands import CONTROLLER_ADDR, _CMD_ACK
from rigplane.commands._frame import build_civ_frame
from rigplane.core.command_dispatch import CommandUnsupportedError
from rigplane.core.exceptions import CommandError, CommandRejectedError
from rigplane.core.radio_protocol import TuningSource
from rigplane.core.state_store import StateSnapshot, StateStore
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.profiles import get_radio_profile
from rigplane.radio import IcomRadio
from rigplane.rig_loader import load_rig
from rigplane.runtime import radio as radio_module
from rigplane.runtime._poller_types import (
    CommandQueueEntry,
    execute_command_queue_entry,
)
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.types import CivFrame
from rigplane.web.radio_poller import RadioPoller, SetMemoryMode
from rigplane.web.runtime_helpers import (
    build_public_state_payload_from_snapshot,
    snapshot_field_status_inputs,
)
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.state_schema import ServerStatePublic
from support.command_consumer import run_command_consumer
from test_ftx1_memory_read import _radio as _ftx1_answers_radio
from test_ftx1_memory_read import _serial_radio
from test_memory_commands import TestHandlerMemoryDispatch
from test_radio import MockTransport
from test_web_split_writes import _request
from test_yaesu_cat_transport import FakeStreamReader, FakeStreamWriter

_NAK = 0xFA


def _answer(command: int, addr: int = 0xA4) -> bytes:
    return wrap_civ_in_udp(build_civ_frame(CONTROLLER_ADDR, addr, command))


def _radio(model: str, transport: MockTransport) -> IcomRadio:
    radio = IcomRadio("192.168.1.100", timeout=2.0, model=model)
    radio._civ_transport = radio._ctrl_transport = transport
    radio._connected = True
    return radio


def _ack_each(transport: MockTransport, count: int, addr: int = 0xA4) -> None:
    for send in range(1, count + 1):
        transport.queue_response_on_send(send, _answer(_CMD_ACK, addr))


async def _await_request(
    task: asyncio.Task[tuple[int | None, dict[str, object]]], description: str
) -> tuple[int | None, dict[str, object]]:
    """Drive a socket ``_request`` task through the shared real-event helper.

    ``_request`` itself carries loop-clock deadlines (``asyncio.wait_for``),
    which cannot fire while the virtual clock is frozen: a missing response
    would stall inside ``_request`` until the watchdog. Waiting for the task
    with ``await_until`` (a real-time bound) surfaces a stuck request as a
    named failed wait instead, and the task is cancelled and reaped so a
    failed test leaves no pending request behind. The task's own
    result/exception propagates unchanged.
    """
    try:
        await await_until(lambda: task.done(), description=description)
    except BaseException:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise
    return task.result()


@pytest.mark.asyncio
async def test_ic705_recall_selects_group_channel_then_memory_mode() -> None:
    transport = MockTransport()
    _ack_each(transport, 3)
    radio = _radio("IC-705", transport)
    try:
        await radio.set_memory_mode(4, group=12)
    finally:
        radio._connected = False
    expected = ["fefea4e008a00012fd", "fefea4e0080004fd", "fefea4e008fd"]
    assert len(transport.sent_packets) == 3
    for packet, frame in zip(transport.sent_packets, expected, strict=True):
        assert packet.endswith(bytes.fromhex(frame))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "addr"), [("IC-7300", 0x94), ("IC-705", 0xA4), ("IC-7610", 0x98)]
)
async def test_icom_switch_uses_bare_selects(model: str, addr: int) -> None:
    transport = MockTransport()
    _ack_each(transport, 2, addr)
    radio = _radio(model, transport)
    try:
        await radio.select_tuning_source(TuningSource.MEMORY)
        await radio.select_tuning_source(TuningSource.VFO)
    finally:
        radio._connected = False
    assert [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets] == [
        bytes.fromhex(f"fefe{addr:02x}e008fd"),
        bytes.fromhex(f"fefe{addr:02x}e007fd"),
    ]


def _ftx1_mode_readback(
    reply: bytes, monkeypatch: pytest.MonkeyPatch, channel: bytes = b"MC000025;"
) -> tuple[YaesuCatRadio, FakeStreamWriter]:
    radio, wire = _serial_radio([])
    write = wire.write

    def write_with_reply(data: bytes) -> None:
        write(data)
        if data == b"MC0;":
            monkeypatch.setattr(
                radio._transport, "_reader", FakeStreamReader([channel])
            )
        elif data == b"VM0;":
            monkeypatch.setattr(radio._transport, "_reader", FakeStreamReader([reply]))

    monkeypatch.setattr(wire, "write", write_with_reply)
    return radio, wire


@asynccontextmanager
async def _ftx1_web_peer(radio: YaesuCatRadio):
    """A real WebServer over the radio's fake CAT wire, mirroring ``recall_web``.

    The queued command runs through the production queue consumer path —
    ``execute_command_queue_entry`` around the real Yaesu dispatcher — so an
    HTTP/WS ``set_memory_mode`` is exercised end to end down to the wire.
    """
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    poller = YaesuCatPoller(radio, command_queue=web.command_queue)

    async def execute(entry: CommandQueueEntry) -> None:
        await execute_command_queue_entry(
            entry, lambda claimed: poller._execute_command(claimed.command)
        )

    web._server = await asyncio.start_server(web._accept_client, "127.0.0.1", 0)
    entries = []
    consumer = asyncio.create_task(
        run_command_consumer(web.command_queue, execute, entries=entries, count=1)
    )
    try:
        yield web, entries, consumer
    finally:
        web._server.close()
        await web._server.wait_closed()
        web._server = None
        tasks = (consumer, *tuple(web._client_tasks))
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        radio._transport._connected = False


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize(
    ("source", "reply", "target", "written"),
    [
        # VFO: VM000; then the VM0; readback confirms VM000;.
        ("vfo", b"VM000;", TuningSource.VFO, [b"VM000;", b"VM0;"]),
        # Memory (MOR-5759, real FTX-1 2026-12-15): VM011; is rejected by
        # the radio, so memory mode is entered by re-selecting the radio's
        # current memory channel — MC0; read, MC write, VM0; confirm.
        (
            "memory",
            b"VM011;",
            TuningSource.MEMORY,
            [b"MC0;", b"MC000025;", b"VM0;"],
        ),
    ],
)
async def test_ftx1_web_source_switch_reaches_the_cat_wire(
    source: str,
    reply: bytes,
    target: TuningSource,
    written: list[bytes],
    protocol: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radio, wire = _ftx1_mode_readback(reply, monkeypatch)
    async with _ftx1_web_peer(radio) as (web, entries, consumer):
        request_task = asyncio.create_task(
            _request(web, protocol, "set_memory_mode", {"source": source})
        )
        status, result = await _await_request(
            request_task, "the tuning source switch to complete"
        )
        await await_until(
            lambda: consumer.done(), description="the switch consumer to finish"
        )
        await consumer

    assert status == (200 if protocol == "http" else None)
    assert result["ok"] is True
    assert result["result"] == {"source": source}
    assert [entry.command for entry in entries] == [SetMemoryMode(target)]
    assert wire.written == written
    assert b"VM011;" not in wire.written  # the real radio rejects VM011;


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
async def test_ftx1_web_recall_selects_channel_then_switches_to_memory(
    protocol: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOR-5759: MC alone recalls the channel and enters memory mode."""
    radio, wire = _ftx1_mode_readback(b"VM011;", monkeypatch)
    async with _ftx1_web_peer(radio) as (web, entries, consumer):
        request_task = asyncio.create_task(
            _request(web, protocol, "set_memory_mode", {"channel": 25, "recall": True})
        )
        status, result = await _await_request(request_task, "the recall to complete")
        await await_until(
            lambda: consumer.done(), description="the recall consumer to finish"
        )
        await consumer

    assert status == (200 if protocol == "http" else None)
    assert result["ok"] is True
    assert result["result"] == {"group": 0, "channel": 25}
    assert [entry.command for entry in entries] == [SetMemoryMode(25, 0)]
    assert wire.written == [b"MC000025;", b"VM0;"]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize(
    ("params", "written"),
    [
        # The channel write is refused: the mode switch never runs.
        ({"channel": 25, "recall": True}, [b"MC000025;"]),
        # The VFO write itself is refused.
        ({"source": "vfo"}, [b"VM000;"]),
        # The current-channel read is refused: no MC write follows.
        ({"source": "memory"}, [b"MC0;"]),
    ],
)
async def test_ftx1_web_rejected_switch_reports_radio_nak(
    params: dict[str, object], written: list[bytes], protocol: str
) -> None:
    radio, wire = _serial_radio([b"?;"])
    async with _ftx1_web_peer(radio) as (web, entries, consumer):
        request_task = asyncio.create_task(
            _request(web, protocol, "set_memory_mode", params)
        )
        status, result = await _await_request(request_task, "the refusal to arrive")
        with pytest.raises(CommandRejectedError):
            await consumer

    assert status == (409 if protocol == "http" else None)
    assert result["ok"] is False
    assert result["error"] == "radio_nak"
    assert len(entries) == 1
    assert wire.written == written


@pytest.mark.asyncio
async def test_ftx1_switch_reports_a_nak() -> None:
    radio, wire = _serial_radio([b"?;"])
    with pytest.raises(CommandRejectedError):
        await radio.select_tuning_source(TuningSource.VFO)
    assert wire.written == [b"VM000;"]


@pytest.mark.asyncio
async def test_ftx1_memory_switch_reports_a_rejected_channel_read() -> None:
    """A ``?;`` to the MC0; read is a refusal, not a silent success."""
    radio, wire = _serial_radio([b"?;"])
    with pytest.raises(CommandRejectedError):
        await radio.select_tuning_source(TuningSource.MEMORY)
    assert wire.written == [b"MC0;"]


@pytest.mark.asyncio
async def test_ftx1_switch_refuses_a_different_readback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radio, wire = _ftx1_mode_readback(b"VM010;", monkeypatch)
    with pytest.raises(CommandError, match="did not confirm"):
        await radio.select_tuning_source(TuningSource.MEMORY)
    assert wire.written == [b"MC0;", b"MC000025;", b"VM0;"]


@pytest.mark.asyncio
async def test_ft991a_without_directional_profile_data_refuses_switch() -> None:
    rig = load_rig(Path(__file__).parents[1] / "rigs" / "ft991a.toml")
    radio = YaesuCatRadio("/dev/null", profile=rig)
    with pytest.raises(CommandUnsupportedError):
        await radio.select_tuning_source(TuningSource.VFO)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "addr", "channel", "channel_frame"),
    [
        ("IC-7300", 0x94, 4, "fefe94e0080004fd"),
        ("IC-7300MK2", 0xB6, 99, "fefeb6e0080099fd"),
        ("IC-7610", 0x98, 101, "fefe98e0080101fd"),
    ],
)
async def test_channel_addressed_recall_selects_the_channel_then_the_memory_mode(
    model: str, addr: int, channel: int, channel_frame: str
) -> None:
    transport = MockTransport()
    _ack_each(transport, 2, addr)
    radio = _radio(model, transport)
    assert radio._radio_addr == addr
    try:
        await radio.set_memory_mode(channel, group=0)
    finally:
        radio._connected = False
    expected = [channel_frame, f"fefe{addr:02x}e008fd"]
    assert [p[CIV_HEADER_SIZE:] for p in transport.sent_packets] == [
        bytes.fromhex(frame) for frame in expected
    ]


@pytest.mark.asyncio
async def test_channel_addressed_recall_refuses_a_group_it_does_not_have() -> None:
    transport = MockTransport()
    radio = _radio("IC-7300", transport)
    try:
        with pytest.raises(ValueError, match="memory group must be 0, got 1"):
            await radio.set_memory_mode(4, group=1)
    finally:
        radio._connected = False
    assert transport.sent_packets == []


@pytest.mark.asyncio
async def test_a_refused_memory_mode_switch_is_an_error() -> None:
    """The last frame (bare 08) NAKed: the recall fails, it is not silent."""
    transport = MockTransport()
    _ack_each(transport, 2)
    transport.queue_response_on_send(3, _answer(_NAK))
    radio = _radio("IC-705", transport)
    try:
        with pytest.raises(CommandRejectedError, match="rejected memory recall 12/4"):
            await radio.set_memory_mode(4, group=12)
    finally:
        radio._connected = False
    assert len(transport.sent_packets) == 3


@pytest.mark.asyncio
async def test_an_answer_that_is_not_an_ack_is_an_error() -> None:
    radio = _radio("IC-705", MockTransport())

    async def fake_expect(civ: bytes, **_: object):
        # A data reply (03 + frequency) where an ACK is due.
        return CivFrame(CONTROLLER_ADDR, 0xA4, 0x03, None, b"\x00\x40\x07\x14\x00", 0)

    radio._send_civ_expect = fake_expect  # type: ignore[method-assign]
    try:
        with pytest.raises(CommandError, match="Expected ACK for memory recall"):
            await radio.set_memory_mode(4, group=12)
    finally:
        radio._connected = False


@pytest.mark.asyncio
async def test_ic705_recall_reports_a_rejection() -> None:
    transport = MockTransport()
    transport.queue_response_on_send(1, _answer(_NAK))
    radio = _radio("IC-705", transport)
    try:
        with pytest.raises(CommandError, match="rejected memory recall 12/4"):
            await radio.set_memory_mode(4, group=12)
    finally:
        radio._connected = False
    assert len(transport.sent_packets) == 1  # the channel is not selected after a NAK


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-9700"])
async def test_recall_needs_a_profile_that_declares_it(model: str) -> None:
    transport = MockTransport()
    radio = _radio(model, transport)
    try:
        with pytest.raises(CommandError, match="does not support memory recall"):
            await radio.set_memory_mode(1, group=1)
    finally:
        radio._connected = False
    assert transport.sent_packets == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("group", "channel"), [(100, 0), (0, 100), (-1, 0)])
async def test_recall_refuses_a_slot_outside_the_profile(
    group: int, channel: int
) -> None:
    transport = MockTransport()
    radio = _radio("IC-705", transport)
    try:
        with pytest.raises(ValueError):
            await radio.set_memory_mode(channel, group=group)
    finally:
        radio._connected = False
    assert transport.sent_packets == []


@pytest.mark.asyncio
async def test_two_recalls_never_interleave_their_group_and_channel_selects() -> None:
    radio = _radio("IC-705", MockTransport())
    sent: list[bytes] = []

    async def fake_expect(civ: bytes, **_: object):
        sent.append(civ)
        await asyncio.sleep(0)  # let the other recall run if nothing serializes them
        return CivFrame(CONTROLLER_ADDR, 0xA4, _CMD_ACK, None, b"", 0x00)

    radio._send_civ_expect = fake_expect  # type: ignore[method-assign]
    try:
        await asyncio.gather(
            radio.set_memory_mode(4, group=1), radio.set_memory_mode(7, group=2)
        )
    finally:
        radio._connected = False
    assert [frame[4:-1].hex() for frame in sent] == [
        "08a00001",
        "080004",
        "08",
        "08a00002",
        "080007",
        "08",
    ]


@pytest.fixture
def recall_model() -> str:
    return "IC-705"


@pytest.fixture
async def recall_web(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, recall_model: str
):
    # ``IcomRadio.radio_ready`` subtracts ``_last_civ_data_received`` from the
    # radio module's own ``time.monotonic``: scope that module to the shared
    # virtual clock so the seed below and the reader share one time domain no
    # matter how much real time passes before the first client connects (the
    # 5 s idle window would otherwise flip a slow setup to not-ready, and the
    # control handler's 0.1 s readiness polls could never elapse).
    virtual_clock.scope_to(monkeypatch, radio_module)
    transport = MockTransport()
    radio = _radio(recall_model, transport)
    radio._civ_stream_ready = True
    radio._last_civ_data_received = virtual_clock()
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    poller = RadioPoller(radio, web.command_queue, state_store=web.command_state_store)
    # Match _web_peer -> _peer: publish observed receive state before consuming.
    web.command_state_store.apply_current(
        Observation(
            path=FieldPath.global_("tx_state", "ptt"),
            value=False,
            source=SourceMetadata(source="test", provider="tests"),
            timestamp_monotonic=asyncio.get_running_loop().time(),
            max_age=60,
        )
    )
    web._server = await asyncio.start_server(web._accept_client, "127.0.0.1", 0)
    entries = []

    consumer = asyncio.create_task(
        run_command_consumer(
            web.command_queue, poller._execute_queued_entry, entries=entries, count=1
        )
    )
    try:
        yield web, transport, entries, consumer
    finally:
        web._server.close()
        await web._server.wait_closed()
        web._server = None
        tasks = (consumer, *tuple(web._client_tasks))
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        radio._connected = False
        await radio._force_cleanup_civ()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize("explicit_recall", [False, True])
@pytest.mark.parametrize(
    ("channel", "channel_frame"),
    [(0, "fefea4e0080000fd"), (4, "fefea4e0080004fd")],
)
async def test_ic705_web_recall_executes_group_then_channel(
    recall_web,
    protocol: str,
    explicit_recall: bool,
    channel: int,
    channel_frame: str,
    virtual_clock: VirtualClock,
) -> None:
    """Group, then channel, then the Memory mode."""
    web, transport, entries, consumer = recall_web
    _ack_each(transport, 3)

    params = {"group": 12, "channel": channel}
    if explicit_recall:
        params["recall"] = True
    request_task = asyncio.create_task(
        _request(web, protocol, "set_memory_mode", params)
    )
    status, result = await _await_request(
        request_task, "the recall request to complete"
    )
    await await_until(
        lambda: consumer.done(), description="the recall consumer to finish"
    )
    await consumer

    assert status == (200 if protocol == "http" else None)
    assert result["ok"] is True
    assert result["result"] == {"group": 12, "channel": channel}
    assert [entry.command for entry in entries] == [SetMemoryMode(channel, 12)]
    assert [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets] == [
        bytes.fromhex("fefea4e008a00012fd"),
        bytes.fromhex(channel_frame),
        bytes.fromhex("fefea4e008fd"),
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize(
    ("recall_model", "addr", "channel", "frames"),
    [
        ("IC-7300", 0x94, 4, ["fefe94e0080004fd", "fefe94e008fd"]),
        (
            "IC-705",
            0xA4,
            0,
            ["fefea4e008a00000fd", "fefea4e0080000fd", "fefea4e008fd"],
        ),
        ("IC-7610", 0x98, 101, ["fefe98e0080101fd", "fefe98e008fd"]),
    ],
)
async def test_explicit_web_recall_defaults_to_first_group(
    recall_web, protocol: str, addr: int, channel: int, frames: list[str]
) -> None:
    web, transport, entries, consumer = recall_web
    _ack_each(transport, len(frames), addr)

    request_task = asyncio.create_task(
        _request(web, protocol, "set_memory_mode", {"channel": channel, "recall": True})
    )
    status, result = await _await_request(request_task, "the recall to complete")
    await consumer

    assert status == (200 if protocol == "http" else None)
    assert result["ok"] is True
    assert result["result"] == {"group": 0, "channel": channel}
    assert [entry.command for entry in entries] == [SetMemoryMode(channel, 0)]
    assert [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets] == [
        bytes.fromhex(frame) for frame in frames
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("recall_model", ["IC-7300"])
@pytest.mark.parametrize("params", [{"channel": 4}, {"channel": 4, "recall": False}])
async def test_ic7300_web_channel_only_select_sends_one_frame(
    recall_web, params: dict[str, object]
) -> None:
    web, transport, entries, consumer = recall_web

    request_task = asyncio.create_task(_request(web, "http", "set_memory_mode", params))
    status, result = await _await_request(
        request_task, "the channel select to complete"
    )
    await consumer

    assert status == 200
    assert result["ok"] is True
    assert result["result"] == {"channel": 4}
    assert [entry.command for entry in entries] == [SetMemoryMode(4)]
    assert [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets] == [
        bytes.fromhex("fefe94e0080004fd")
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize("recall_model", ["IC-7300"])
async def test_explicit_web_recall_surfaces_memory_mode_nak(
    recall_web, protocol: str
) -> None:
    web, transport, _entries, consumer = recall_web
    _ack_each(transport, 1, 0x94)
    transport.queue_response_on_send(2, _answer(_NAK, 0x94))

    request_task = asyncio.create_task(
        _request(web, protocol, "set_memory_mode", {"channel": 4, "recall": True})
    )
    status, result = await _await_request(request_task, "the recall refusal to arrive")
    with pytest.raises(CommandRejectedError, match="rejected memory recall 0/4"):
        await consumer

    assert status == (409 if protocol == "http" else None)
    assert result["ok"] is False
    assert result["error"] == "radio_nak"
    assert [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets] == [
        bytes.fromhex("fefe94e0080004fd"),
        bytes.fromhex("fefe94e008fd"),
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize("reply", [_CMD_ACK, _NAK])
@pytest.mark.parametrize(
    ("source", "target", "command_byte"),
    [("vfo", TuningSource.VFO, "07"), ("memory", TuningSource.MEMORY, "08")],
)
@pytest.mark.parametrize(
    ("recall_model", "addr"), [("IC-7300", 0x94), ("IC-705", 0xA4)]
)
async def test_web_tuning_source_switch_reports_radio_outcome(
    recall_web,
    protocol: str,
    reply: int,
    source: str,
    target: TuningSource,
    command_byte: str,
    addr: int,
) -> None:
    """{"source": "vfo"/"memory"} sends the bare CI-V 07/08 select (MOR-5759)."""
    web, transport, entries, consumer = recall_web
    transport.queue_response_on_send(1, _answer(reply, addr))
    request = asyncio.create_task(
        _request(web, protocol, "set_memory_mode", {"source": source})
    )
    status, result = await _await_request(request, "the tuning source response")
    if reply == _NAK:
        with pytest.raises(CommandRejectedError):
            await consumer
        assert status == (409 if protocol == "http" else None)
        assert result["ok"] is False
        assert result["error"] == "radio_nak"
    else:
        await consumer
        assert status == (200 if protocol == "http" else None)
        assert result["ok"] is True
        assert result["result"] == {"source": source}
    assert [entry.command for entry in entries] == [SetMemoryMode(target)]
    assert [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets] == [
        bytes.fromhex(f"fefe{addr:02x}e0{command_byte}fd")
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize("recall_model", ["X6100"])
async def test_web_tuning_source_switch_refuses_profile_without_data(
    recall_web, protocol: str
) -> None:
    web, transport, entries, _consumer = recall_web
    request = asyncio.create_task(
        _request(web, protocol, "set_memory_mode", {"source": "memory"})
    )
    status, result = await _await_request(request, "the unsupported source response")
    assert status == (409 if protocol == "http" else None)
    assert result["ok"] is False
    assert result["error"] == "unsupported_command"
    assert entries == []
    assert transport.sent_packets == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [{"source": True}, {"source": "unknown"}, {"source": "vfo", "channel": 4}],
)
async def test_tuning_source_rejects_invalid_parameters(params: dict) -> None:
    handler, queue = TestHandlerMemoryDispatch()._make_handler()
    with pytest.raises(ValueError, match="source"):
        await handler._enqueue_command("set_memory_mode", params, source="http")
    assert queue.drain() == []


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize("recall_model", ["IC-9700"])
async def test_explicit_web_recall_refuses_band_channel_profile(
    recall_web, protocol: str
) -> None:
    web, transport, entries, _consumer = recall_web

    request_task = asyncio.create_task(
        _request(web, protocol, "set_memory_mode", {"channel": 4, "recall": True})
    )
    status, result = await _await_request(request_task, "the recall refusal to arrive")

    assert status == (409 if protocol == "http" else None)
    assert result["ok"] is False
    assert result["error"] == "unsupported_command"
    assert entries == []
    assert web.command_queue.drain_entries() == []
    assert transport.sent_packets == []


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize("group", [-1, 100])
async def test_ic705_web_recall_rejects_group_without_channel_select(
    recall_web, protocol: str, group: int, virtual_clock: VirtualClock
) -> None:
    web, transport, entries, _consumer = recall_web

    request_task = asyncio.create_task(
        _request(web, protocol, "set_memory_mode", {"group": group, "channel": 4})
    )
    status, result = await _await_request(
        request_task, "the recall rejection to complete"
    )

    assert status == (400 if protocol == "http" else None)
    if protocol == "ws":
        assert result["ok"] is False
    assert result["error"] == (
        "invalid_request" if protocol == "http" else "command_failed"
    )
    assert result["message"] == f"group must be 0-99, got {group}"
    assert entries == []
    assert web.command_queue.drain_entries() == []
    assert transport.sent_packets == []


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"group": -0.5, "channel": 4}, "group"),
        ({"group": 0.5, "channel": 4}, "group"),
        ({"group": True, "channel": 4}, "group"),
        ({"group": False, "channel": 4}, "group"),
        ({"group": 0, "channel": 4.5}, "channel"),
        ({"group": 0, "channel": True}, "channel"),
        ({"group": 0, "channel": False}, "channel"),
        ({"group": "0.5", "channel": 4}, "group"),
        ({"group": 0, "channel": "4.5"}, "channel"),
    ],
)
async def test_ic705_web_recall_rejects_non_integer_addresses(
    recall_web,
    protocol: str,
    params: dict[str, object],
    field: str,
    virtual_clock: VirtualClock,
) -> None:
    web, transport, entries, _consumer = recall_web

    request_task = asyncio.create_task(
        _request(web, protocol, "set_memory_mode", params)
    )
    status, result = await _await_request(
        request_task, "the recall rejection to complete"
    )

    assert status == (400 if protocol == "http" else None)
    if protocol == "ws":
        assert result["ok"] is False
    assert result["error"] == (
        "invalid_request" if protocol == "http" else "command_failed"
    )
    assert result["message"] == f"{field} must be an integer, got {params[field]!r}"
    assert entries == []
    assert web.command_queue.drain_entries() == []
    assert transport.sent_packets == []


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize(
    ("group", "channel"), [(12.0, 4), (12, 4.0), ("12", 4), (12, "4")]
)
async def test_ic705_web_recall_keeps_integer_coercion(
    recall_web,
    protocol: str,
    group: int | float | str,
    channel: int | float | str,
    virtual_clock: VirtualClock,
) -> None:
    web, transport, entries, consumer = recall_web
    _ack_each(transport, 3)

    request_task = asyncio.create_task(
        _request(web, protocol, "set_memory_mode", {"group": group, "channel": channel})
    )
    status, result = await _await_request(
        request_task, "the recall request to complete"
    )
    await await_until(
        lambda: consumer.done(), description="the recall consumer to finish"
    )
    await consumer

    assert status == (200 if protocol == "http" else None)
    assert result["ok"] is True
    assert result["result"] == {"group": 12, "channel": 4}
    assert [entry.command for entry in entries] == [SetMemoryMode(4, 12)]
    assert [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets] == [
        bytes.fromhex("fefea4e008a00012fd"),
        bytes.fromhex("fefea4e0080004fd"),
        bytes.fromhex("fefea4e008fd"),
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_ic705_http_recall_stops_after_group_nak(
    recall_web, virtual_clock: VirtualClock
) -> None:
    web, transport, entries, consumer = recall_web
    transport.queue_response_on_send(1, _answer(_NAK))
    transport.queue_response_on_send(2, _answer(_CMD_ACK))

    request_task = asyncio.create_task(
        _request(web, "http", "set_memory_mode", {"group": 12, "channel": 4})
    )
    status, result = await _await_request(
        request_task, "the recall request to complete"
    )
    await await_until(
        lambda: consumer.done(), description="the recall consumer to finish"
    )
    with pytest.raises(CommandRejectedError, match="rejected memory recall 12/4"):
        await consumer

    # MOR-4219: the radio's refusal reaches the client as ``radio_nak``.
    assert status == 409
    assert result["ok"] is False
    assert result["error"] == "radio_nak"
    assert result["message"] == "Radio rejected memory recall 12/4"
    assert [entry.command for entry in entries] == [SetMemoryMode(4, 12)]
    assert [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets] == [
        bytes.fromhex("fefea4e008a00012fd")
    ]


class TestRecallThroughTheControlHandler:
    def _handler(self, model: str):
        handler, queue = TestHandlerMemoryDispatch()._make_handler()
        handler._radio.profile = get_radio_profile(model)
        return handler, queue

    @pytest.mark.asyncio
    async def test_ic705_recall_is_queued_with_its_group(self) -> None:
        handler, queue = self._handler("IC-705")
        result = await handler._enqueue_command(
            "set_memory_mode", {"group": 3, "channel": 0}
        )
        assert result == {"group": 3, "channel": 0}
        assert queue.drain() == [SetMemoryMode(0, 3)]

    @pytest.mark.asyncio
    async def test_explicit_ft991a_recall_is_unsupported(self) -> None:
        handler, queue = self._handler("FT-991A")
        with pytest.raises(CommandUnsupportedError, match="does not support recall"):
            await handler._enqueue_command(
                "set_memory_mode", {"channel": 4, "recall": True}
            )
        assert queue.drain() == []

    @pytest.mark.asyncio
    async def test_explicit_recall_uses_the_profiles_first_group(self) -> None:
        handler, queue = self._handler("IC-705")
        profile = handler._radio.profile
        handler._radio.profile = replace(
            profile, memory=replace(profile.memory, first_group=3)
        )
        assert await handler._enqueue_command(
            "set_memory_mode", {"channel": 4, "recall": True}, source="http"
        ) == {"group": 3, "channel": 4}
        assert queue.drain() == [SetMemoryMode(4, 3)]

    @pytest.mark.asyncio
    async def test_websocket_can_dispatch_while_recall_waits_for_ack(self) -> None:
        handler, queue = self._handler("IC-7300")
        handler._clock = lambda: 1.0
        recall = {
            "id": "recall",
            "name": "set_memory_mode",
            "params": {"channel": 4, "recall": True},
        }
        store_select = {
            "id": "store-select",
            "name": "set_memory_mode",
            "params": {"channel": 5},
        }
        try:
            await asyncio.wait_for(handler._handle_command(recall), timeout=2)
            handler._ws.send_text.assert_not_awaited()
            entry = queue.take_entry()
            assert entry is not None
            assert entry.command == SetMemoryMode(4, 0)
            assert entry.future is not None
            assert not entry.future.done()

            await handler._handle_command(store_select)
            assert queue.drain() == [SetMemoryMode(5)]
            handler._ws.send_text.assert_awaited_once()
            entry.future.set_result(None)
            await asyncio.gather(*handler._recall_response_tasks)
            assert handler._ws.send_text.await_count == 2
        finally:
            tasks = tuple(handler._recall_response_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("recall", [1, "true", None])
    async def test_explicit_recall_refuses_non_boolean(self, recall: object) -> None:
        handler, queue = self._handler("IC-7300")
        with pytest.raises(ValueError, match="recall must be a boolean"):
            await handler._enqueue_command(
                "set_memory_mode", {"channel": 4, "recall": recall}
            )
        assert queue.drain() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "params",
        [
            {"group": 100, "channel": 1},
            {"group": 0, "channel": 100},
        ],
    )
    async def test_ic705_recall_rejects_a_bad_slot(self, params: dict) -> None:
        handler, queue = self._handler("IC-705")
        with pytest.raises(ValueError):
            await handler._enqueue_command("set_memory_mode", params)
        assert queue.drain() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("model", ["IC-705", "IC-9700", "IC-7610"])
    async def test_the_channel_only_form_is_unchanged(self, model: str) -> None:
        """The store flow sends ``set_memory_mode(channel)`` then ``memory_write``."""
        handler, queue = self._handler(model)
        assert await handler._enqueue_command("set_memory_mode", {"channel": 5}) == {
            "channel": 5
        }
        assert queue.drain() == [SetMemoryMode(5)]

    @pytest.mark.asyncio
    async def test_a_channel_addressed_profile_recalls_in_its_one_group(self) -> None:
        handler, queue = self._handler("IC-7610")
        assert await handler._enqueue_command("set_memory_mode", {"channel": 5}) == {
            "channel": 5
        }
        assert queue.drain() == [SetMemoryMode(5)]
        # MOR-4219: ic7610.toml declares recall; its only group is 0.
        assert await handler._enqueue_command(
            "set_memory_mode", {"group": 0, "channel": 5}
        ) == {"group": 0, "channel": 5}
        assert queue.drain() == [SetMemoryMode(5, 0)]
        with pytest.raises(ValueError, match="group must be 0-0, got 1"):
            await handler._enqueue_command(
                "set_memory_mode", {"group": 1, "channel": 5}
            )
        assert queue.drain() == []
        # The band-addressed IC-9700 still has no recall.
        handler, _ = self._handler("IC-9700")
        with pytest.raises(ValueError, match="does not support recall"):
            await handler._enqueue_command(
                "set_memory_mode", {"group": 1, "channel": 5}
            )


# ---------------------------------------------------------------------------
# MOR-5759 A2: the VFO/memory tuning state (source, channel, channel name).
#
# The reply shapes are the real radios': the FTX-1 answers per the profile's
# get_if_status / select_memory_channel / get_memory_tag templates (bench
# 2026-12-15: P7=1 in memory mode, VM0; then answers VM011;), the Icom
# fakes answer the CI-V ACK the real radio sends. All payloads are built
# through the real public-state serialization and schema-validated.
# ---------------------------------------------------------------------------

# IF; answer layout (profile get_if_status): chan(5) freq(9) sign offset(4)
# rx tx mode P7 tone "00" shift. P7=1 memory, P7=0 VFO, P7=2 unknown here.
_IF_MEMORY = "IF00025146940000+000000412000"
_IF_VFO = "IF00025146940000+000000402000"
_IF_UNKNOWN_P7 = "IF00025146940000+000000422000"
_MT_25 = "MT00025TEST RPT    "

_TUNING_SOURCE_PATH = FieldPath.global_("vfo", "tuning_source")
_MEMORY_CHANNEL_PATH = FieldPath.global_("vfo", "memory_channel")
_MEMORY_CHANNEL_NAME_PATH = FieldPath.global_("vfo", "memory_channel_name")


def _tuning_public_state(
    radio: IcomRadio | YaesuCatRadio,
    store: StateStore,
    *,
    receiver_count: int,
) -> dict[str, object]:
    """The real public-state serialization of one store for one radio."""
    acquisition = radio.profile.state_acquisition
    assert acquisition is not None
    blocked: dict[FieldPath, str | None] = {}
    availability, declared = snapshot_field_status_inputs(
        acquisition, store.snapshot(), mode_blocked_fields=blocked
    )
    payload = build_public_state_payload_from_snapshot(
        store.snapshot(),
        radio=radio,
        receiver_count=receiver_count,
        availability=availability,
        declared=declared,
        mode_blocked_fields=blocked,
    )
    ServerStatePublic.model_validate(payload)
    return payload


def _mt_query_count(radio: YaesuCatRadio) -> int:
    return sum(
        1
        for call in radio._transport.query.await_args_list
        if str(call.args[0]).startswith("MT")
    )


@pytest.mark.asyncio
async def test_ftx1_memory_mode_reads_source_channel_and_tag() -> None:
    radio = _ftx1_answers_radio(
        {"IF;": _IF_MEMORY, "MC0;": "MC000025", "MT00025;": _MT_25}
    )

    reading = await radio.read_tuning_state()

    assert reading.tuning_source == "memory"
    assert reading.memory_channel == 25
    assert reading.memory_channel_name == "TEST RPT"


@pytest.mark.asyncio
async def test_ftx1_vfo_mode_reports_no_channel_and_never_asks_mc() -> None:
    radio = _ftx1_answers_radio({"IF;": _IF_VFO})

    reading = await radio.read_tuning_state()

    assert reading.tuning_source == "vfo"
    assert reading.memory_channel is None
    assert reading.memory_channel_name is None
    queried = [str(call.args[0]) for call in radio._transport.query.await_args_list]
    assert queried == ["IF;"]


@pytest.mark.asyncio
async def test_ftx1_unknown_if_p7_is_unknown_not_guessed() -> None:
    radio = _ftx1_answers_radio({"IF;": _IF_UNKNOWN_P7})

    reading = await radio.read_tuning_state()

    assert reading.tuning_source is None
    assert reading.memory_channel is None
    assert reading.memory_channel_name is None
    queried = [str(call.args[0]) for call in radio._transport.query.await_args_list]
    assert queried == ["IF;"]


@pytest.mark.asyncio
async def test_ftx1_rejected_tag_keeps_the_number_only() -> None:
    # No MT00025; answer: the radio rejects the tag read with ``?;``.
    radio = _ftx1_answers_radio({"IF;": _IF_MEMORY, "MC0;": "MC000025"})

    reading = await radio.read_tuning_state()

    assert reading.tuning_source == "memory"
    assert reading.memory_channel == 25
    assert reading.memory_channel_name is None
    # The rejection is cached: the same channel is not re-asked every poll.
    await radio.read_tuning_state()
    assert _mt_query_count(radio) == 1


@pytest.mark.asyncio
async def test_ftx1_tag_is_re_read_only_when_the_channel_changes() -> None:
    # The fake answers from this dict, so a front-panel channel change is a
    # dict update here.
    answers = {
        "IF;": _IF_MEMORY,
        "MC0;": "MC000025",
        "MT00025;": _MT_25,
        "MT00007;": "MT00007CLUB       ",
    }
    radio = _ftx1_answers_radio(answers)

    await radio.read_tuning_state()
    await radio.read_tuning_state()
    assert _mt_query_count(radio) == 1

    answers["MC0;"] = "MC000007"
    reading = await radio.read_tuning_state()

    assert reading.memory_channel == 7
    assert reading.memory_channel_name == "CLUB"
    assert _mt_query_count(radio) == 2


@pytest.mark.asyncio
async def test_ftx1_tuning_state_poll_reaches_the_public_state() -> None:
    """The slow-lane poll feeds the store; the payload carries all three facts.

    A front-panel switch to VFO between polls shows up in the very next
    cycle, with the channel facts cleared — the state never keeps a stale
    memory claim the radio no longer holds.
    """
    answers = {"IF;": _IF_MEMORY, "MC0;": "MC000025", "MT00025;": _MT_25}
    radio = _ftx1_answers_radio(answers)
    adapter = YaesuObservationAdapter.from_radio(radio, clock=lambda: 123.456)
    store = StateStore()

    for observation in await adapter.poll_slow_controls():
        store.apply(observation)

    snapshot = store.snapshot()
    assert snapshot.field(_TUNING_SOURCE_PATH).value == "memory"
    assert snapshot.field(_MEMORY_CHANNEL_PATH).value == 25
    assert snapshot.field(_MEMORY_CHANNEL_NAME_PATH).value == "TEST RPT"

    payload = _tuning_public_state(radio, store, receiver_count=2)
    assert payload["tuningSource"] == "memory"
    assert payload["memoryChannel"] == 25
    assert payload["memoryChannelName"] == "TEST RPT"
    assert payload["fieldStatus"]["tuningSource"]["observed"] is True
    assert (
        payload["fieldStatus"]["tuningSource"]["source"]["source"]
        == "yaesu_poll_response"
    )

    # Front-panel change to VFO: the next poll reports it, channel cleared.
    answers["IF;"] = _IF_VFO
    for observation in await adapter.poll_slow_controls():
        store.apply(observation)

    payload = _tuning_public_state(radio, store, receiver_count=2)
    assert payload["tuningSource"] == "vfo"
    assert payload["memoryChannel"] is None
    assert payload["memoryChannelName"] is None


def _select_tuning_source_models() -> list[str]:
    """Every rig-file profile whose radio reports
    ``supports_command("select_tuning_source")`` — discovered from the rig
    files, never a hand-written list (MOR-5759 A2)."""
    from rigplane.rig_loader import discover_rigs

    rigs_dir = Path(__file__).resolve().parents[1] / "rigs"
    models: list[str] = []
    for rig in discover_rigs(rigs_dir).values():
        radio = IcomRadio("192.168.1.100", profile=rig.to_profile())
        if radio.supports_command("select_tuning_source"):
            models.append(radio.model)
    return sorted(models)


_SELECT_TUNING_SOURCE_MODELS = _select_tuning_source_models()

_LAST_COMMANDED_SOURCE_PATH = FieldPath.global_("vfo", "last_commanded_source")
_LAST_RECALLED_CHANNEL_PATH = FieldPath.global_("vfo", "last_recalled_channel")


def _field_value(snapshot: StateSnapshot, path: FieldPath) -> object:
    """The store value of ``path``, or None when never observed (unknown).

    A radio-reported field no producer publishes is ABSENT from the store —
    that absence is the honest unknown this asserts.
    """
    return next((field.value for field in snapshot.fields if field.path == path), None)


def _receiver_count(radio: IcomRadio) -> int:
    return 2 if "dual_rx" in radio.capabilities else 1


@pytest.mark.asyncio
@pytest.mark.parametrize("model", _SELECT_TUNING_SOURCE_MODELS)
async def test_commanded_tuning_state_behaves_the_same_on_every_profile(
    model: str,
) -> None:
    """One mechanism on EVERY select_tuning_source profile (MOR-5759 A2).

    CI-V 07/08 are select-only, so the radio-reported triple
    (``tuning_source`` / ``memory_channel`` / ``memory_channel_name``) stays
    unknown (None) no matter what we command; our own ACKed select/recall
    lands only in the clearly separate ``last_commanded_source`` /
    ``last_recalled_channel`` leaves. A VFO or bare memory select clears the
    recalled channel.
    """
    transport = MockTransport()
    radio = _radio(model, transport)
    receivers = _receiver_count(radio)
    try:
        before = _tuning_public_state(
            radio, radio._state_store, receiver_count=receivers
        )
        assert before["tuningSource"] is None
        assert before["memoryChannel"] is None
        assert before["memoryChannelName"] is None
        assert before["lastCommandedSource"] is None
        assert before["lastRecalledChannel"] is None

        # One memory select, one VFO select, up to three recall frames.
        _ack_each(transport, 5, radio._radio_addr)
        await radio.select_tuning_source(TuningSource.MEMORY)
    finally:
        radio._connected = False

    snapshot = radio._state_store.snapshot()
    source = snapshot.field(_LAST_COMMANDED_SOURCE_PATH)
    assert source.value == "memory"
    assert source.source.source == "command_response"
    # A bare select carries no channel: unknown, never the last recall's.
    assert snapshot.field(_LAST_RECALLED_CHANNEL_PATH).value is None
    # The radio never reported its own mode: the real fields stay unknown
    # (absent from the store).
    assert _field_value(snapshot, _TUNING_SOURCE_PATH) is None
    assert _field_value(snapshot, _MEMORY_CHANNEL_PATH) is None
    assert _field_value(snapshot, _MEMORY_CHANNEL_NAME_PATH) is None

    payload = _tuning_public_state(radio, radio._state_store, receiver_count=receivers)
    assert payload["lastCommandedSource"] == "memory"
    assert payload["lastRecalledChannel"] is None
    assert payload["tuningSource"] is None
    assert payload["memoryChannel"] is None
    assert payload["memoryChannelName"] is None
    assert payload["fieldStatus"]["lastCommandedSource"]["observed"] is True
    assert (
        payload["fieldStatus"]["lastCommandedSource"]["source"]["source"]
        == "command_response"
    )

    memory = radio.profile.memory
    if memory is None or not memory.recall:
        return

    try:
        radio._connected = True
        await radio.set_memory_mode(4, group=memory.first_group)
    finally:
        radio._connected = False

    # The ACKed recall is retained as OUR last command — the radio's own
    # reported triple never moves (never even enters the store).
    snapshot = radio._state_store.snapshot()
    assert snapshot.field(_LAST_COMMANDED_SOURCE_PATH).value == "memory"
    assert snapshot.field(_LAST_RECALLED_CHANNEL_PATH).value == 4
    assert _field_value(snapshot, _TUNING_SOURCE_PATH) is None
    assert _field_value(snapshot, _MEMORY_CHANNEL_PATH) is None
    assert _field_value(snapshot, _MEMORY_CHANNEL_NAME_PATH) is None

    payload = _tuning_public_state(radio, radio._state_store, receiver_count=receivers)
    assert payload["lastCommandedSource"] == "memory"
    assert payload["lastRecalledChannel"] == 4
    assert payload["tuningSource"] is None
    assert payload["memoryChannel"] is None
    assert payload["memoryChannelName"] is None

    try:
        radio._connected = True
        await radio.select_tuning_source(TuningSource.VFO)
    finally:
        radio._connected = False

    # The VFO select clears the recalled channel.
    snapshot = radio._state_store.snapshot()
    assert snapshot.field(_LAST_COMMANDED_SOURCE_PATH).value == "vfo"
    assert snapshot.field(_LAST_RECALLED_CHANNEL_PATH).value is None


@pytest.mark.asyncio
async def test_ic705_recall_remembers_the_commanded_channel() -> None:
    transport = MockTransport()
    _ack_each(transport, 3)
    radio = _radio("IC-705", transport)
    try:
        await radio.set_memory_mode(4, group=12)
    finally:
        radio._connected = False

    snapshot = radio._state_store.snapshot()
    # Only OUR command is retained: CI-V has no documented read of the
    # VFO/memory state, so the radio-reported triple stays unknown (absent).
    assert snapshot.field(_LAST_COMMANDED_SOURCE_PATH).value == "memory"
    assert snapshot.field(_LAST_RECALLED_CHANNEL_PATH).value == 4
    assert _field_value(snapshot, _TUNING_SOURCE_PATH) is None
    assert _field_value(snapshot, _MEMORY_CHANNEL_PATH) is None
    assert _field_value(snapshot, _MEMORY_CHANNEL_NAME_PATH) is None

    payload = _tuning_public_state(radio, radio._state_store, receiver_count=1)
    assert payload["lastCommandedSource"] == "memory"
    assert payload["lastRecalledChannel"] == 4
    assert payload["tuningSource"] is None
    assert payload["memoryChannel"] is None
    assert payload["memoryChannelName"] is None


@pytest.mark.asyncio
async def test_icom_vfo_select_clears_the_memory_claim() -> None:
    transport = MockTransport()
    # IC-7300 (CI-V addr 0x94, channel addressing): the recall sends the
    # channel set + the bare 08 mode select, the VFO select one more 07.
    _ack_each(transport, 3, 0x94)
    radio = _radio("IC-7300", transport)
    try:
        await radio.set_memory_mode(5, group=0)
        await radio.select_tuning_source(TuningSource.VFO)
    finally:
        radio._connected = False

    payload = _tuning_public_state(radio, radio._state_store, receiver_count=1)
    assert payload["lastCommandedSource"] == "vfo"
    assert payload["lastRecalledChannel"] is None
    assert payload["tuningSource"] is None
    assert payload["memoryChannel"] is None
    assert payload["memoryChannelName"] is None


_COMMAND_TUNING_PATHS = frozenset(
    str(path) for path in (_LAST_COMMANDED_SOURCE_PATH, _LAST_RECALLED_CHANNEL_PATH)
)


def _commanded_tuning_pair(radio: IcomRadio) -> tuple[object, object]:
    """The two commanded leaves as the store holds them right now."""
    snapshot = radio._state_store.snapshot()
    return (
        _field_value(snapshot, _LAST_COMMANDED_SOURCE_PATH),
        _field_value(snapshot, _LAST_RECALLED_CHANNEL_PATH),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "addr"), [("IC-7300", 0x94), ("IC-705", 0xA4)])
async def test_commanded_tuning_state_reaches_listeners_as_one_change(
    model: str, addr: int
) -> None:
    """A listener never sees the new source next to the old channel.

    ``_publish_commanded_tuning_state`` writes two leaves of one fact. The
    store is read on every ``state_store_changed`` notification during a
    recall, a bare memory select and a VFO select: each reading is the whole
    pair as it was before the command or the whole pair as it is after it,
    and exactly one notification, naming both paths, follows each command.
    """
    transport = MockTransport()
    _ack_each(transport, 5, addr)
    radio = _radio(model, transport)
    memory = radio.profile.memory
    assert memory is not None and memory.recall
    seen: list[tuple[object, object]] = []
    tuning_notifications: list[list[str]] = []

    def on_state_change(event: str, data: dict[str, object]) -> None:
        if event != "state_store_changed":
            return
        seen.append(_commanded_tuning_pair(radio))
        paths = [str(path) for path in data.get("paths", ())]
        if _COMMAND_TUNING_PATHS.intersection(paths):
            tuning_notifications.append(paths)

    radio.set_state_change_callback(on_state_change)
    steps = (
        (
            "a recall",
            ("memory", 4),
            lambda: radio.set_memory_mode(4, group=memory.first_group),
        ),
        (
            "a bare memory select",
            ("memory", None),
            lambda: radio.select_tuning_source(TuningSource.MEMORY),
        ),
        (
            "a VFO select",
            ("vfo", None),
            lambda: radio.select_tuning_source(TuningSource.VFO),
        ),
    )
    try:
        for command, after, run in steps:
            before = _commanded_tuning_pair(radio)
            seen.clear()
            tuning_notifications.clear()
            await run()
            assert seen and set(seen) <= {before, after}, (command, seen)
            assert seen[-1] == after, command
            assert tuning_notifications == [sorted(_COMMAND_TUNING_PATHS)], command
            # One timestamp and one provider generation for both leaves.
            snapshot = radio._state_store.snapshot()
            source = snapshot.field(_LAST_COMMANDED_SOURCE_PATH)
            recalled = snapshot.field(_LAST_RECALLED_CHANNEL_PATH)
            assert source.last_observed_monotonic == recalled.last_observed_monotonic
            assert source.provider_generation == recalled.provider_generation
    finally:
        radio._connected = False
