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
import json
import os
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypeVar
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from _helpers import CIV_HEADER_SIZE, wrap_civ_in_udp
from rigplane.backends.yaesu_cat.observations import YaesuObservationAdapter
from rigplane.backends.yaesu_cat.poller import YaesuCatPoller
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.commands import CONTROLLER_ADDR, _CMD_ACK, parse_civ_frame
from rigplane.commands._frame import build_civ_frame
from rigplane.core._bounded_queue import BoundedQueue
from rigplane.core.command_dispatch import CommandUnsupportedError
from rigplane.core.exceptions import CommandError, CommandRejectedError, ConnectionError
from rigplane.core.exceptions import TimeoutError as RigplaneTimeoutError
from rigplane.core.radio_protocol import TuningSource
from rigplane.core.state_store import FreshnessClock, StateSnapshot, StateStore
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
from rigplane.testing.timing import (
    ManualClock,
    VirtualClock,
    await_until,
    await_until_released,
)
from rigplane.types import CivFrame
from rigplane.web import server as server_module
from rigplane.web._delta_encoder import apply_delta
from rigplane.web.radio_poller import RadioPoller, SetMemoryMode
from rigplane.web.runtime_helpers import (
    build_public_state_payload_from_snapshot,
    projected_tuning_source_tag,
    snapshot_field_status_inputs,
)
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.state_schema import (
    FieldStatusPublic,
    ServerStatePublic,
    StateUpdateEnvelope,
)
from rigplane_testkit.sim.model.yaesu_cat import YaesuCatModel, build_ftx1_engine
from rigplane_testkit.sim.profiles import load_sim_profile
from support.command_consumer import run_command_consumer
from test_cw_text_capability import _Writer, _production_radio
from test_ftx1_memory_read import _radio as _ftx1_answers_radio
from test_ftx1_memory_read import _serial_radio
from test_memory_commands import TestHandlerMemoryDispatch
from test_radio import MockTransport
from test_web_server import _read_http_response, _ws_connect, _ws_recv_frame
from test_web_split_writes import _request
from test_yaesu_cat_transport import FakeStreamReader, FakeStreamWriter

_NAK = 0xFA
_REPO = Path(__file__).parents[1]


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
@pytest.mark.parametrize("operation", ["recall", "write"])
@pytest.mark.parametrize("after_ack", [1, 2], ids=["group-select", "channel-select"])
async def test_memory_operation_stops_sending_after_provider_changes(
    monkeypatch: pytest.MonkeyPatch, operation: str, after_ack: int
) -> None:
    radio = _radio("IC-705", MockTransport())
    sent: list[bytes] = []

    async def acknowledge(frame: bytes, **_: object) -> CivFrame:
        sent.append(frame)
        if len(sent) == after_ack:
            radio.state_store.begin_provider_generation()
        return CivFrame(CONTROLLER_ADDR, 0xA4, _CMD_ACK, None, b"", 0x00)

    monkeypatch.setattr(radio, "_send_civ_expect", acknowledge)
    try:
        with pytest.raises(
            ConnectionError, match=f"Connection changed during memory {operation}"
        ):
            if operation == "recall":
                await radio.set_memory_mode(4, group=12)
            else:
                await radio.memory_write(4, group=12)
    finally:
        radio._connected = False

    assert [frame[4:-1].hex() for frame in sent] == ["08a00012", "080004"][:after_ack]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "addr", "recalled_group", "target_group"),
    # Both Store with select + 09: neither record can be built from fresh reads
    # (MOR-6402). IC-7300 writes the record itself, test_memory_record_store.py.
    [("IC-705", 0xA4, 12, 3), ("IC-7610", 0x98, 0, None)],
)
@pytest.mark.parametrize(
    "scenario",
    [
        "restored",
        "no recall",
        "returned to VFO",
        "reconnected",
        "restore refused",
        "restore last frame refused",
        "restore timeout",
        "select refused",
    ],
)
async def test_addressed_store_refusal(
    model: str, addr: int, recalled_group: int, target_group: int | None, scenario: str
) -> None:
    transport = MockTransport()
    radio = _radio(model, transport)
    recalled = (["08a00012"] if target_group is not None else []) + ["080004"]
    target = (["08a00003"] if target_group is not None else []) + ["080009"]
    prefix = [] if scenario == "no recall" else [*recalled, "08"]
    if scenario == "returned to VFO":
        prefix.append("07")
    sent = prefix + (target[:1] if scenario == "select refused" else [*target, "09"])
    refused = {len(sent)}
    silent: set[int] = set()
    if scenario == "restored":
        sent.extend(recalled)
    elif scenario == "restore refused":
        sent.extend(recalled[:1])
        refused.add(len(sent))
    elif scenario == "restore last frame refused":
        sent.extend(recalled)
        refused.add(len(sent))
    elif scenario == "restore timeout":
        sent.extend(recalled[:1])
        silent.add(len(sent))
    elif scenario == "select refused":
        sent.extend([*target, "09"])
        refused.add(len(sent))
        sent.extend(recalled)

    for index in range(1, len(sent) + 1):
        if index in silent:
            continue
        transport.queue_response_on_send(
            index, _answer(_NAK if index in refused else _CMD_ACK, addr)
        )
    try:
        if prefix:
            await radio.set_memory_mode(4, group=recalled_group)
            # Something changed at the radio: RigPlane no longer claims memory
            # mode, so the Store is tried and the radio may still refuse it.
            radio._forget_commanded_tuning_state()
        if scenario == "returned to VFO":
            await radio.select_tuning_source(TuningSource.VFO)
        if scenario == "reconnected":
            radio.state_store.begin_provider_generation()
        with pytest.raises(CommandRejectedError) as error:
            await radio.memory_write(9, group=target_group)
        if scenario == "select refused":
            assert type(error.value) is CommandRejectedError
            with pytest.raises(CommandRejectedError) as error:
                await radio.memory_write(9, group=target_group)
    finally:
        radio._connected = False

    assert [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets] == [
        bytes.fromhex(f"fefe{addr:02x}e0{payload}fd") for payload in sent
    ]
    if scenario in ("restored", "select refused"):
        expected = "memory_store_refused_restored"
    elif scenario == "restore timeout":
        # The restore frame got no answer, so the position is unknown.
        expected = "memory_store_refused"
    elif scenario == "restore last frame refused" and target_group is not None:
        # The group frame was ACKed before the channel NAK: the radio sits
        # between the two selects (old group, target channel number).
        expected = "memory_store_refused"
    else:
        # No restore frame reached the radio, or the first restore frame
        # was NAKed: the radio is certainly still on the target slot.
        expected = "memory_store_refused_left_on_target"
    assert getattr(error.value, "reason_code", None) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "addr", "group"), [("IC-705", 0xA4, 12), ("IC-7610", 0x98, 0)]
)
async def test_select_and_write_store_is_refused_in_a_commanded_memory(
    model: str, addr: int, group: int
) -> None:
    """The radio would keep an occupied channel's old content and answer ok."""
    transport = MockTransport()
    _ack_each(transport, 12, addr)  # a radio that would accept every frame
    radio = _radio(model, transport)
    try:
        await radio.set_memory_mode(4, group=group)
        before = len(transport.sent_packets)
        with pytest.raises(CommandRejectedError) as error:
            await radio.memory_write(9, group=group)
        assert len(transport.sent_packets) == before
        assert getattr(error.value, "reason_code") == "memory_store_refused_restored"
        assert _commanded_tuning_pair(radio) == ("memory", 4)

        await radio.select_tuning_source(TuningSource.VFO)
        await radio.memory_write(9, group=group)
        assert transport.sent_packets[-1][CIV_HEADER_SIZE:][4:-1] == b"\x09"
    finally:
        radio._connected = False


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


# What an FTX-1 recall from the VFO reads first (MOR-6430): the VFO/memory
# flag, then the settings a return puts back.
_VFO_ANSWERS = {
    b"IF;": b"IF00025146940000+000000402000;",
    b"FA;": b"FA146940000;",
    b"MD0;": b"MD04;",
    b"CT0;": b"CT00;",
    b"CN00;": b"CN00012;",
    b"OS0;": b"OS00;",
}
_VFO_READS = list(_VFO_ANSWERS)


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
        elif data in _VFO_ANSWERS:
            monkeypatch.setattr(
                radio._transport, "_reader", FakeStreamReader([_VFO_ANSWERS[data]])
            )

    monkeypatch.setattr(wire, "write", write_with_reply)
    return radio, wire


@asynccontextmanager
async def _ftx1_web_stack(
    radio: YaesuCatRadio,
    *,
    observation_callback: Callable[[Sequence[Observation]], None] | None = None,
    count: int | None = 1,
    suppress: tuple[type[BaseException], ...] = (),
    executed: asyncio.Event | None = None,
):
    """A real WebServer over the radio's CAT wire, mirroring ``recall_web``.

    The queued command runs through the production queue consumer path —
    ``execute_command_queue_entry`` around the real Yaesu dispatcher — so an
    HTTP/WS ``set_memory_mode`` is exercised end to end down to the wire.
    With ``observation_callback`` the poller is the one the radio builds for
    that callback, as ``web_startup`` builds it.
    """
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    if observation_callback is None:
        poller = YaesuCatPoller(radio, command_queue=web.command_queue)
    else:
        poller = radio.create_observation_poller(
            callback=observation_callback, command_queue=web.command_queue
        )

    async def execute(entry: CommandQueueEntry) -> None:
        await execute_command_queue_entry(
            entry, lambda claimed: poller._execute_command(claimed.command)
        )

    web._server = await asyncio.start_server(web._accept_client, "127.0.0.1", 0)
    entries = []
    consumer = asyncio.create_task(
        run_command_consumer(
            web.command_queue,
            execute,
            entries=entries,
            count=count,
            suppress=suppress,
            executed=executed,
        )
    )
    try:
        yield web, entries, consumer, poller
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


@asynccontextmanager
async def _ftx1_web_peer(radio: YaesuCatRadio):
    async with _ftx1_web_stack(radio) as (web, entries, consumer, _poller):
        yield web, entries, consumer


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize(
    ("source", "reply", "target", "written"),
    [
        # VFO: VM000; then the VM0; readback confirms VM000;. IF; first asks
        # whether a memory is being left at all (MOR-6430).
        ("vfo", b"VM000;", TuningSource.VFO, [b"IF;", b"VM000;", b"VM0;"]),
        # Memory (MOR-5759, real FTX-1 2026-12-15): VM011; is rejected by
        # the radio, so memory mode is entered by re-selecting the radio's
        # current memory channel — MC0; read, MC write, VM0; confirm.
        (
            "memory",
            b"VM011;",
            TuningSource.MEMORY,
            [*_VFO_READS, b"MC0;", b"MC000025;", b"VM0;"],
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
    assert wire.written == [*_VFO_READS, b"MC000025;", b"VM0;"]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
async def test_ftx1_web_channel_and_group_recalls_the_channel_the_arrows_send(
    protocol: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOR-5860: the arrows send ``{channel, group}`` with the profile's first group.

    ``docs/api/web.md`` documents that form as the recall the capabilities'
    ``memory.recall`` announces; the radio ends up on the channel the wire
    asked for, and the channel that is read back next is the state the
    arrows step from.
    """
    radio, wire = _ftx1_mode_readback(b"VM011;", monkeypatch)
    async with _ftx1_web_peer(radio) as (web, entries, consumer):
        request_task = asyncio.create_task(
            _request(web, protocol, "set_memory_mode", {"channel": 25, "group": 0})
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
    assert wire.written == [*_VFO_READS, b"MC000025;", b"VM0;"]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize(
    ("params", "written"),
    [
        # The channel write is refused: the mode switch never runs.
        ({"channel": 25, "recall": True}, [b"IF;", b"MC000025;"]),
        # The VFO write itself is refused.
        ({"source": "vfo"}, [b"IF;", b"VM000;"]),
        # The current-channel read is refused: no MC write follows.
        ({"source": "memory"}, [b"IF;", b"MC0;"]),
    ],
)
async def test_ftx1_web_rejected_switch_reports_radio_nak(
    params: dict[str, object], written: list[bytes], protocol: str
) -> None:
    radio, wire = _serial_radio([b"?;"] * len(written))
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
    radio, wire = _serial_radio([b"?;"] * 2)
    with pytest.raises(CommandRejectedError):
        await radio.select_tuning_source(TuningSource.VFO)
    assert wire.written == [b"IF;", b"VM000;"]


@pytest.mark.asyncio
async def test_ftx1_memory_switch_reports_a_rejected_channel_read() -> None:
    """A ``?;`` to the MC0; read is a refusal, not a silent success."""
    radio, wire = _serial_radio([b"?;"] * 2)
    with pytest.raises(CommandRejectedError):
        await radio.select_tuning_source(TuningSource.MEMORY)
    assert wire.written == [b"IF;", b"MC0;"]


@pytest.mark.asyncio
async def test_ftx1_switch_refuses_a_different_readback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radio, wire = _ftx1_mode_readback(b"VM010;", monkeypatch)
    with pytest.raises(CommandError, match="did not confirm"):
        await radio.select_tuning_source(TuningSource.MEMORY)
    assert wire.written == [*_VFO_READS, b"MC0;", b"MC000025;", b"VM0;"]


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


@asynccontextmanager
async def _recall_web_stack(
    model: str,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    *,
    count: int | None,
    suppress: tuple[type[BaseException], ...] = (),
    executed: asyncio.Event | None = None,
):
    # ``IcomRadio.radio_ready`` subtracts ``_last_civ_data_received`` from the
    # radio module's own ``time.monotonic``: scope that module to the shared
    # virtual clock so the seed below and the reader share one time domain no
    # matter how much real time passes before the first client connects (the
    # 5 s idle window would otherwise flip a slow setup to not-ready, and the
    # control handler's 0.1 s readiness polls could never elapse).
    virtual_clock.scope_to(monkeypatch, radio_module)
    transport = MockTransport()
    radio = _radio(model, transport)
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
            web.command_queue,
            poller._execute_queued_entry,
            entries=entries,
            count=count,
            suppress=suppress,
            executed=executed,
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


@pytest.fixture
async def recall_web(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, recall_model: str
):
    async with _recall_web_stack(recall_model, virtual_clock, monkeypatch, count=1) as (
        web,
        transport,
        entries,
        consumer,
    ):
        yield web, transport, entries, consumer


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize("recall_model", ["IC-7610"])
async def test_addressed_store_nak_reaches_web_client(
    recall_web, protocol: str
) -> None:
    web, transport, _entries, consumer = recall_web
    _ack_each(transport, 1, 0x98)
    transport.queue_response_on_send(2, _answer(_NAK, 0x98))

    request_task = asyncio.create_task(
        _request(web, protocol, "memory_write", {"channel": 9})
    )
    status, result = await _await_request(request_task, "the Store refusal to arrive")
    with pytest.raises(CommandRejectedError, match="rejected memory write"):
        await consumer

    assert status == (409 if protocol == "http" else None)
    assert result["ok"] is False
    assert result["error"] == "memory_store_refused_left_on_target"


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
@pytest.mark.parametrize(
    ("model", "addr", "group", "frame_count"),
    [("IC-705", 0xA4, 12, 3), ("IC-7300", 0x94, 0, 2), ("IC-7610", 0x98, 0, 2)],
)
async def test_recall_with_no_final_ack_withdraws_the_previous_channel(
    model: str,
    addr: int,
    group: int,
    frame_count: int,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _recall_web_stack(model, virtual_clock, monkeypatch, count=2) as (
        web,
        transport,
        _entries,
        consumer,
    ):
        radio = web._radio
        assert isinstance(radio, IcomRadio)
        radio._civ_get_timeout = 0.5
        _ack_each(transport, 2 * frame_count - 1, addr)
        params = {"group": group, "channel": 4, "recall": True}
        _, first = await _finish(
            asyncio.create_task(_request(web, "ws", "set_memory_mode", params)),
            virtual_clock,
            "the first recall",
        )
        assert first["ok"] is True
        assert _commanded_tuning_pair(radio) == ("memory", 4)

        _, second = await _finish(
            asyncio.create_task(
                _request(web, "ws", "set_memory_mode", {**params, "channel": 5})
            ),
            virtual_clock,
            "the second recall without its final ACK",
        )
        with pytest.raises(RigplaneTimeoutError, match="was not confirmed"):
            await consumer

        assert transport.send_seq == 2 * frame_count
        assert transport.sent_packets[-1][CIV_HEADER_SIZE:] == bytes(
            [0xFE, 0xFE, addr, CONTROLLER_ADDR, 0x08, 0xFD]
        )
        assert second["ok"] is False
        assert second["error"] == "command_timeout"
        assert _commanded_tuning_pair(radio) == (None, None)
        snapshot = radio._state_store.snapshot()
        assert _field_value(snapshot, _LAST_RECALLED_GROUP_PATH) is None
        assert radio._last_memory_recall is None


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


# ── The capability tag behind the web V/M control (MOR-5872) ──────
#
# ``select_tuning_source`` in ``capabilities`` is the radio's own answer to
# ``supports_command("select_tuning_source")`` — the admission
# ``_enqueue_rc_memory`` makes for ``set_memory_mode`` with ``source`` — so
# the web control is offered for exactly the radios whose switch reaches the
# wire in the tests above, and for no other.

_TUNING_SOURCE_TAG = "select_tuning_source"

# Every profile family: the Yaesu CAT FTX-1 and the CI-V radios with the
# 07/08 pair admit the switch; X6100, X6200 and G7250 declare no 08 row, and
# Core has no TX-500 backend (its profile is served from a stand-in that
# answers no command).
_VFO_MEMORY_SWITCH = [
    ("ftx1", True),
    ("ic705", True),
    ("ic7300", True),
    ("ic7610", True),
    ("x6100", False),
    ("x6200", False),
    ("g7250", False),
    ("tx500", False),
]


@pytest.mark.parametrize(("rig", "admitted"), _VFO_MEMORY_SWITCH)
def test_tuning_source_tag_is_the_radio_admission(rig: str, admitted: bool) -> None:
    """The tag is projected for exactly the radios that admit the switch."""
    radio = _production_radio(load_rig(_REPO / "rigs" / f"{rig}.toml"))
    supports = getattr(radio, "supports_command", None)
    assert (supports is not None and supports("select_tuning_source")) is admitted
    expected = frozenset({_TUNING_SOURCE_TAG}) if admitted else frozenset()
    assert projected_tuning_source_tag(radio) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("rig", "admitted"), _VFO_MEMORY_SWITCH)
async def test_capability_endpoints_and_hello_serve_the_tuning_source_tag_only_when_admitted(
    rig: str, admitted: bool
) -> None:
    radio = _production_radio(load_rig(_REPO / "rigs" / f"{rig}.toml"))
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    for path in ("/api/v1/info", "/api/v1/capabilities"):
        writer = _Writer()
        await server._handle_http(writer, "GET", path, headers={})  # noqa: SLF001
        text = writer.buffer.decode("ascii", errors="replace")
        assert int(text.split(" ", 2)[1]) == 200, (rig, path)
        payload = json.loads(text[text.index("\r\n\r\n") + 4 :])
        served = (
            payload["capabilities"]["tags"]
            if path == "/api/v1/info"
            else payload["capabilities"]
        )
        assert (_TUNING_SOURCE_TAG in served) is admitted, (rig, path)
    server._server = await asyncio.start_server(server._accept_client, "127.0.0.1", 0)
    try:
        reader, writer, _ = await _ws_connect("127.0.0.1", server.port, "/api/v1/ws")
        try:
            _, frame = await _ws_recv_frame(reader)
            hello = json.loads(frame)
            assert hello["type"] == "hello"
            assert (_TUNING_SOURCE_TAG in hello["capabilities"]) is admitted
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        server._server.close()
        await server._server.wait_closed()
        for task in tuple(server._client_tasks):
            task.cancel()
        await asyncio.gather(*tuple(server._client_tasks), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("protocol", ["http", "ws"])
async def test_ftx1_web_serves_the_tag_and_the_switch_reaches_the_wire(
    protocol: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server that switches the FTX-1 to the VFO is the one that says so."""
    radio, wire = _ftx1_mode_readback(b"VM000;", monkeypatch)
    async with _ftx1_web_peer(radio) as (web, entries, consumer):
        served = await _served_capabilities(web)
        assert _TUNING_SOURCE_TAG in served["capabilities"]
        request_task = asyncio.create_task(
            _request(web, protocol, "set_memory_mode", {"source": "vfo"})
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
    assert [entry.command for entry in entries] == [SetMemoryMode(TuningSource.VFO)]
    assert wire.written == [b"IF;", b"VM000;", b"VM0;"]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    ("recall_model", "admitted"),
    [("IC-705", True), ("IC-7610", True), ("X6100", False)],
)
async def test_icom_web_serves_the_tag_exactly_where_the_switch_is_admitted(
    recall_web, admitted: bool
) -> None:
    """MOR-5872: a CI-V radio gets the tag with its 07/08 pair, not without."""
    web, _transport, entries, _consumer = recall_web
    served = await _served_capabilities(web)
    assert (_TUNING_SOURCE_TAG in served["capabilities"]) is admitted
    assert entries == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"source": True}, "source"),
        ({"source": "unknown"}, "source"),
        ({"source": "vfo", "channel": 4}, "source"),
        ({}, "channel"),
        ({"group": 0}, "channel"),
    ],
)
async def test_tuning_source_rejects_invalid_parameters(
    params: dict[str, object], field: str
) -> None:
    handler, queue = TestHandlerMemoryDispatch()._make_handler()
    with pytest.raises(ValueError, match=field):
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
# MOR-5724: the frame the page's Recall click sends.
#
# ``tests/fixtures/memory-recall-click-wire.json`` is read by both sides of
# the seam that shipped broken: the page's Recall sent ``{channel}``, which
# the server treats as the select a Store writes through, and no test
# compared the frames the page sends with the frames the server needs. The
# vitest file ``semantic-memory-wiring.component.test.ts`` clicks Recall for
# every row of the fixture and requires the page to send exactly
# ``request``; the tests below send that same ``request`` over the control
# WebSocket of a real WebServer and require the radio to receive exactly
# ``wire``: the channel select and then the switch to the Memory mode, and
# nothing else (no memory-to-VFO copy behind it).
# ---------------------------------------------------------------------------

_RECALL_CLICK_WIRE = _REPO / "tests" / "fixtures" / "memory-recall-click-wire.json"


def _recall_clicks(backend: str) -> list[dict[str, Any]]:
    """The fixture's Recall clicks on one backend family."""
    document = json.loads(_RECALL_CLICK_WIRE.read_text())
    clicks = [click for click in document["clicks"] if click["backend"] == backend]
    assert clicks, f"{_RECALL_CLICK_WIRE.name} names no {backend} click"
    return clicks


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    "click", _recall_clicks("icom_civ"), ids=lambda click: click["id"]
)
async def test_recall_click_frame_puts_an_icom_radio_on_the_channel(
    click: dict[str, Any], virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = _recall_web_stack(click["model"], virtual_clock, monkeypatch, count=1)
    async with stack as (web, transport, entries, consumer):
        frames = [bytes.fromhex(frame) for frame in click["wire"]]
        _ack_each(transport, len(frames), click["civ_address"])
        request = click["request"]
        request_task = asyncio.create_task(
            _request(web, "ws", request["name"], request["params"])
        )
        status, result = await _await_request(request_task, "the recall to complete")
        await consumer

    assert status is None
    assert result["ok"] is True
    assert result["result"] == click["result"]
    assert [entry.command for entry in entries] == [
        SetMemoryMode(click["channel"], click["group"])
    ]
    assert [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets] == frames


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    "click", _recall_clicks("yaesu_cat"), ids=lambda click: click["id"]
)
async def test_recall_click_frame_puts_a_yaesu_radio_on_the_channel(
    click: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    radio, cat = _ftx1_mode_readback(b"VM011;", monkeypatch)
    async with _ftx1_web_peer(radio) as (web, entries, consumer):
        request = click["request"]
        request_task = asyncio.create_task(
            _request(web, "ws", request["name"], request["params"])
        )
        status, result = await _await_request(request_task, "the recall to complete")
        await await_until(
            lambda: consumer.done(), description="the recall consumer to finish"
        )
        await consumer

    assert status is None
    assert result["ok"] is True
    assert result["result"] == click["result"]
    assert [entry.command for entry in entries] == [
        SetMemoryMode(click["channel"], click["group"])
    ]
    assert cat.written == [
        *_VFO_READS,
        *(frame.encode("ascii") for frame in click["wire"]),
    ]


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
_LAST_RECALLED_GROUP_PATH = FieldPath.global_("vfo", "last_recalled_group")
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
    str(path)
    for path in (
        _LAST_COMMANDED_SOURCE_PATH,
        _LAST_RECALLED_GROUP_PATH,
        _LAST_RECALLED_CHANNEL_PATH,
    )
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


# ---------------------------------------------------------------------------
# MOR-5759 A2 over the real local API. Both servers are started by the
# production startup (``WebServer.start`` → ``web/web_startup.py``) with only
# the hardware transport faked, so the delivery wiring under test is the one
# ``rigplane web`` installs. A WebSocket client connected the way the browser
# connects (``state_delta=2``) validates every envelope it is served, rebuilds
# its state from them and watches what is delivered. Only the deltas count: a
# full state reaches a late client whatever the live delivery does.
# ---------------------------------------------------------------------------

_TUNING_LEAVES = (
    "tuningSource",
    "memoryChannel",
    "memoryChannelName",
    "lastCommandedSource",
    "lastRecalledGroup",
    "lastRecalledChannel",
)
_REPORTED_LEAVES = _TUNING_LEAVES[:3]
# Well past the server's 50 ms broadcast throttle window.
_BROADCAST_RELEASE_S = 0.2
# Virtual time given to the production start and stop: their own deadlines
# (the connect-time PTT read, the stop timeouts) are loop-clock ones, and
# the loop clock moves only when the virtual clock does.
_STARTUP_STEP_S = 0.05
_STARTUP_STEPS = 600
# Real time given to each step. ``WebServer.start`` first probes WebRTC
# through ``asyncio.to_thread``: a worker thread answers in real time, and
# ``clock.elapse`` alone gives it none, so the startup "did not finish" in
# virtual time it was never waiting on.
_REAL_STEP_S = 0.01

_T = TypeVar("_T")


async def _finish(task: asyncio.Task[_T], clock: VirtualClock, description: str) -> _T:
    """Await ``task`` while moving ``clock`` for the deadlines it waits on.

    Each step first lets real time pass for what the task awaits off the
    loop (a worker thread), then moves the virtual clock for what it awaits
    on it (a timer).
    """
    for _ in range(_STARTUP_STEPS):
        if task.done():
            return task.result()
        # A real-time wait that adds no timer to the virtual loop.
        await asyncio.get_running_loop().run_in_executor(None, time.sleep, _REAL_STEP_S)
        await clock.elapse(_STARTUP_STEP_S)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    raise AssertionError(
        f"{description} did not finish in "
        f"{_STARTUP_STEPS * _STARTUP_STEP_S:.0f}s of virtual time"
    )


def _wire(envelope: StateUpdateEnvelope) -> dict[str, object]:
    """A validated envelope back in its wire shape: absent fields stay absent.

    ``model_dump`` gives every optional envelope field its ``None`` default,
    and ``apply_delta`` reads the fields the wire leaves out, not null ones.
    """
    return {
        key: value for key, value in envelope.model_dump().items() if value is not None
    }


# -- the frontend's replay fixture (MOR-5853) ------------------------------------
# What this journey's server served is committed as data and replayed by
# ``frontend/src/lib/transport/__tests__/memory-tag-state-path.integration.isolated.test.ts``
# through the real ws-client, store, props mapper and mounted faces: the
# capabilities, the first client's frames (its full state, the polled VFO mode,
# the recall and the select back to VFO) and the full state a later client
# starts from. The frames are the server's own; nothing in the frontend test
# spells out a wire shape. ``UPDATE_GOLDENS=1`` rewrites the file from a run
# of ``test_ftx1_reported_tuning_state_reaches_a_websocket_client``, as
# ``tests/test_civ_split_tx_frequency.py`` does for the split-TX golden.
_FRONTEND_REPLAY = (
    _REPO / "frontend/src/lib/transport/__tests__/fixtures/ftx1-memory-tuning-wire.json"
)
# Leaves the frames derive from the clocks (wall and monotonic — the journey's
# virtual clock starts at the host's uptime): pinned to sentinels, or left
# out of a delta, so the committed file is byte-stable, the way
# ``gen_frontend_producer_fixtures.py`` pins the liveness trace. No frontend
# reader of these frames depends on them.
_REPLAY_SENTINELS: dict[str, Any] = {
    "updatedAt": "2000-01-01T00:00:00+00:00",
    "lastObservedMonotonic": 0.0,
    "sinceMs": 0,
    "lastFrameAgeMs": 0,
}


def _pinned(value: Any) -> Any:
    """The wire value with its clock-derived fields replaced by sentinels."""
    if isinstance(value, dict):
        return {
            key: (_REPLAY_SENTINELS[key] if key in _REPLAY_SENTINELS else _pinned(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_pinned(item) for item in value]
    return value


def _path_of(entry: list[Any]) -> tuple[str, ...]:
    """The sort key of a leaf delta's ``set`` entry: its path."""
    return tuple(entry[0])


def _wire_frame(envelope: StateUpdateEnvelope) -> dict[str, Any]:
    """A validated envelope in its wire shape, canonical.

    Absent fields stay out. A full state keeps its clock-derived fields in
    place, pinned (``updatedAt`` is required); a delta's ``set`` entry naming
    one is dropped: whether the server had it to send depends on the wall
    clock. A delta's paths are sorted — the server lists them in the order
    of the batch it applied — parents before their own leaves.
    """
    wire = envelope.model_dump(mode="json")
    frame = _pinned({key: value for key, value in wire.items() if value is not None})
    if "set" in frame:
        frame["set"] = sorted(
            (entry for entry in frame["set"] if entry[0][-1] not in _REPLAY_SENTINELS),
            key=_path_of,
        )
    if "unset" in frame:
        frame["unset"] = sorted(frame["unset"], key=tuple)
    return frame


def _replay_frames(envelopes: Sequence[StateUpdateEnvelope]) -> list[dict[str, Any]]:
    """Every frame a client was served, in order."""
    return [_wire_frame(envelope) for envelope in envelopes]


def _line(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _render_replay(document: dict[str, Any]) -> str:
    """Canonical JSON: sorted keys, one frame per line."""
    frames = ",\n".join("    " + _line(frame) for frame in document["frames"])
    capabilities = _line(document["capabilities"])
    late_join = _line(document["lateJoin"])
    return (
        '{\n  "capabilities": '
        + capabilities
        + ',\n  "frames": [\n'
        + frames
        + '\n  ],\n  "lateJoin": '
        + late_join
        + "\n}\n"
    )


async def _served_capabilities(web: WebServer) -> dict[str, Any]:
    """The capabilities body the journey's server serves, as a browser gets it.

    The same server, so the same provider generation as its state frames: the
    frontend pairs the two. WebRTC's availability depends on the host's
    installed packages, so it is pinned off, as the wire goldens do.
    """
    reader, writer = await asyncio.open_connection("127.0.0.1", web.port)
    try:
        writer.write(
            (
                "GET /api/v1/capabilities HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{web.port}\r\n"
                "Connection: close\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        status, _headers, response = await asyncio.wait_for(
            _read_http_response(reader), timeout=5.0
        )
    finally:
        writer.close()
        await writer.wait_closed()
    assert status == 200, status
    capabilities = json.loads(response)
    capabilities["webrtc"]["available"] = False
    return capabilities


def _client_view(
    envelopes: Iterable[StateUpdateEnvelope], start: Mapping[str, object] | None = None
) -> dict[str, object]:
    """What a client holds after applying the validated envelopes in order."""
    view: dict[str, object] = {} if start is None else dict(start)
    for envelope in envelopes:
        view = apply_delta(view, _wire(envelope))
    return view


def _client_state(envelopes: Sequence[StateUpdateEnvelope]) -> ServerStatePublic:
    """The state a client holds, read through the public contract."""
    return ServerStatePublic.model_validate(_client_view(envelopes))


async def _collect_state_updates(
    reader: asyncio.StreamReader, envelopes: list[StateUpdateEnvelope]
) -> None:
    while True:
        _opcode, payload = await _ws_recv_frame(reader)
        message = json.loads(payload)
        if message.get("type") == "state_update":
            envelopes.append(StateUpdateEnvelope.model_validate(message["data"]))


@asynccontextmanager
async def _state_client(web: WebServer):
    """A control WebSocket client collecting every ``state_update`` it is served.

    It connects the way the browser does (``state_delta=2``: leaf deltas) and
    every envelope is validated as ``StateUpdateEnvelope``; one that is not
    the contract ends the collector, and that failure is re-raised on exit."""
    reader, writer, _ = await _ws_connect(
        "127.0.0.1", web.port, "/api/v1/ws?state_delta=2"
    )
    envelopes: list[StateUpdateEnvelope] = []
    collector = asyncio.create_task(_collect_state_updates(reader, envelopes))
    try:
        await await_until(
            lambda: envelopes, description="the client's initial state to arrive"
        )
        yield envelopes
    finally:
        # Close the socket first: the EOF ends the collector's read wherever
        # that read is. A bare cancel() parks it forever on Python 3.11 when
        # the request lands while the collector is between two ``wait_for``
        # reads (the request is recorded, never thrown in), so ``gather``
        # never returns (MOR-5759). The cancel stays as the backstop.
        writer.close()
        try:
            await await_until(
                lambda: collector.done(), description="the collector to finish"
            )
        finally:
            collector.cancel()
            await asyncio.gather(collector, return_exceptions=True)
            await writer.wait_closed()
        # The EOF above ends the collector with a read error: that is the
        # normal exit. An envelope outside the contract is not.
        failure = None if collector.cancelled() else collector.exception()
        if isinstance(failure, ValidationError):
            raise failure


async def _delivered(
    envelopes: list[StateUpdateEnvelope],
    expected: dict[str, object],
    description: str,
    clock: VirtualClock,
) -> ServerStatePublic:
    """Wait until the state rebuilt from the deltas shows ``expected``.

    The deltas are applied on top of the client's initial full state and the
    result is validated as ``ServerStatePublic``, so a leaf that only ever
    came in a full state never satisfies ``expected``. The wait releases
    ``clock`` in steps while polling: a delta the server's broadcast
    throttle deferred waits for the virtual clock to move.
    """
    initial = envelopes[0]
    assert initial.type == "full" and initial.data is not None
    full = initial.data.model_dump()

    def shown() -> ServerStatePublic | None:
        state = ServerStatePublic.model_validate(
            _client_view(
                (envelope for envelope in envelopes if envelope.type == "delta"),
                start=full,
            )
        )
        if all(getattr(state, leaf) == value for leaf, value in expected.items()):
            return state
        return None

    return await await_until_released(shown, clock, description=description)


def _leaves(state: ServerStatePublic, leaves: Sequence[str]) -> dict[str, object]:
    return {leaf: getattr(state, leaf) for leaf in leaves}


def _command(packet: bytes) -> int:
    """The CI-V command number of one UDP-wrapped frame the wire carried."""
    return parse_civ_frame(packet[CIV_HEADER_SIZE:]).command


def _views_from(
    envelopes: Sequence[StateUpdateEnvelope], start: int
) -> Iterable[tuple[int, dict[str, object]]]:
    """``(index, view)`` per envelope from ``start`` on.

    ``view`` is what a client holds once that envelope is applied, on top
    of everything it was served before it: a delta is applied on top of a
    state, never on top of an empty one.
    """
    view = _client_view(envelopes[:start])
    for index in range(start, len(envelopes)):
        view = apply_delta(view, _wire(envelopes[index]))
        yield index, view


def _writes(envelope: StateUpdateEnvelope, leaf: str) -> bool:
    """Whether this delta envelope writes under the top-level state key ``leaf``.

    Read from the envelope's own ``set`` / ``unset`` paths, whose first key
    is the state root's. Applying the delta to an empty state instead is
    not what it carries: a nested path (``radioHealth.sinceMs``) has no
    parent there, and a leaf written with the value it already held shows
    no change.
    """
    assert envelope.type == "delta" and envelope.deltaVersion == 2
    paths = [path for path, _value in envelope.set or ()]
    paths.extend(envelope.unset or ())
    return any(path[0] == leaf for path in paths)


def _status(state: ServerStatePublic, leaf: str) -> FieldStatusPublic:
    return FieldStatusPublic.model_validate(state.fieldStatus[leaf])


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("recall_model", ["IC-7300"])
async def test_icom_commanded_tuning_state_reaches_a_websocket_client(
    recall_web_live, virtual_clock: VirtualClock
) -> None:
    """The commanded leaves follow the acknowledged commands to a WS client.

    Only the CI-V transport is faked; the server is the one the production
    startup built. Commands go in through the real HTTP and WebSocket command
    paths. CI-V 07/08 are select-only, so the radio-reported leaves stay
    unknown while the commanded leaves move. A refused select publishes
    nothing: no observation reaches the store and no delta writes a commanded
    leaf before the next acknowledged recall.
    """
    web, transport, _entries, executed = recall_web_live
    # The radio ACKs the first three selects (the recall of 4 and the VFO
    # select), refuses the fourth (the memory select) and ACKs the rest. The
    # startup's own frames are already on the wire, so the count starts there.
    first = len(transport.sent_packets)

    def answer(select: int, command: int) -> None:
        transport.queue_response_on_send(first + select, _answer(command, 0x94))

    for select in (1, 2, 3, 5, 6):
        answer(select, _CMD_ACK)
    answer(4, _NAK)

    async def command(
        protocol: str, params: dict[str, object]
    ) -> tuple[int | None, dict[str, object]]:
        executed.clear()
        # The server's 50 ms broadcast throttle window opens first, so what
        # the acknowledged command makes the radio publish is delivered at
        # once rather than deferred behind the window (``poll`` in the FTX-1
        # journey below says why a deferred update is not waited for).
        await virtual_clock.elapse(_BROADCAST_RELEASE_S)
        status, result = await _await_request(
            asyncio.create_task(_request(web, protocol, "set_memory_mode", params)),
            f"the {params} request to complete",
        )
        await await_until(executed.is_set, description="the command consumer to finish")
        # A WebSocket command comes from a client of its own, and a control
        # client leaving makes the server deliver one more state update.
        await await_until(
            lambda: len(web._control_event_queues) == 1,
            description="the command's own client to leave",
        )
        return status, result

    async with _state_client(web) as envelopes:
        state = _client_state(envelopes)
        assert _leaves(state, _TUNING_LEAVES) == dict.fromkeys(_TUNING_LEAVES)

        status, result = await command("http", {"channel": 4, "recall": True})
        assert (status, result["ok"]) == (200, True)
        state = await _delivered(
            envelopes,
            {"lastCommandedSource": "memory", "lastRecalledChannel": 4},
            "the acknowledged recall to reach the client",
            virtual_clock,
        )
        # The radio never reported its own mode: only what we commanded moved.
        assert _leaves(state, _REPORTED_LEAVES) == dict.fromkeys(_REPORTED_LEAVES)

        status, result = await command("ws", {"source": "vfo"})
        assert (status, result["ok"]) == (None, True)
        # The VFO select clears the recalled channel.
        state = await _delivered(
            envelopes,
            {"lastCommandedSource": "vfo", "lastRecalledChannel": None},
            "the acknowledged VFO select to reach the client",
            virtual_clock,
        )
        assert _leaves(state, _REPORTED_LEAVES) == dict.fromkeys(_REPORTED_LEAVES)

        store = web.command_state_store
        before = store.snapshot()
        commanded_before = (
            before.field(_LAST_COMMANDED_SOURCE_PATH),
            before.field(_LAST_RECALLED_CHANNEL_PATH),
        )
        refused_at = len(envelopes)
        status, result = await command("http", {"source": "memory"})
        assert (status, result["ok"], result["error"]) == (409, False, "radio_nak")
        # No observation was applied: the same two entries, timestamps included.
        after = store.snapshot()
        assert (
            after.field(_LAST_COMMANDED_SOURCE_PATH),
            after.field(_LAST_RECALLED_CHANNEL_PATH),
        ) == commanded_before

        # The next acknowledged recall closes the window the refusal opened.
        status, result = await command("ws", {"channel": 7, "recall": True})
        assert (status, result["ok"]) == (None, True)

        def next_claim() -> int | None:
            for index, view in _views_from(envelopes, refused_at):
                if (
                    envelopes[index].type == "delta"
                    and view.get("lastRecalledChannel") == 7
                ):
                    return index
            return None

        closed_at = await await_until_released(
            next_claim,
            virtual_clock,
            description="the acknowledged recall of 7 to reach the client",
        )
        assert not any(
            _writes(envelope, leaf)
            for envelope in envelopes[refused_at:closed_at]
            if envelope.type == "delta"
            for leaf in ("lastCommandedSource", "lastRecalledChannel")
        )
        state = _client_state(envelopes[:closed_at])
        assert _leaves(state, ("lastCommandedSource", "lastRecalledChannel")) == {
            "lastCommandedSource": "vfo",
            "lastRecalledChannel": None,
        }

    async with _state_client(web) as late:
        final = _client_state(late)
    assert _leaves(final, _TUNING_LEAVES) == {
        "tuningSource": None,
        "memoryChannel": None,
        "memoryChannelName": None,
        "lastCommandedSource": "memory",
        "lastRecalledGroup": 0,
        "lastRecalledChannel": 7,
    }
    # A leaf CI-V never reports is null with no status row (the goldens'
    # ``allUnobserved`` shape); each commanded leaf has an observed row whose
    # source metadata decodes as the command's own response.
    assert not set(_REPORTED_LEAVES) & set(final.fieldStatus)
    for leaf in ("lastCommandedSource", "lastRecalledChannel"):
        row = _status(final, leaf)
        assert row.observed is True
        assert SourceMetadata.from_dict(row.source).source == "command_response"

    # A tuning status row is read through ``FieldStatusPublic``, not as loose
    # keys: the delivered row without a required field is not a status row.
    without_observed = _status(final, "lastRecalledChannel").model_dump()
    del without_observed["observed"]
    with pytest.raises(ValidationError):
        FieldStatusPublic.model_validate(without_observed)

    # Only the memory/VFO selects the test commanded: the startup's
    # connect-time VFO A select, unanswered here, is on the wire before
    # them, so the frames are counted from where the first command began.
    selects = [
        packet[CIV_HEADER_SIZE:]
        for packet in transport.sent_packets[first:]
        if _command(packet) in (0x07, 0x08)
    ]
    assert selects == [
        bytes.fromhex(frame)
        for frame in (
            "fefe94e0080004fd",
            "fefe94e008fd",
            "fefe94e007fd",
            "fefe94e008fd",
            "fefe94e0080007fd",
            "fefe94e008fd",
        )
    ]


_SIMULATED_FTX1 = _REPO / "rigplane_testkit" / "sim" / "profiles" / "ftx1.toml"
# Where a selection sits in an ``IF;`` answer (the simulator's own format):
# ``IF``, a 5-digit channel, a 9-digit frequency, a sign, a 4-digit offset,
# two status digits, the mode code, then the memory flag.
_IF_CHANNEL = slice(2, 7)
_IF_MEMORY_FLAG = 24


class _Ftx1OnTheWire:
    """The FTX-1 at the far end of the fake serial wire.

    Every line the testkit simulator models is answered by its FTX-1 model.
    The memory-channel lines that model lacks are answered here from the
    radio's own VFO/memory state: an ``MC`` channel select or the ``VM`` VFO
    select changes it, ``MC0;`` / ``MT…;`` / ``VM0;`` read it, and the ``IF;``
    memory flag and channel number come from the simulator. A selection is
    taught to the simulator through its own ``IF`` seeding parser (the
    inverse of the ``IF;`` answer it gives), never by writing its state, and
    ``vm0_if_agree`` pins that ``VM0;`` and ``IF;`` tell the same mode. With
    ``refuse_channel_read`` the ``MC0;`` read is answered ``?;``.
    """

    def __init__(self, radio: YaesuCatRadio) -> None:
        self._transport = radio._transport
        self._write = self._transport._writer.write
        rig = load_rig(_REPO / "rigs" / "ftx1.toml")
        self._model = YaesuCatModel(
            build_ftx1_engine(
                load_sim_profile(_SIMULATED_FTX1, root=_REPO),
                rig,
                clock=ManualClock(),
                seed=7,
            ),
            identity=rig.expected_identity_ids[0],
        )
        self.memory = False
        self.channel = "00025"
        self.tags = {"00025": "TEST RPT    "}
        self.selects: list[str] = []
        self.refuse_channel_read = False
        self._enter(memory=False)

    def _if_reply(self, memory: bool) -> str:
        """The simulator's own ``IF;`` answer with the selection substituted.

        Seeding that reply back moves only what a selection governs, the
        channel number and the memory flag; frequency, mode, offset, tone
        and tail are whatever the simulator already answers.
        """
        answer = self._model.handle("IF;")
        assert answer is not None
        return (
            f"{answer[: _IF_CHANNEL.start]}{self.channel}"
            f"{answer[_IF_CHANNEL.stop : _IF_MEMORY_FLAG]}{int(memory)}"
            f"{answer[_IF_MEMORY_FLAG + 1 :]}"
        )

    def _enter(self, *, memory: bool, channel: str | None = None) -> None:
        self.memory = memory
        if channel is not None:
            self.channel = channel
            self.selects.append(channel)
        self._model._seed("IF;", self._if_reply(memory))

    def vm0_if_agree(self) -> bool:
        """Whether the simulator's own ``IF;`` answer carries what ``VM0;`` answers.

        ``VM0;`` is answered from the selection recorded here and ``IF;`` by
        the simulator from what its seeding parser was given.
        """
        vm0 = self._tuning_reply("VM0")[1]
        assert vm0 is not None
        return self._model.handle("IF;") == self._if_reply(vm0[3:4] == "1")

    def answer(self, data: bytes) -> None:
        self._write(data)
        line = data.decode("ascii")
        handled, reply = self._tuning_reply(line.rstrip(";"))
        if not handled:
            reply = self._model.handle(line)
        if reply is not None:
            self._transport._reader = FakeStreamReader([reply.encode("ascii")])

    def _tuning_reply(self, body: str) -> tuple[bool, str | None]:
        """Answer a memory-channel line as ``(handled, reply)``.

        ``None`` replies to a handled line are a SET the radio answers with
        silence; the simulator answers everything else.
        """
        if body.startswith("MT"):
            tag = self.tags.get(body[2:])
            return True, "?;" if tag is None else f"{body}{tag};"
        if body == "MC0":
            return True, "?;" if self.refuse_channel_read else f"MC0{self.channel};"
        if body == "VM0":
            return True, "VM011;" if self.memory else "VM000;"
        if body.startswith("MC0"):
            self._enter(memory=True, channel=body[3:])
        elif body == "VM000":
            self._enter(memory=False)
        else:
            return False, None
        return True, None


def _parked_radio_poller(self: RadioPoller) -> None:
    """``RadioPoller.start`` replaced: the production poller is built, its loop never runs."""  # fmt: skip


async def _parked_poller_loop(self: YaesuCatPoller) -> None:
    """``YaesuCatPoller.start`` replaced: see ``_parked_radio_poller``."""


@pytest.fixture
async def recall_web_live(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, recall_model: str
):
    """A web server the production startup built over a faked CI-V wire.

    ``WebServer.start`` runs ``web_startup._start_web_server``: that code
    builds the server's ``RadioPoller``, registers the radio's state-change
    callback (what carries a store change the radio publishes to the control
    WebSocket clients) and binds the listener, exactly as ``rigplane web``
    does. Nothing here wires delivery: without the startup's callback
    registration no delta reaches a client.

    The poller's own loop is the one call not made (its ``start`` is parked):
    its connect-time reads wait on deadlines the scripted wire never answers.
    The test's consumer drains the production queue through that poller's
    entry executor instead. The radio and server modules read the virtual
    clock (``asyncio`` stays real, as in ``test_scope_hidden_states_mor5640``),
    so the startup's connect-time read and a broadcast that the 50 ms throttle
    delays are released by ``virtual_clock.elapse`` and not by a sleep.
    """
    # ``IcomRadio.radio_ready`` subtracts ``_last_civ_data_received`` from the
    # radio module's own ``time.monotonic``: scope that module to the shared
    # virtual clock so the seed below and the reader share one time domain.
    virtual_clock.scope_to(monkeypatch, radio_module)
    transport = MockTransport()
    # A connected CI-V session's control link: the startup refuses a radio
    # whose control transport is not open (``IcomRadio.control_connected``).
    transport._udp_transport = object()  # type: ignore[attr-defined]
    radio = _radio(recall_model, transport)
    radio._civ_stream_ready = True
    radio._last_civ_data_received = virtual_clock()
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
    # Publish observed receive state before consuming, as a connected radio
    # would have.
    web.command_state_store.apply_current(
        Observation(
            path=FieldPath.global_("tx_state", "ptt"),
            value=False,
            source=SourceMetadata(source="test", provider="tests"),
            timestamp_monotonic=asyncio.get_running_loop().time(),
            max_age=60,
        )
    )
    virtual_clock.scope_to(monkeypatch, server_module)
    monkeypatch.setattr(server_module, "asyncio", asyncio)
    monkeypatch.setattr(RadioPoller, "start", _parked_radio_poller)
    # A failed step from here on still releases the radio and, once the
    # startup completed, the server.
    started = False
    consumer: asyncio.Task[None] | None = None
    try:
        await _finish(
            asyncio.create_task(web.start()), virtual_clock, "the web startup"
        )
        started = True
        executed = asyncio.Event()
        consumer = asyncio.create_task(
            run_command_consumer(
                web.command_queue,
                web._radio_poller._execute_queued_entry,
                entries=[],
                count=None,
                suppress=(CommandRejectedError,),
                executed=executed,
            )
        )
        yield web, transport, [], executed
    finally:
        if consumer is not None:
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
        if started:
            await _finish(
                asyncio.create_task(web.stop()), virtual_clock, "the web shutdown"
            )
        radio._connected = False
        await radio._force_cleanup_civ()


@pytest.fixture
async def ftx1_web_live(monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock):
    """A web server the production startup built over the FTX-1's fake serial wire.

    ``WebServer.start`` runs ``web_startup``'s observation branch: it builds
    the server's poller around the startup's own poller callback, the one
    that applies each observation to the store and broadcasts a state update.
    Nothing here restates that callback: without the startup's wiring no
    delta reaches a client. The poller's loop is parked (see
    ``recall_web_live``): the test polls the slow lane by hand and drains the
    production queue through the poller's command executor.

    The server module reads the virtual clock the way ``recall_web_live``
    sets it up (its docstring says why). Both halves of the state
    broadcast throttle must share one clock: the 50 ms window it measures
    and the delayed flush it schedules, a loop timer on virtual time. On
    the real clock the window is judged in real time while the flush still
    waits for virtual time, so a delta deferred inside the window stayed
    deferred for good (MOR-5759).
    """
    radio, wire = _serial_radio([])
    cat = _Ftx1OnTheWire(radio)
    monkeypatch.setattr(wire, "write", cat.answer)
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
    # Nothing here is about fields going stale, and they would on a slow host:
    # they age on the real clock (2 s) while the journey runs on the virtual
    # one. A field that expired between two polls came back fresh on the next,
    # with the same values and higher counters than the committed frames. A
    # manual clock nobody advances keeps every field fresh.
    monkeypatch.setattr(
        web.command_state_store,
        "_freshness_clock",
        FreshnessClock(start=virtual_clock.now),
    )
    monkeypatch.setattr(YaesuCatPoller, "start", _parked_poller_loop)
    virtual_clock.scope_to(monkeypatch, server_module)
    monkeypatch.setattr(server_module, "asyncio", asyncio)
    await _finish(asyncio.create_task(web.start()), virtual_clock, "the web startup")
    poller = web._state_poller
    assert isinstance(poller, YaesuCatPoller)

    async def execute(entry: CommandQueueEntry) -> None:
        await execute_command_queue_entry(
            entry, lambda claimed: poller._execute_command(claimed.command)
        )

    executed = asyncio.Event()
    consumer = asyncio.create_task(
        run_command_consumer(
            web.command_queue,
            execute,
            entries=[],
            count=None,
            suppress=(CommandRejectedError,),
            executed=executed,
        )
    )
    try:
        yield web, cat, poller, executed
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await _finish(
            asyncio.create_task(web.stop()), virtual_clock, "the web shutdown"
        )
        radio._transport._connected = False


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_ftx1_vfo_switch_follows_paced_channel_steps(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    radio, wire = _serial_radio([])
    cat = _Ftx1OnTheWire(radio)
    monkeypatch.setattr(wire, "write", cat.answer)
    async with _ftx1_web_stack(radio, count=3) as (web, entries, consumer, _):
        handler = web._control_handler_for()
        handler._clock = virtual_clock
        send = AsyncMock()
        monkeypatch.setattr(handler, "_send_direct", send)

        async def command(id_: str, params: dict[str, object]) -> None:
            await handler._handle_command(
                {"id": id_, "name": "set_memory_mode", "params": params}
            )

        await command("step-1", {"channel": 26, "group": 0})
        await await_until(lambda: cat.selects == ["00026"], description="first recall")
        await command("step-2", {"channel": 27, "group": 0})
        assert handler._cmd_pending
        switch = asyncio.create_task(command("vfo", {"source": "vfo"}))
        try:
            await virtual_clock.elapse(0)
            await virtual_clock.elapse(handler._CMD_MIN_INTERVAL)
            await await_until(consumer.done, description="both recalls and VFO switch")
            await consumer
            await switch
            await asyncio.gather(*handler._recall_response_tasks)
        finally:
            flushes = tuple(handler._cmd_flush_tasks.values())
            responses = tuple(handler._recall_response_tasks)
            handler._cancel_pending_command_flushes()
            switch.cancel()
            for response in responses:
                response.cancel()
            await asyncio.gather(switch, *flushes, *responses, return_exceptions=True)

        assert len(entries) == 3
        switches = [w for w in wire.written if w[:2] in (b"MC", b"VM")]
        assert switches == [
            b"MC000026;",
            b"VM0;",
            b"MC000027;",
            b"VM0;",
            b"VM000;",
            b"VM0;",
        ]
        assert not cat.memory
        responses_by_id = {
            response["id"]: response
            for call in send.await_args_list
            if (response := json.loads(call.args[0]))["type"] == "response"
        }
        assert {id_: payload["result"] for id_, payload in responses_by_id.items()} == {
            "step-1": {"channel": 26, "group": 0},
            "step-2": {"channel": 27, "group": 0},
            "vfo": {"source": "vfo"},
        }


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_ftx1_reported_tuning_state_reaches_a_websocket_client(
    ftx1_web_live, virtual_clock: VirtualClock
) -> None:
    """The radio-reported leaves follow the CAT wire to a WS client.

    Only the serial wire is faked; the server is the one the production
    startup built and the simulator's FTX-1 model answers the slow lane. A
    recall goes in over HTTP and a VFO select over the WebSocket command
    path, and the slow lane then reports what the radio holds, with ``VM0;``
    and ``IF;`` telling the same mode. The CAT path claims nothing for a
    command, acknowledged or refused: neither commanded leaf is ever observed.
    """
    web, cat, poller, executed = ftx1_web_live

    async def command(
        protocol: str, params: dict[str, object]
    ) -> tuple[int | None, dict[str, object]]:
        executed.clear()
        status, result = await _await_request(
            asyncio.create_task(_request(web, protocol, "set_memory_mode", params)),
            f"the {params} request to complete",
        )
        await await_until(executed.is_set, description="the command consumer to finish")
        # A WebSocket command comes from a client of its own, and a control
        # client leaving makes the server deliver one more state update.
        # That update belongs to the command: it is waited for here, so it
        # cannot land in the same instant of virtual time as what the next
        # poll publishes (see ``poll``).
        await await_until(
            lambda: len(web._control_event_queues) == 1,
            description="the command's own client to leave",
        )
        return status, result

    async def poll() -> None:
        """The server's 50 ms broadcast throttle window first, then one slow-lane poll.

        The server delivers a state update at once unless it delivered one
        in the last 50 ms of virtual time; inside that window the update is
        deferred to a timer. A deferred update must not be waited for here.
        It wakes exactly on the window's edge, where the server's own
        re-check can judge it still inside the window and then re-arms
        nothing: the task holding it is the one running. Whether that
        happens depends only on the rounding of the clock's offset (never
        at the Mac mini's uptime, always on a runner up for three to six
        days), and with the poller's loop parked nothing re-sends a dropped
        update (MOR-5759). Opening the window before the poll keeps the
        polled change out of the throttle.
        """
        await virtual_clock.elapse(_BROADCAST_RELEASE_S)
        await poller._poll_slow()

    memory = {
        "tuningSource": "memory",
        "memoryChannel": 25,
        "memoryChannelName": "TEST RPT",
    }
    vfo = {"tuningSource": "vfo", "memoryChannel": None, "memoryChannelName": None}
    no_claim = {
        "lastCommandedSource": None,
        "lastRecalledGroup": None,
        "lastRecalledChannel": None,
    }

    # MOR-5853: what this server serves a browser — its capabilities and,
    # below, the state frames its client is served — is the frontend's replay
    # fixture, and must equal what is committed (``_FRONTEND_REPLAY``).
    capabilities = await _served_capabilities(web)

    async with _state_client(web) as envelopes:
        state = _client_state(envelopes)
        assert _leaves(state, _TUNING_LEAVES) == dict.fromkeys(_TUNING_LEAVES)

        await poll()
        state = await _delivered(
            envelopes,
            vfo,
            "the polled VFO mode to reach the client",
            virtual_clock,
        )
        assert _leaves(state, _TUNING_LEAVES[3:]) == no_claim
        assert cat.vm0_if_agree()

        status, result = await command("http", {"channel": 25, "recall": True})
        assert (status, result["ok"]) == (200, True)
        await poll()
        state = await _delivered(
            envelopes,
            memory,
            "the polled memory mode to reach the client",
            virtual_clock,
        )
        assert _leaves(state, _TUNING_LEAVES[3:]) == no_claim
        # After the recall the wire's memory flag and the simulator agree.
        assert cat.vm0_if_agree()

        status, result = await command("ws", {"source": "vfo"})
        assert (status, result["ok"]) == (None, True)
        await poll()
        # The VFO select clears the channel: the radio reports VFO, no channel.
        state = await _delivered(
            envelopes,
            vfo,
            "the polled VFO mode after the select to reach the client",
            virtual_clock,
        )
        assert _leaves(state, _TUNING_LEAVES[3:]) == no_claim
        # After the VFO select the wire's memory flag and the simulator agree.
        assert cat.vm0_if_agree()

        # MOR-5853: what this client was served so far — its full state, the
        # polled VFO mode, the recall and the select back. Compared with the
        # committed frontend replay fixture at the end of the journey.
        served = _replay_frames(list(envelopes))

        # The radio refuses its channel read, so the memory select is refused.
        cat.refuse_channel_read = True
        refused_at = len(envelopes)
        status, result = await command("http", {"source": "memory"})
        assert (status, result["ok"], result["error"]) == (409, False, "radio_nak")
        assert cat.memory is False

        # The next acknowledged select closes the window the refusal opened.
        cat.refuse_channel_read = False
        status, result = await command("ws", {"source": "memory"})
        assert (status, result["ok"]) == (None, True)
        await poll()

        def next_report() -> int | None:
            for index, view in _views_from(envelopes, refused_at):
                if (
                    envelopes[index].type == "delta"
                    and view.get("tuningSource") == "memory"
                ):
                    return index
            return None

        closed_at = await await_until_released(
            next_report,
            virtual_clock,
            description="the polled memory mode after the refused select to arrive",
        )
        assert not any(
            _writes(envelope, leaf)
            for envelope in envelopes[refused_at:closed_at]
            if envelope.type == "delta"
            for leaf in ("lastCommandedSource", "lastRecalledChannel")
        )

    assert cat.selects == ["00025", "00025"]  # the recall, then the memory select
    observed = {field.path for field in web.command_state_store.snapshot().fields}
    assert not observed & {
        _LAST_COMMANDED_SOURCE_PATH,
        _LAST_RECALLED_CHANNEL_PATH,
    }
    async with _state_client(web) as late:
        final = _client_state(late)
        # A client joining now starts from the radio's memory mode with the
        # server's counters well past their first values.
        late_join = _replay_frames(list(late))[0]
    assert _leaves(final, _TUNING_LEAVES) == {**memory, **no_claim}
    for leaf in _REPORTED_LEAVES:
        assert _status(final, leaf).observed is True
    assert (
        SourceMetadata.from_dict(_status(final, "tuningSource").source).source
        == "yaesu_poll_response"
    )
    assert not {"lastCommandedSource", "lastRecalledChannel"} & set(final.fieldStatus)

    # MOR-5853: the frontend replays what this server served — the
    # capabilities, the first client's frames up to the select back to VFO,
    # and the late client's full state — from the committed fixture
    # (``_FRONTEND_REPLAY``), which must equal this run's.
    document = {"capabilities": capabilities, "frames": served, "lateJoin": late_join}
    if os.environ.get("UPDATE_GOLDENS") == "1":
        _FRONTEND_REPLAY.write_text(_render_replay(document), encoding="utf-8")
    assert _FRONTEND_REPLAY.exists(), (
        "the frontend replay fixture is missing; regenerate it: "
        "UPDATE_GOLDENS=1 uv run pytest "
        "tests/test_memory_recall.py::test_ftx1_reported_tuning_state_reaches_a_websocket_client"
    )
    assert document == json.loads(_FRONTEND_REPLAY.read_text(encoding="utf-8")), (
        "ftx1-memory-tuning-wire.json is stale: the server no longer serves "
        "the frames the frontend replays; regenerate it: "
        "UPDATE_GOLDENS=1 uv run pytest "
        "tests/test_memory_recall.py::test_ftx1_reported_tuning_state_reaches_a_websocket_client"
    )


# -- the broadcast throttle never loses the push it held back (MOR-5759) -------------------


def _throttled_server(virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch):
    """A server whose broadcast throttle reads the virtual clock, and one control
    client's queue that nothing else feeds."""
    monkeypatch.setattr(server_module, "time", SimpleNamespace(monotonic=virtual_clock))
    web = WebServer(
        None,
        WebConfig(
            radio_model="IC-7610",
            host="127.0.0.1",
            port=0,
            discovery=False,
            read_only=True,
        ),
    )
    queue: BoundedQueue[dict[str, Any]] = BoundedQueue(maxsize=64)
    baseline = web.register_control_event_queue(queue)["data"]
    web.command_state_store.apply(
        Observation(
            path=FieldPath.active("0", "freq_mode", "freq_hz"),
            value=14_074_000,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=virtual_clock(),
            max_age=None,
        )
    )
    return web, queue, baseline


def _drained(queue: BoundedQueue[dict[str, Any]]) -> list[dict[str, Any]]:
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return events


async def test_a_held_back_push_woken_short_of_its_window_is_still_delivered(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delayed push sends even when the loop wakes it a hair short of the gap.

    A change inside the 50 ms gap is held back for the rest of it. A loop may
    take a timer as due inside its clock resolution, so the held-back push can
    wake with ``now - last < gap`` by a rounding error: it used to find itself
    still pending, arm nothing and end with nothing sent, and the change stayed
    undelivered until an unrelated event (merge-queue run 50151229205: the
    acknowledged recall never reached the client). The wake is one nanosecond
    short here, on the virtual clock.
    """
    web, queue, baseline = _throttled_server(virtual_clock, monkeypatch)
    web._last_state_broadcast = virtual_clock()  # the change lands inside the gap
    web._broadcast_state_update()
    assert _drained(queue) == []  # held back
    held = web._pending_state_broadcast_task
    assert held is not None and not held.done()

    web._last_state_broadcast += 1e-9  # the wake is a hair short of the gap
    await virtual_clock.elapse(server_module.STATE_BROADCAST_MIN_INTERVAL_S)
    [delivered] = _drained(queue)
    view = ServerStatePublic.model_validate(apply_delta(baseline, delivered["data"]))
    assert view.main.freqHz == 14_074_000
    await virtual_clock.elapse(server_module.STATE_BROADCAST_MIN_INTERVAL_S)
    assert _drained(queue) == []  # and nothing is sent twice
    assert web._pending_state_broadcast_task is None


async def test_a_push_a_plain_loop_callback_makes_inside_the_gap_is_held_back(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A push that no task makes is held back and sent once, not sent at once.

    The SDR placement notifier reports a change through ``loop.call_soon``,
    where ``asyncio.current_task()`` is ``None``; with nothing held back the
    pending task is ``None`` too, and the bypass meant for the held-back push
    itself must not read those two as "this is the held-back push".
    """
    web, queue, baseline = _throttled_server(virtual_clock, monkeypatch)
    web._last_state_broadcast = virtual_clock()  # the change lands inside the gap
    asyncio.get_running_loop().call_soon(web._broadcast_state_update)
    await virtual_clock.elapse(0)
    assert _drained(queue) == []  # held back
    held = web._pending_state_broadcast_task
    assert held is not None and not held.done()

    await virtual_clock.elapse(server_module.STATE_BROADCAST_MIN_INTERVAL_S)
    [deferred] = _drained(queue)
    await virtual_clock.elapse(server_module.STATE_BROADCAST_MIN_INTERVAL_S)
    assert _drained(queue) == []  # and nothing is sent twice
    view = ServerStatePublic.model_validate(apply_delta(baseline, deferred["data"]))
    assert view.main.freqHz == 14_074_000
