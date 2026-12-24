"""The memory write admission gate (MOR-3644).

``set_memory_contents`` and ``memory_clear`` pass one admission check
(``profiles.admit_memory_write``) at every ingress: the profile must
declare a structurally valid ``[memory].write_layout`` field table. The
declared layouts themselves -- per-radio fixture bytes, negative
pins and the write/read round trips -- live in
``tests/test_memory_write_layouts.py``; this file pins the GATE:

* radios without a layout (X6100, X6200 -- commands declared absent, no
  ``[memory]`` section) refuse at the backend, at the dispatch arm and at
  the HTTP/WS seam, with the stable error and nothing on the wire;
* an SDK caller splicing a junk layout into a profile refuses the same
  way;
* the opted-in profiles are unchanged: the IC-7610 complete-frame
  goldens, the HTTP seam write and the quiet-RX deferral;
* a write-side ``[memory]`` section does not turn on the read listing
  (IC-7300, IC-7610: ``memory_read`` stays undeclared).

Every radio here is an in-process mock/simulator; all results are
simulated.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from rigplane.commands import CONTROLLER_ADDR
from rigplane.commands._frame import build_civ_frame
from rigplane.core.exceptions import CommandError
from rigplane.core.exceptions import TimeoutError as RigplaneTimeoutError
from rigplane.profiles import MemoryWriteUnverifiedError
from rigplane.radio import IcomRadio
from rigplane.testing.timing import VirtualClock
from rigplane.types import MemoryChannel
from rigplane.web.radio_poller import RadioPoller
from rigplane.web.server import WebConfig, WebServer
from _helpers import CIV_HEADER_SIZE, wrap_civ_in_udp
from support.command_consumer import run_command_consumer
from test_memory_write_layouts import _MemoryAckTransport as MockTransport
from test_web_server import _addr, _http_get
from test_web_split_writes import _request


def _radio(model: str, transport: MockTransport) -> IcomRadio:
    radio = IcomRadio("192.168.1.100", timeout=2.0, model=model)
    radio._civ_transport = radio._ctrl_transport = transport
    radio._connected = True
    # The fields the production fire-and-forget send path checks (same as
    # test_memory_slot_lock's harness) so an accepted write reaches the wire.
    radio._civ_stream_ready = True
    radio._last_civ_data_received = time.monotonic()
    return radio


def _mem(channel: int = 1) -> MemoryChannel:
    return MemoryChannel(
        channel=channel,
        frequency_hz=14_074_000,
        mode=1,
        filter=1,
        scan=0,
        datamode=0,
        tonemode=0,
        name="FT8",
    )


# ---------------------------------------------------------------------------
# Backend: profiles without a verified write layout send nothing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["X6100", "X6200"])
async def test_layoutless_profiles_refuse_set_memory_contents(model: str) -> None:
    transport = MockTransport()
    radio = _radio(model, transport)
    try:
        with pytest.raises(MemoryWriteUnverifiedError) as excinfo:
            await radio.set_memory_contents(_mem())
    finally:
        radio._connected = False
    assert excinfo.value.reason_code == "memory_write_unverified"
    # The wire shows no bytes: no record is built for a radio without a
    # declared layout.
    assert transport.sent_packets == []


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["X6100", "X6200"])
async def test_layoutless_profiles_refuse_memory_clear(model: str) -> None:
    transport = MockTransport()
    radio = _radio(model, transport)
    try:
        with pytest.raises(MemoryWriteUnverifiedError) as excinfo:
            await radio.memory_clear(5)
    finally:
        radio._connected = False
    assert excinfo.value.reason_code == "memory_write_unverified"
    assert transport.sent_packets == []


@pytest.mark.realtime(reason="serves the route over a real localhost HTTP server")
@pytest.mark.asyncio
async def test_ic7300_write_side_memory_section_does_not_enable_the_listing() -> None:
    """IC-7300 declares ``[memory]`` for the WRITE layout (MOR-3644 part
    2): one channel decodes from that record (MOR-6205), but the listing
    endpoint stays 404 -- no ``memory_read`` capability was added."""
    transport = MockTransport()
    radio = _radio("IC-7300", transport)
    web = await _serve(radio)
    try:
        host, port = _addr(web)
        status, _headers, _body = await _http_get(
            host, port, "/api/v1/memories?group=0&start=1&count=3"
        )
    finally:
        await _shutdown(web, radio)
    assert status == 404
    assert transport.sent_packets == []


# ---------------------------------------------------------------------------
# Backend: the opted-in profile (IC-7610) is unchanged
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ic7610_set_memory_contents_still_writes_the_record() -> None:
    transport = MockTransport()
    radio = _radio("IC-7610", transport)
    try:
        await radio.set_memory_contents(_mem())
    finally:
        radio._connected = False
    assert len(transport.sent_packets) == 1
    # Complete-frame golden (MOR-3644): the exact 35-byte IC-7610 record.
    # sent_packets carry the UDP envelope; the CI-V frame starts at
    # CIV_HEADER_SIZE.
    assert transport.sent_packets[0][CIV_HEADER_SIZE:] == bytes.fromhex(
        "fefe98e01a00"  # envelope + 1A 00
        "0001"  # channel 1, 2-byte BCD (MSB first)
        "00"  # scan
        "0040071400"  # 14_074_000, LE BCD (core.types.bcd_encode docstring)
        "01"  # mode USB
        "01"  # filter 1
        "00"  # datamode<<4 | tonemode
        "000000"  # tone frequency
        "000000"  # tsql frequency
        "46543800000000000000"  # name "FT8", 10 bytes
        "00"  # record pad byte
        "fd"
    )


@pytest.mark.asyncio
async def test_a_clear_form_the_guide_contradicts_is_refused(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    """The IC-7610 profile declares the 0x0B clear (MOR-2055): an SDK call
    is refused like the page's button, and nothing is sent."""
    _store_clock(monkeypatch, virtual_clock)
    transport = MockTransport()
    radio = _store_radio("IC-7610", transport, virtual_clock)
    try:
        with pytest.raises(MemoryWriteUnverifiedError, match="memory clear"):
            await radio.memory_clear(10)
    finally:
        radio._connected = False
    assert transport.sent_packets == []


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", ["civ_47", "", "CIV_26", [], {}])
async def test_sdk_supplied_profile_with_an_unlisted_layout_refuses(
    layout: object,
) -> None:
    """The admission gate checks the shared vocabulary, not mere presence:
    a hand-built profile (no TOML loader in play) carrying an unlisted
    layout value refuses exactly like one that declares none — including
    unhashable values, which must refuse rather than crash."""
    from dataclasses import replace

    transport = MockTransport()
    radio = _radio("IC-705", transport)
    radio._profile = replace(
        radio._profile,
        memory=replace(radio._profile.memory, write_layout=layout),  # type: ignore[arg-type]
    )
    try:
        with pytest.raises(MemoryWriteUnverifiedError):
            await radio.set_memory_contents(_mem())
        with pytest.raises(MemoryWriteUnverifiedError):
            await radio.memory_clear(5)
    finally:
        radio._connected = False
    assert transport.sent_packets == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutation",
    [
        {"clear": []},
        {"clear": 3},
        {"record_length": "26"},
        {"record_length": True},
        {"tone_max": "2"},
        {"copies": "2"},
        {"copies": True},
        {"copies": 0},
        {"copies": 3},
        {"default_tone_centihz": "8850"},  # not an int
        {"default_tone_centihz": None},  # the IC-705 layout has tone fields
        {"fields": "26 bytes"},
        {"fields": ()},
        {"fields": ({"field": "x", "offset": 0, "length": 1, "encoding": "mode"},)},
    ],
    ids=[
        "clear-list",
        "clear-int",
        "record_length-str",
        "record_length-bool",
        "tone_max-str",
        "copies-str",
        "copies-bool",
        "copies-zero",
        "copies-three",
        "default_tone-str",
        "default_tone-none",
        "fields-str",
        "fields-empty",
        "fields-raw-dict",
    ],
)
async def test_sdk_supplied_junk_layout_members_refuse_not_crash(
    mutation: dict,
) -> None:
    """A structurally broken layout spliced into a profile with
    ``dataclasses.replace`` must surface as the stable refusal (the same
    rules the TOML loader applies), never as a TypeError at the gate."""
    from dataclasses import replace

    transport = MockTransport()
    radio = _radio("IC-705", transport)
    memory = radio._profile.memory
    assert memory is not None and memory.write_layout is not None
    radio._profile = replace(
        radio._profile,
        memory=replace(memory, write_layout=replace(memory.write_layout, **mutation)),
    )
    try:
        with pytest.raises(MemoryWriteUnverifiedError):
            await radio.set_memory_contents(_mem())
        with pytest.raises(MemoryWriteUnverifiedError):
            await radio.memory_clear(5)
    finally:
        radio._connected = False
    assert transport.sent_packets == []


# ---------------------------------------------------------------------------
# Dispatch: the shared WS/HTTP handler arm refuses before enqueueing
# ---------------------------------------------------------------------------


class TestHandlerWriteGate:
    def _handler(self, model: str) -> tuple[Any, Any]:
        radio = _radio(model, MockTransport())
        return self._handler_for(radio, model)

    def _handler_for(self, radio: IcomRadio, model: str) -> tuple[Any, Any]:
        from rigplane.web.handlers import ControlHandler
        from rigplane.web.radio_poller import CommandQueue

        ws = MagicMock(outbound_progress=0)
        ws.send_text = AsyncMock()
        radio._connected = False  # refused before enqueue; never touched
        server = MagicMock()
        server.command_queue = CommandQueue()
        handler = ControlHandler(
            ws=ws,
            radio=radio,
            server_version="test",
            radio_model=model,
            server=server,
        )
        return handler, server.command_queue

    @pytest.mark.asyncio
    @pytest.mark.parametrize("model", ["X6100", "X6200"])
    async def test_memory_clear_refused_and_not_enqueued(self, model: str) -> None:
        handler, queue = self._handler(model)
        with pytest.raises(MemoryWriteUnverifiedError):
            await handler._enqueue_command("memory_clear", {"channel": 5})
        assert queue.drain() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("model", ["X6100", "X6200"])
    async def test_set_memory_contents_refused_and_not_enqueued(
        self, model: str
    ) -> None:
        handler, queue = self._handler(model)
        with pytest.raises(MemoryWriteUnverifiedError):
            await handler._enqueue_command("set_memory_contents", _mem().__dict__)
        assert queue.drain() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("model", "group", "frequency_hz"),
        [
            ("IC-705", 3, 14_074_000),
            ("IC-9700", 2, 446_000_000),
            ("IC-7300", 0, 14_074_000),
        ],
    )
    async def test_the_opted_in_radios_enqueue_the_write(
        self, model: str, group: int, frequency_hz: int
    ) -> None:
        """MOR-3644 part 2: the declared layouts pass the gate and
        the address reaches the queue (group/band for the addressed
        radios)."""
        from dataclasses import replace

        from rigplane.web.radio_poller import MemoryClear, SetMemoryContents

        handler, queue = self._handler(model)
        mem = replace(_mem(), group=group, frequency_hz=frequency_hz)
        # MOR-6205: HTTP ingress keeps the enqueue reply; the WebSocket
        # ok-after-drain is pinned below.
        result = await handler._enqueue_command(
            "memory_clear", {"channel": 5, "group": group}, source="http"
        )
        assert result == {"channel": 5}
        assert queue.drain() == [MemoryClear(5, group)]
        result = await handler._enqueue_command("set_memory_contents", mem.__dict__)
        assert result == {"channel": mem.channel}
        assert queue.drain() == [SetMemoryContents(mem)]

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    @pytest.mark.parametrize("source", ["http", "websocket"])
    async def test_a_contradicted_clear_form_is_refused_and_not_enqueued(
        self, source: str, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
    ) -> None:
        _store_clock(monkeypatch, virtual_clock)
        radio = _store_radio("IC-7610", MockTransport(), virtual_clock)
        handler, queue = self._handler_for(radio, "IC-7610")
        with pytest.raises(MemoryWriteUnverifiedError):
            await handler._enqueue_command(
                "memory_clear", {"channel": 10}, source=source
            )
        assert queue.drain() == []

    @pytest.mark.asyncio
    async def test_ws_response_carries_the_stable_error_code(self) -> None:
        handler, _queue = self._handler("X6100")
        await handler._dispatch_command(7, "memory_clear", {"channel": 5})
        reply = json.loads(handler._ws.send_text.await_args_list[-1].args[0])
        assert reply["id"] == 7
        assert reply["ok"] is False
        assert reply["error"] == "memory_write_unverified"
        assert "write layout" in reply["message"]

    @pytest.mark.asyncio
    async def test_ftx1_refuses_at_the_dispatch_arm(self) -> None:
        """FTX-1 pinned explicitly (MOR-3644): the Yaesu backend has no
        write path at all (``NotImplementedError``, confirmed in
        tests/test_memory_write_layouts.py), so the shared arm refuses it
        with the stable code before anything is enqueued."""
        from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
        from rigplane.web.handlers import ControlHandler
        from rigplane.web.radio_poller import CommandQueue

        radio = YaesuCatRadio("/dev/null", profile="ftx1")
        ws = MagicMock(outbound_progress=0)
        ws.send_text = AsyncMock()
        server = MagicMock()
        server.command_queue = CommandQueue()
        handler = ControlHandler(
            ws=ws,
            radio=radio,
            server_version="test",
            radio_model="FTX-1",
            server=server,
        )
        with pytest.raises(MemoryWriteUnverifiedError):
            await handler._enqueue_command("memory_clear", {"channel": 5})
        with pytest.raises(MemoryWriteUnverifiedError):
            await handler._enqueue_command("set_memory_contents", _mem().__dict__)
        assert server.command_queue.drain() == []


# ---------------------------------------------------------------------------
# HTTP seam: POST /api/v1/commands answers the stable code and sends nothing
# ---------------------------------------------------------------------------


async def _serve(radio: IcomRadio) -> WebServer:
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    web._server = await asyncio.start_server(web._accept_client, "127.0.0.1", 0)
    return web


async def _post_batch(web: WebServer, payload: dict[str, Any]) -> tuple[int, Any]:
    """POST /api/v1/commands/batch and return ``(status, json body)``."""
    return await _post_json(web, "/api/v1/commands/batch", payload, timeout=2)


async def _post_json(
    web: WebServer, path: str, payload: dict[str, Any], *, timeout: float
) -> tuple[int, Any]:
    """POST a JSON body to *path* and return ``(status, json body)``."""
    from test_web_server import _read_http_response

    reader, writer = await asyncio.open_connection("127.0.0.1", web.port)
    try:
        body = json.dumps(payload).encode()
        writer.write(
            (
                f"POST {path} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{web.port}\r\n"
                "Connection: close\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n\r\n"
            ).encode()
            + body
        )
        await writer.drain()
        status, _headers, response = await asyncio.wait_for(
            _read_http_response(reader), timeout
        )
        return status, json.loads(response)
    finally:
        writer.close()
        await writer.wait_closed()


async def _shutdown(web: WebServer, radio: IcomRadio) -> None:
    web._server.close()
    await web._server.wait_closed()
    web._server = None
    tasks = tuple(web._client_tasks)
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    radio._connected = False


class _HttpMemoryTransport(MockTransport):
    def __init__(self, reply_command: int | None = None) -> None:
        super().__init__(reply_command)
        self.sent = asyncio.Event()

    async def send_tracked(self, data: bytes) -> None:
        await super().send_tracked(data)
        self.sent.set()

    def release_ack(self) -> None:
        address = self.sent_packets[0][CIV_HEADER_SIZE + 2]
        self.queue_response(
            wrap_civ_in_udp(build_civ_frame(CONTROLLER_ADDR, address, 0xFB))
        )


@asynccontextmanager
async def _memory_http_peer(
    model: str, transport: MockTransport
) -> AsyncIterator[tuple[WebServer, asyncio.Event]]:
    from rigplane.core.state_pipeline_contracts import (
        FieldPath,
        Observation,
        SourceMetadata,
    )

    radio = _radio(model, transport)
    web = await _serve(radio)
    poller = RadioPoller(radio, web.command_queue, state_store=web.command_state_store)
    web.command_state_store.apply_current(
        Observation(
            path=FieldPath.global_("tx_state", "ptt"),
            value=False,
            source=SourceMetadata(source="test", provider="tests"),
            timestamp_monotonic=asyncio.get_running_loop().time(),
            max_age=60,
        )
    )
    completed = asyncio.Event()

    consumer = asyncio.create_task(
        run_command_consumer(
            web.command_queue,
            poller._execute_queued_entry,
            executed=completed,
            suppress=(CommandError, RigplaneTimeoutError),
        )
    )
    try:
        yield web, completed
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await _shutdown(web, radio)
        await radio._stop_civ_rx_pump()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "overrides"),
    [("IC-9700", {"group": 1, "frequency_hz": 446_000_000})]
    + [
        (model, {"name": name})
        for model in ("IC-705", "IC-7300", "IC-7610")
        for name in ([], {}, 7, None)
    ]
    + [
        (
            model,
            {
                "frequency_hz": 29_600_000,
                "mode": 5,
                "tonemode": 0,
                "tone_centihz": None,
                "tone_freq_hz": None,
                "duplex": duplex,
            },
        )
        for model in ("IC-7300", "IC-7300MK2", "IC-7610")
        for duplex in (1, 2)
    ],
)
async def test_http_memory_write_refuses_unrepresentable_input(
    model: str, overrides: dict[str, Any]
) -> None:
    from test_memory_write_layouts import _mem as layout_mem

    transport = MockTransport()
    async with _memory_http_peer(model, transport) as (web, _completed):
        status, body = await _request(
            web, "http", "set_memory_contents", layout_mem(model, **overrides).__dict__
        )
        assert status == 400
        assert body["error"] == "invalid_request"
        assert web.command_queue.pending_count == 0
        assert transport.sent_packets == []


def _http_memory_step(model: str, operation: str) -> dict[str, Any]:
    from test_memory_write_layouts import _mem as layout_mem

    mem = layout_mem(model)
    params = (
        mem.__dict__
        if operation == "set_memory_contents"
        else {"channel": mem.channel, "group": mem.group}
    )
    return {"name": operation, "params": params}


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-705", "IC-9700"])
@pytest.mark.parametrize("operation", ["set_memory_contents", "memory_clear"])
async def test_http_memory_mutation_waits_for_transport_ack(
    model: str, operation: str
) -> None:
    transport = _HttpMemoryTransport()
    async with _memory_http_peer(model, transport) as (web, completed):
        request = asyncio.create_task(
            _post_json(
                web, "/api/v1/commands", _http_memory_step(model, operation), timeout=8
            )
        )
        try:
            await asyncio.wait_for(transport.sent.wait(), timeout=5)
            done, _pending = await asyncio.wait((request,), timeout=0.1)
            assert not done
            assert not completed.is_set()
            assert len(transport.sent_packets) == 1
            transport.release_ack()
            status, body = await asyncio.wait_for(request, timeout=5)
        finally:
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
        assert status == 200
        assert body["ok"] is True
        assert body["result"] == {"channel": 7}
        assert completed.is_set()
        assert len(transport.sent_packets) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-705", "IC-9700"])
@pytest.mark.parametrize("operation", ["set_memory_contents", "memory_clear"])
@pytest.mark.parametrize(
    ("reply", "status", "error", "step_status"),
    [
        (0xFA, 409, "radio_nak", "failed_execution"),
        (None, 504, "command_timeout", "timed_out"),
    ],
)
@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
async def test_http_memory_mutation_reports_transport_failure(
    model: str,
    operation: str,
    reply: int | None,
    status: int,
    error: str,
    step_status: str,
    batch: bool,
) -> None:
    transport = _HttpMemoryTransport(reply)
    async with _memory_http_peer(model, transport) as (web, completed):
        step = _http_memory_step(model, operation)
        successor = _http_memory_step(
            model,
            "memory_clear"
            if operation == "set_memory_contents"
            else "set_memory_contents",
        )
        actual_status, body = await _post_json(
            web,
            "/api/v1/commands/batch" if batch else "/api/v1/commands",
            {"steps": [step, successor]} if batch else step,
            timeout=8,
        )
        assert actual_status == (200 if batch else status)
        assert body["ok"] is False
        result = body["results"][0] if batch else body
        assert result["error"] == error
        if batch:
            assert len(body["results"]) == 2
            assert result["status"] == step_status
            assert body["results"][1]["status"] == "skipped"
            assert body["results"][1]["error"] == "skipped_after_failure"
        assert completed.is_set()
        assert web.command_queue.pending_count == 0
        assert len(transport.sent_packets) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-705", "IC-9700", "IC-7300"])
@pytest.mark.parametrize(
    "overrides",
    [
        {"mode": 0x12},
        {"tonemode": 1, "tone_centihz": None},
        {"tonemode": 2, "tsql_centihz": None},
        {"tonemode": 1, "tone_centihz": 12_345},
        {"tonemode": 2, "tsql_centihz": 12_345},
        {"tonemode": 3},
        {"tone_centihz": None, "tone_freq_hz": 123},
    ],
)
async def test_http_memory_write_refuses_unusable_mode_or_tones(
    model: str, overrides: dict[str, Any]
) -> None:
    from test_memory_write_layouts import _mem as layout_mem

    transport = MockTransport()
    radio = _radio(model, transport)
    web = await _serve(radio)
    params = layout_mem(model, **overrides).__dict__
    try:
        status, body = await _request(web, "http", "set_memory_contents", params)
    finally:
        await _shutdown(web, radio)
    assert status == 400
    assert body["error"]
    assert transport.sent_packets == []


@pytest.mark.asyncio
async def test_http_memory_write_refuses_wfm_outside_active_profile() -> None:
    from test_memory_write_layouts import _mem as layout_mem

    transport = MockTransport()
    radio = _radio("IC-9700", transport)
    web = await _serve(radio)
    try:
        status, body = await _request(
            web,
            "http",
            "set_memory_contents",
            layout_mem("IC-9700", mode=0x06).__dict__,
        )
    finally:
        await _shutdown(web, radio)
    assert status == 400
    assert body["error"]
    assert transport.sent_packets == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "params"),
    [
        ("memory_clear", {"channel": 5}),
        (
            "set_memory_contents",
            {
                "channel": 1,
                "frequency_hz": 14_074_000,
                "mode": 1,
                "filter": 1,
                "scan": 0,
                "datamode": 0,
                "tonemode": 0,
                "name": "FT8",
            },
        ),
    ],
)
async def test_http_seam_refuses_memory_writes_without_a_layout(
    name: str, params: dict[str, Any]
) -> None:
    transport = MockTransport()
    radio = _radio("X6100", transport)
    web = await _serve(radio)
    try:
        status, body = await _request(web, "http", name, params)
    finally:
        await _shutdown(web, radio)
    assert status == 409
    assert body["ok"] is False
    assert body["error"] == "memory_write_unverified"
    assert transport.sent_packets == []


@pytest.mark.asyncio
async def test_http_seam_still_writes_for_the_opted_in_profile() -> None:
    """IC-7610 (simulated): the write crosses the HTTP seam unchanged."""
    from rigplane.core.state_pipeline_contracts import (
        FieldPath,
        Observation,
        SourceMetadata,
    )

    transport = MockTransport()
    radio = _radio("IC-7610", transport)
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    poller = RadioPoller(radio, web.command_queue, state_store=web.command_state_store)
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
    consumed = asyncio.Event()

    consumer = asyncio.create_task(
        run_command_consumer(
            web.command_queue,
            poller._execute_queued_entry,
            count=1,
            taken=consumed,
        )
    )
    try:
        status, body = await _request(
            web,
            "http",
            "set_memory_contents",
            {
                "channel": 1,
                "frequency_hz": 14_074_000,
                "mode": 1,
                "filter": 1,
                "scan": 0,
                "datamode": 0,
                "tonemode": 0,
                "name": "FT8",
            },
        )
        await asyncio.wait_for(consumed.wait(), timeout=5)
        await asyncio.wait_for(consumer, timeout=5)
    finally:
        await _shutdown(web, radio)
    assert status == 200
    assert body["ok"] is True
    assert body["result"] == {"channel": 1}
    assert len(transport.sent_packets) == 1
    assert transport.sent_packets[0][CIV_HEADER_SIZE:][4:6] == b"\x1a\x00"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-705", "IC-9700", "IC-7300", "IC-7300MK2"])
async def test_http_seam_writes_the_manual_layouts(model: str) -> None:
    """MOR-3644 part 2, entry point to wire for every newly enabled
    layout: a write through the HTTP command endpoint carries the manual
    record on the wire (group/band address, centi-Hz tone), and the clear
    is the declared ``1A 00 + address + FF`` form. The expected frames are
    the manual fixtures of tests/test_memory_write_layouts.py, imported
    so the two cannot drift."""
    from rigplane.core.state_pipeline_contracts import (
        FieldPath,
        Observation,
        SourceMetadata,
    )

    from test_memory_write_layouts import _CASES, _mem as _layout_mem
    from test_memory_write_layouts import _manual_frame

    radio_addr, group, channel = _CASES[model]
    transport = MockTransport()
    radio = _radio(model, transport)
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    poller = RadioPoller(radio, web.command_queue, state_store=web.command_state_store)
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
    done = asyncio.Event()

    # ``done`` fires after each execution; the test still awaits the consumer
    # itself, so both entries are executed before the wire assertions run.
    consumer = asyncio.create_task(
        run_command_consumer(
            web.command_queue,
            poller._execute_queued_entry,
            count=2,
            executed=done,
        )
    )
    mem = _layout_mem(model)
    try:
        status, body = await _request(web, "http", "set_memory_contents", mem.__dict__)
        clear_status, clear_body = await _request(
            web, "http", "memory_clear", {"channel": mem.channel, "group": mem.group}
        )
        await asyncio.wait_for(done.wait(), timeout=5)
        await asyncio.wait_for(consumer, timeout=5)
    finally:
        await _shutdown(web, radio)
    assert status == 200 and body["ok"] is True
    assert clear_status == 200 and clear_body["ok"] is True
    # The clear frame by hand: 1A 00 + the radio's own address form + FF.
    address = {
        "IC-705": f"{group:04d}{channel:04d}",
        "IC-9700": f"{group:02d}{channel:04d}",
        "IC-7300": f"{channel:04d}",
        "IC-7300MK2": f"{channel:04d}",
    }[model]
    frames = [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets]
    assert frames == [
        _manual_frame(model),
        bytes.fromhex(f"fefe{radio_addr:02x}e01a00{address}fffd"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("datamode", [2, 3], ids=["DATA2", "DATA3"])
async def test_http_seam_writes_the_ic7610_data_modes(datamode: int) -> None:
    """The IC-7610's record carries DATA1-3 (guide p.11) through the
    production API path: the profile's ``[data_mode].count`` domain
    reaches the encoder (a write the builder's own default limit of 1
    would refuse -- the regression pins the forwarding, not just the
    builder)."""
    from rigplane.core.state_pipeline_contracts import (
        FieldPath,
        Observation,
        SourceMetadata,
    )

    transport = MockTransport()
    radio = _radio("IC-7610", transport)
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    poller = RadioPoller(radio, web.command_queue, state_store=web.command_state_store)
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
    consumed = asyncio.Event()

    consumer = asyncio.create_task(
        run_command_consumer(
            web.command_queue,
            poller._execute_queued_entry,
            count=1,
            taken=consumed,
        )
    )
    try:
        status, body = await _request(
            web,
            "http",
            "set_memory_contents",
            {**_mem().__dict__, "datamode": datamode},
        )
        await asyncio.wait_for(consumed.wait(), timeout=5)
        await asyncio.wait_for(consumer, timeout=5)
    finally:
        await _shutdown(web, radio)
    assert status == 200 and body["ok"] is True
    # The legacy complete-frame golden with the DATA nibble set.
    assert transport.sent_packets[0][CIV_HEADER_SIZE:] == bytes.fromhex(
        "fefe98e01a00"
        "0001"
        "00"
        "0040071400"
        "01"
        "01"
        f"{datamode << 4:02x}"
        "000000"
        "000000"
        "46543800000000000000"
        "00"
        "fd"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {"channel": 5},  # a grouped radio never clears an unnamed group
        {"channel": 5, "group": None},  # an explicit null is no choice either
        {"channel": 5, "group": 2.9},  # a fractional group must not coerce
        {"channel": 5, "group": True},
        {"channel": 100, "group": 2},  # outside the profile bounds
        {"channel": 5, "group": 100},
    ],
)
async def test_http_clear_refuses_a_malformed_address_before_enqueueing(
    params: dict,
) -> None:
    """MOR-3644 part 2: the dispatch arm validates the address the profile
    needs (an explicit group on a grouped radio, strict integers, profile
    bounds) so a malformed clear is a client error, not an ok answer that
    fails later at the radio."""
    transport = MockTransport()
    radio = _radio("IC-705", transport)
    radio._connected = False  # refused before enqueue; never touched
    web = await _serve(radio)
    try:
        status, body = await _request(web, "http", "memory_clear", params)
    finally:
        await _shutdown(web, radio)
    assert status == 400
    assert body["error"] == "invalid_request"
    assert transport.sent_packets == []


@pytest.mark.asyncio
async def test_http_write_refuses_a_groupless_address_before_enqueueing() -> None:
    """The write arm shares the rule: a grouped radio refuses a write that
    does not name its group (a null group is no choice either)."""
    transport = MockTransport()
    radio = _radio("IC-9700", transport)
    radio._connected = False  # refused before enqueue; never touched
    web = await _serve(radio)
    try:
        status, body = await _request(
            web, "http", "set_memory_contents", _mem().__dict__
        )
        with_group_null = await _request(
            web, "http", "set_memory_contents", {**_mem().__dict__, "group": None}
        )
    finally:
        await _shutdown(web, radio)
    assert status == 400 and body["error"] == "invalid_request"
    assert with_group_null[0] == 400
    assert transport.sent_packets == []


@pytest.mark.asyncio
async def test_http_batch_refuses_layoutless_memory_writes_and_skips_the_rest() -> None:
    """The batch endpoint answers the refusal per step and marks the
    remaining steps skipped; nothing is executed or sent."""
    transport = MockTransport()
    radio = _radio("X6100", transport)
    web = await _serve(radio)
    try:
        status, body = await _post_batch(
            web,
            {
                "steps": [
                    {"name": "memory_clear", "params": {"channel": 5}},
                    {"name": "set_memory_contents", "params": _mem().__dict__},
                ]
            },
        )
    finally:
        await _shutdown(web, radio)
    assert status == 200
    assert body["ok"] is False
    assert len(body["results"]) == 2
    refused, skipped = body["results"]
    assert refused["name"] == "memory_clear"
    assert refused["ok"] is False
    assert refused["status"] == "refused"
    assert refused["error"] == "memory_write_unverified"
    assert skipped["status"] == "skipped"
    assert skipped["error"] == "skipped_after_failure"
    assert transport.sent_packets == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "name", "params", "wire"),
    [
        ("IC-7300", "memory_clear", {"channel": 5}, b"\x1a\x00\x00\x05\xff"),
        ("IC-7610", "set_memory_contents", _mem().__dict__, b"\x1a\x00"),
    ],
    ids=["memory_clear", "set_memory_contents"],
)
async def test_memory_writes_from_the_http_api_defer_until_quiet_rx(
    model: str, name: str, params: dict[str, Any], wire: bytes
) -> None:
    """API to drain while keyed, through the production poller loop: the
    posted request enqueues, the loop's own staging holds it (no wire
    bytes, request unanswered), and the loop's own quiet-RX release lets
    it complete with exactly one frame on the wire."""
    from rigplane.core.state_pipeline_contracts import (
        FieldPath,
        Observation,
        SourceMetadata,
    )

    transport = MockTransport()
    radio = _radio(model, transport)
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    poller = RadioPoller(radio, web.command_queue, state_store=web.command_state_store)
    # Keep the loop off the radio's poll surfaces: this test's wire
    # assertions must see only the memory command under test.
    poller._send_query = AsyncMock()  # noqa: SLF001
    poller._fetch_nb_controls = AsyncMock()  # noqa: SLF001
    poller._fetch_mod_inputs = AsyncMock()  # noqa: SLF001
    loop = asyncio.get_running_loop()

    def _observe(ptt: bool) -> None:
        web.command_state_store.apply_current(
            Observation(
                path=FieldPath.global_("tx_state", "ptt"),
                value=ptt,
                source=SourceMetadata(source="test", provider="tests"),
                timestamp_monotonic=loop.time(),
                max_age=60,
            )
        )

    async def _until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
        deadline = loop.time() + timeout
        while not predicate():
            if loop.time() > deadline:
                pytest.fail("condition not reached before the deadline")
            await asyncio.sleep(0.02)

    _observe(True)  # keyed: the request must be held, not sent
    web._server = await asyncio.start_server(web._accept_client, "127.0.0.1", 0)
    drain = asyncio.create_task(poller._run())  # noqa: SLF001
    try:
        request = asyncio.create_task(
            _post_json(
                web,
                "/api/v1/commands",
                {"id": "deferred", "name": name, "params": params},
                timeout=8,
            )
        )
        # The production loop staged and held the entry (MOR-3644 deferral).
        await _until(lambda: poller._deferred_tx_lane.pending is not None)  # noqa: SLF001
        # Bounded observation window: were the deferral missing, the loop
        # would have executed the entry and answered the request by now.
        await asyncio.sleep(0.2)
        assert transport.sent_packets == []
        assert not request.done()

        # Quiet known RX: the loop itself releases and executes the entry;
        # the request completing is the bounded release condition.
        _observe(False)
        status, body = await asyncio.wait_for(request, timeout=8)
    finally:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
        await _shutdown(web, radio)
    assert status == 200
    assert body["ok"] is True
    frames = [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets]
    assert len(frames) == 1
    assert frames[0][4 : 4 + len(wire)] == wire


@pytest.mark.asyncio
async def test_memories_listing_stays_unavailable_for_ic7610() -> None:
    """Adding ``[memory]`` to ic7610.toml must not turn on the read listing:
    the ``memory_read`` capability stays undeclared (MOR-3627 boundary)."""
    transport = MockTransport()
    radio = _radio("IC-7610", transport)
    web = await _serve(radio)
    try:
        host, port = _addr(web)
        status, _headers, _body = await _http_get(
            host, port, "/api/v1/memories?group=0&start=1&count=3"
        )
    finally:
        await _shutdown(web, radio)
    assert status == 404
    assert transport.sent_packets == []


# ---------------------------------------------------------------------------
# HTTP round trip: the caller offset/DTCS fields cross the command endpoint
# ---------------------------------------------------------------------------


def _realtime_sim_radio(model: str, transport: MockTransport) -> IcomRadio:
    """The layouts module's simulator double for the HTTP round trips, which
    run on the real clock.

    ``_sim_radio`` stamps the double from a ``VirtualClock`` that its own
    tests scope into the runtime modules, so the radio's finite idle window
    covers them. Nothing scopes a clock here and the runtime reads the real
    one, so the double keeps the contract this file was written against: a
    stamp that never moves and an idle window that never expires. No wall
    clock is read (the realtime guard).
    """
    from test_memory_write_layouts import _sim_radio

    radio = _sim_radio(model, transport, VirtualClock())
    radio._civ_ready_idle_timeout = float("inf")
    return radio


@asynccontextmanager
async def _memory_store_peer(
    model: str,
) -> AsyncIterator[tuple[WebServer, Any, int, int]]:
    """A web peer whose radio writes to and reads back from a simulated
    memory store built from the SAME layout declaration the production
    encoder uses (``_MemoryStoreTransport``); the radio harness is the
    wall-clock-free simulator double (the realtime guard)."""
    from rigplane.core.state_pipeline_contracts import (
        FieldPath,
        Observation,
        SourceMetadata,
    )

    from test_memory_write_layouts import (
        _CASES,
        _memory,
        _MemoryStoreTransport,
    )

    radio_addr, group, channel = _CASES[model]
    transport = _MemoryStoreTransport(_memory(model), radio_addr)
    radio = _realtime_sim_radio(model, transport)
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    poller = RadioPoller(radio, web.command_queue, state_store=web.command_state_store)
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
    consumer = asyncio.create_task(
        run_command_consumer(
            web.command_queue,
            poller._execute_queued_entry,
            suppress=(CommandError, RigplaneTimeoutError),
        )
    )
    try:
        yield web, transport, group, channel
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await _shutdown(web, radio)
        await radio._stop_civ_rx_pump()


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-705", "IC-9700"])
async def test_http_write_with_offset_dtcs_and_polarity_reads_back(model: str) -> None:
    """MOR-3648 through the user's entry point: a nonzero duplex offset, an
    explicit DTCS code and a nondefault polarity posted to
    ``POST /api/v1/commands`` reach the wire and read back through
    ``GET /api/v1/memories``. The dispatch arm forwarding is what this pins:
    dropping any of the three parameters there would leave the SDK-level
    round trips passing while HTTP repeater writes lost the values."""
    from test_memory_write_layouts import _mem as layout_mem

    async with _memory_store_peer(model) as (web, transport, group, channel):
        mem = layout_mem(
            model,
            tonemode=3,
            dtcs_code=125,
            dtcs_polarity=0x03,
            duplex_offset_hz=5_000_000,
        )
        status, body = await _request(web, "http", "set_memory_contents", mem.__dict__)
        assert status == 200 and body["ok"] is True
        assert body["result"] == {"channel": channel}
        host, port = _addr(web)
        get_status, _headers, get_body = await _http_get(
            host, port, f"/api/v1/memories?group={group}&start={channel}&count=1"
        )
    assert get_status == 200
    # The record on the wire: the polarity byte, the code as packed BCD
    # under a fixed 0 digit, and the offset as 3-byte little-endian BCD in
    # 100 Hz units -- each repeated in the TX/split copy.
    frame = transport.sent_packets[0][CIV_HEADER_SIZE:]
    address_len = 4 if model == "IC-705" else 3
    record = frame[6 + address_len : -1]
    assert record[17:20].hex() == "030125"
    assert record[21:24].hex() == "000005"  # 5 MHz
    assert record[64:67].hex() == "030125"
    assert record[68:71].hex() == "000005"
    entry = json.loads(get_body)["entries"][0]
    assert entry["duplex"] == "plus"
    assert entry["offsetHz"] == 5_000_000
    assert entry["toneMode"] == "dtcs"
    assert entry["dtcsCode"] == 125
    assert entry["dtcsPolarity"] == 3
    assert entry["filter"] == 1
    assert entry["split"] is False
    assert entry["txBlock"]["dtcsPolarity"] == 3
    assert entry["txBlock"]["offsetHz"] == 5_000_000


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-705", "IC-9700"])
@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"dtcs_code": 0}, "all-zero"),
        ({"dtcs_polarity": 0xFD}, "terminator"),
    ],
    ids=["zero-dtcs", "terminator-polarity"],
)
async def test_http_memory_write_refuses_invalid_dtcs_fields(
    model: str, overrides: dict[str, Any], match: str
) -> None:
    """The refused DTCS inputs never leave the ingress: the client gets the
    reason, no command is queued and no frame is transmitted."""
    from test_memory_write_layouts import _mem as layout_mem

    transport = MockTransport()
    radio = _realtime_sim_radio(model, transport)
    web = await _serve(radio)
    try:
        status, body = await _request(
            web, "http", "set_memory_contents", layout_mem(model, **overrides).__dict__
        )
    finally:
        await _shutdown(web, radio)
    assert status == 400
    assert body["error"] == "invalid_request"
    assert match in body["message"]
    assert web.command_queue.pending_count == 0
    assert transport.sent_packets == []


# ---------------------------------------------------------------------------
# MOR-6205: the grouped recall and the ok-after-drain write path
# ---------------------------------------------------------------------------


class TestGroupedRecallAndConfirmedWrite:
    """The Memory window's write path through the dispatch arm.

    Store is ``memory_write`` (Clear is ``memory_clear``). Every WebSocket
    reply answers after the radio drained the command, so the window's
    read-back cannot race the write. HTTP ingress keeps the enqueue reply.
    """

    def _handler(self, model: str) -> tuple[Any, Any]:
        return TestHandlerWriteGate()._handler(model)

    @pytest.mark.asyncio
    async def test_bare_grouped_address_still_recalls(self) -> None:
        from rigplane.web.radio_poller import SetMemoryMode

        # No explicit recall: the pinned recall meaning is unchanged.
        handler, queue = self._handler("IC-705")
        result = await handler._enqueue_command(
            "set_memory_mode", {"channel": 5, "group": 7}, source="http"
        )
        assert result == {"group": 7, "channel": 5}
        assert queue.drain() == [SetMemoryMode(5, 7)]

    @pytest.mark.asyncio
    async def test_select_without_a_memory_section_is_refused(self) -> None:
        from rigplane.web.radio_poller import SetMemoryMode

        # IC-905 declares no [memory] section: the channel-only form stays
        # open, but a grouped address has no bounds to check against.
        handler, queue = self._handler("IC-905")
        result = await handler._enqueue_command(
            "set_memory_mode", {"channel": 5}, source="http"
        )
        assert result == {"channel": 5}
        assert queue.drain() == [SetMemoryMode(5)]
        with pytest.raises(ValueError, match="no groups"):
            await handler._enqueue_command(
                "set_memory_mode",
                {"channel": 5, "group": 0},
                source="http",
            )
        assert queue.drain() == []

    @pytest.mark.asyncio
    async def test_select_holds_the_profile_bounds(self) -> None:
        handler, queue = self._handler("IC-7610")
        with pytest.raises(ValueError, match="group must be 0-0, got 1"):
            await handler._enqueue_command(
                "set_memory_mode",
                {"channel": 5, "group": 1},
                source="http",
            )
        assert queue.drain() == []

    async def _drain_one(self, queue: Any) -> Any:
        for _ in range(1_000):
            entry = queue.take_entry()
            if entry is not None:
                return entry
            await asyncio.sleep(0)
        raise AssertionError("the command never reached the queue")

    @pytest.mark.asyncio
    async def test_bare_channel_only_select_still_only_enqueues(self) -> None:
        from rigplane.web.radio_poller import SetMemoryMode

        # ``{channel}`` alone is the old window's verb: it only enqueues,
        # with no future to wait on.
        handler, queue = self._handler("IC-7610")
        assert await handler._enqueue_command("set_memory_mode", {"channel": 5}) == {
            "channel": 5
        }
        entry = await self._drain_one(queue)
        assert entry.command == SetMemoryMode(5)
        assert entry.future is None

    @pytest.mark.asyncio
    async def test_websocket_write_answers_after_drain(self) -> None:
        from rigplane.web.radio_poller import MemoryWrite

        handler, queue = self._handler("IC-7610")
        task = asyncio.create_task(handler._enqueue_command("memory_write", {}))
        try:
            entry = await self._drain_one(queue)
            assert isinstance(entry.command, MemoryWrite)
            assert entry.future is not None
            entry.future.set_result(None)
            assert await asyncio.wait_for(task, timeout=5) == {}
        finally:
            if not task.done():
                task.cancel()

    @pytest.mark.asyncio
    async def test_websocket_write_failure_reaches_the_client(self) -> None:
        handler, queue = self._handler("IC-7610")
        task = asyncio.create_task(handler._enqueue_command("memory_write", {}))
        try:
            entry = await self._drain_one(queue)
            assert entry.future is not None
            entry.future.set_exception(CommandError("the radio refused the write"))
            with pytest.raises(CommandError, match="refused the write"):
                await asyncio.wait_for(task, timeout=5)
        finally:
            if not task.done():
                task.cancel()

    @pytest.mark.asyncio
    async def test_websocket_clear_answers_after_drain(self) -> None:
        from rigplane.web.radio_poller import MemoryClear

        handler, queue = self._handler("IC-705")
        task = asyncio.create_task(
            handler._enqueue_command("memory_clear", {"channel": 5, "group": 0})
        )
        try:
            entry = await self._drain_one(queue)
            assert entry.command == MemoryClear(5, 0)
            assert entry.future is not None
            entry.future.set_result(None)
            assert await asyncio.wait_for(task, timeout=5) == {"channel": 5}
        finally:
            if not task.done():
                task.cancel()

    @pytest.mark.asyncio
    async def test_http_write_keeps_the_enqueue_reply(self) -> None:
        from rigplane.web.radio_poller import MemoryWrite

        handler, queue = self._handler("IC-7610")
        assert await handler._enqueue_command("memory_write", {}, source="http") == {}
        assert queue.drain() == [MemoryWrite()]

    @pytest.mark.asyncio
    async def test_websocket_store_names_its_slot_and_answers_after_drain(
        self,
    ) -> None:
        from rigplane.web.radio_poller import MemoryWrite

        handler, queue = self._handler("IC-705")
        task = asyncio.create_task(
            handler._enqueue_command("memory_write", {"channel": 5, "group": 7})
        )
        try:
            entry = await self._drain_one(queue)
            assert entry.command == MemoryWrite(5, 7)
            assert entry.future is not None
            entry.future.set_result(None)
            assert await asyncio.wait_for(task, timeout=5) == {"channel": 5}
        finally:
            if not task.done():
                task.cancel()

    @pytest.mark.asyncio
    async def test_websocket_store_failure_reaches_the_client(self) -> None:
        handler, queue = self._handler("IC-705")
        task = asyncio.create_task(
            handler._enqueue_command("memory_write", {"channel": 5, "group": 7})
        )
        try:
            entry = await self._drain_one(queue)
            assert entry.future is not None
            entry.future.set_exception(CommandError("the radio refused the write"))
            with pytest.raises(CommandError, match="refused the write"):
                await asyncio.wait_for(task, timeout=5)
        finally:
            if not task.done():
                task.cancel()

    @pytest.mark.asyncio
    async def test_websocket_store_needs_a_channel_with_a_group(self) -> None:
        handler, queue = self._handler("IC-705")
        with pytest.raises(ValueError, match="channel is required"):
            await handler._enqueue_command("memory_write", {"group": 7})
        assert queue.drain() == []

    @pytest.mark.asyncio
    async def test_websocket_store_needs_a_group_on_a_grouped_radio(self) -> None:
        handler, queue = self._handler("IC-705")
        with pytest.raises(ValueError, match="group/band is required"):
            await handler._enqueue_command("memory_write", {"channel": 5})
        assert queue.drain() == []

    @pytest.mark.asyncio
    async def test_websocket_store_pins_group_zero_on_a_channel_radio(self) -> None:
        from rigplane.web.radio_poller import MemoryWrite

        handler, queue = self._handler("IC-7610")
        task = asyncio.create_task(
            handler._enqueue_command("memory_write", {"channel": 5})
        )
        try:
            entry = await self._drain_one(queue)
            assert entry.command == MemoryWrite(5, 0)
            assert entry.future is not None
            entry.future.set_result(None)
            assert await asyncio.wait_for(task, timeout=5) == {"channel": 5}
        finally:
            if not task.done():
                task.cancel()

    @pytest.mark.asyncio
    async def test_websocket_store_without_a_memory_section(self) -> None:
        from rigplane.web.radio_poller import MemoryWrite

        # IC-905 declares no [memory] section: the channel-only slot write
        # stays open, but a named group has no bounds to check against.
        handler, queue = self._handler("IC-905")
        task = asyncio.create_task(
            handler._enqueue_command("memory_write", {"channel": 5})
        )
        try:
            entry = await self._drain_one(queue)
            assert entry.command == MemoryWrite(5, None)
            assert entry.future is not None
            entry.future.set_result(None)
            assert await asyncio.wait_for(task, timeout=5) == {"channel": 5}
        finally:
            if not task.done():
                task.cancel()
        with pytest.raises(ValueError, match="no groups"):
            await handler._enqueue_command("memory_write", {"channel": 5, "group": 0})
        assert queue.drain() == []

    @pytest.mark.asyncio
    async def test_http_store_names_its_slot_and_enqueues(self) -> None:
        from rigplane.web.radio_poller import MemoryWrite

        handler, queue = self._handler("IC-705")
        assert await handler._enqueue_command(
            "memory_write", {"channel": 5, "group": 7}, source="http"
        ) == {"channel": 5}
        assert queue.drain() == [MemoryWrite(5, 7)]

    @pytest.mark.asyncio
    async def test_ptt_off_is_answered_while_a_store_waits_for_the_radio(
        self,
    ) -> None:
        """The receive loop keeps reading behind a draining Store (MOR-6205).

        A ``memory_write`` waits on the radio for its ACK; a ``ptt_off``
        arriving on the same socket in the meantime is dispatched and
        answered at once instead of queuing behind the write.
        """
        handler, queue = self._handler("IC-7610")
        store = {"id": "store", "name": "memory_write", "params": {"channel": 5}}
        unkey = {"id": "unkey", "name": "ptt_off", "params": {}}
        try:
            await asyncio.wait_for(handler._handle_command(store), timeout=2)
            handler._ws.send_text.assert_not_awaited()
            entry = queue.take_entry()
            assert entry is not None
            assert entry.future is not None
            assert not entry.future.done()

            await asyncio.wait_for(handler._handle_command(unkey), timeout=2)
            assert handler._ws.send_text.await_count == 1
            reply = json.loads(handler._ws.send_text.await_args_list[-1].args[0])
            assert reply["id"] == "unkey"

            entry.future.set_result(None)
            await asyncio.gather(*tuple(handler._recall_response_tasks))
            assert handler._ws.send_text.await_count == 2
            reply = json.loads(handler._ws.send_text.await_args_list[-1].args[0])
            assert reply == {
                "type": "response",
                "id": "store",
                "ok": True,
                "result": {"channel": 5},
            }
        finally:
            tasks = tuple(handler._recall_response_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


class _StoreAckTransport(MockTransport):
    """ACK/NAK the Store select (08) and write (09) frames, in order.

    ``replies`` names the answer per select/write frame (``0xFB``/``0xFA``
    frames past the list are ACKed. Silence is covered by stubbing
    ``_send_civ_raw`` instead, so no wall-clock timeout is awaited.
    """

    def __init__(self, replies: Sequence[int] = ()) -> None:
        super().__init__()
        self._replies = list(replies)

    async def send_tracked(self, data: bytes) -> None:
        await super().send_tracked(data)
        civ = data[CIV_HEADER_SIZE:]
        if civ[4] in (0x08, 0x09):
            code = self._replies.pop(0) if self._replies else 0xFB
            self.queue_response(
                wrap_civ_in_udp(build_civ_frame(CONTROLLER_ADDR, civ[2], code))
            )


def _store_radio(
    model: str,
    transport: MockTransport,
    clock: VirtualClock,
    freq_hz: int = 0,
) -> IcomRadio:
    """The layouts module's simulator double with a seeded MAIN frequency.

    ``_sim_radio`` stamps the double from the virtual clock (no wall clock
    is read — the realtime guard); the Store's band guard reads the MAIN
    frequency back from that same state.
    """
    from test_memory_write_layouts import _sim_radio

    radio = _sim_radio(model, transport, clock)
    if freq_hz:
        radio._radio_state.receiver("MAIN").freq = freq_hz
    return radio


def _store_clock(monkeypatch: pytest.MonkeyPatch, clock: VirtualClock) -> None:
    from test_memory_write_layouts import _scope_clock

    _scope_clock(monkeypatch, clock)


_STORE_DRIVE_STEP_S = 0.005
_STORE_DRIVE_LIMIT_S = 5.0


async def _drive_store(
    task: asyncio.Task[Any], clock: VirtualClock, description: str
) -> Any:
    """Drive the virtual clock until a Store task settles (MOR-6205).

    A Store sends one acknowledged frame after another with the CI-V
    minimum interval between them, and that gap waits on the loop's
    timers: a directly awaited Store stalls on a clock nobody moves. Run
    the Store as a task and elapse the clock in small steps until it is
    done (the in-process transports answer at once, so a healthy Store
    settles in a step or two). A Store that never settles fails here
    instead of hanging the run to the wall-clock limit. The task's own
    result -- or its own error -- propagates to the caller unchanged.
    """
    try:
        deadline = clock.now + _STORE_DRIVE_LIMIT_S
        while not task.done() and clock.now < deadline:
            await clock.elapse(_STORE_DRIVE_STEP_S)
        assert task.done(), (
            f"{description} did not finish in "
            f"{_STORE_DRIVE_LIMIT_S:.0f}s of virtual time"
        )
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class TestStoreSelectAndWrite:
    """The backend Store: one locked select+write, every frame ACKed.

    With a channel the backend selects the slot first — the group frame
    (``08 A0``) where the addressing has one, the channel frame
    (``08`` + channel, never the bare ``08``) — then the write (``09``),
    under the same memory-slot lock. A NAK or a silent frame answers an
    error and no later frame is sent.
    """

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_group_channel_store_selects_group_then_channel_then_writes(
        self, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
    ) -> None:
        _store_clock(monkeypatch, virtual_clock)
        transport = _StoreAckTransport()
        radio = _store_radio("IC-705", transport, virtual_clock)
        task = asyncio.create_task(radio.memory_write(5, 7))
        try:
            await _drive_store(task, virtual_clock, "the group/channel Store")
        finally:
            radio._connected = False
        sent = [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets]
        assert len(sent) == 3
        assert sent[0][4:6] == b"\x08\xa0"  # the memory group
        assert sent[1][4] == 0x08 and len(sent[1]) > 5  # the channel, not bare 08
        assert sent[2][4] == 0x09  # the write
        assert all(frame[-1:] == b"\xfd" for frame in sent)

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_channel_radio_store_selects_channel_then_writes(
        self, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
    ) -> None:
        _store_clock(monkeypatch, virtual_clock)
        transport = _StoreAckTransport()
        radio = _store_radio("IC-7610", transport, virtual_clock)
        task = asyncio.create_task(radio.memory_write(5, 0))
        try:
            await _drive_store(task, virtual_clock, "the channel Store")
        finally:
            radio._connected = False
        sent = [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets]
        assert [frame[4] for frame in sent] == [0x08, 0x09]
        assert all(len(frame) > 5 for frame in sent)

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    @pytest.mark.parametrize(
        ("group", "freq_hz"), [(2, 446_000_000), (3, 1_296_000_000)]
    )
    async def test_matching_band_store_selects_channel_then_writes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        virtual_clock: VirtualClock,
        group: int,
        freq_hz: int,
    ) -> None:
        _store_clock(monkeypatch, virtual_clock)
        transport = _StoreAckTransport()
        radio = _store_radio("IC-9700", transport, virtual_clock, freq_hz)
        task = asyncio.create_task(radio.memory_write(7, group))
        try:
            await _drive_store(task, virtual_clock, "the matching-band Store")
        finally:
            radio._connected = False
        sent = [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets]
        assert [frame[4] for frame in sent] == [0x08, 0x09]

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_select_nak_sends_no_later_frame(
        self, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
    ) -> None:
        from rigplane.core.exceptions import CommandRejectedError

        _store_clock(monkeypatch, virtual_clock)
        transport = _StoreAckTransport(replies=[0xFA])
        radio = _store_radio("IC-705", transport, virtual_clock)
        task = asyncio.create_task(radio.memory_write(5, 7))
        try:
            with pytest.raises(CommandRejectedError):
                await _drive_store(task, virtual_clock, "the NAKed Store")
        finally:
            radio._connected = False
        assert len(transport.sent_packets) == 1
        assert transport.sent_packets[0][CIV_HEADER_SIZE:][4:6] == b"\x08\xa0"

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    @pytest.mark.parametrize(
        "ack_count", [1, 2], ids=["channel-silent", "write-silent"]
    )
    async def test_silent_write_sends_no_later_frame(
        self,
        monkeypatch: pytest.MonkeyPatch,
        virtual_clock: VirtualClock,
        ack_count: int,
    ) -> None:
        from rigplane.core.types import CivFrame

        _store_clock(monkeypatch, virtual_clock)
        transport = _StoreAckTransport()
        radio = _store_radio("IC-705", transport, virtual_clock)
        ack = CivFrame(0xE0, 0xA4, 0xFB, None, b"", 0)
        send = AsyncMock(side_effect=[ack] * ack_count + [None])
        radio._send_civ_raw = send
        task = asyncio.create_task(radio.memory_write(5, 7))
        try:
            with pytest.raises(CommandError, match="No response for memory write"):
                await _drive_store(task, virtual_clock, "the silent Store")
        finally:
            radio._connected = False
        sent = [call.args[0][4:-1] for call in send.await_args_list]
        expected = [b"\x08\xa0\x00\x07", b"\x08\x00\x05", b"\x09"]
        assert sent == expected[: ack_count + 1]


class TestBandChannelGuard:
    """A Store naming the wrong band never reaches the wire (MOR-6205).

    IC-9700-type radios (``band_channel`` addressing) have no CI-V band
    select: the write lands in the band the radio is on. The band comes
    from the profile's ``[memory] frequency_ranges`` — never from a model
    name — and an unknown current frequency refuses too.
    """

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    @pytest.mark.parametrize("group", [1, 4], ids=["different-band", "out-of-range"])
    async def test_store_in_a_foreign_band_is_refused_before_any_frame(
        self, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock, group: int
    ) -> None:
        _store_clock(monkeypatch, virtual_clock)
        transport = _StoreAckTransport()
        radio = _store_radio("IC-9700", transport, virtual_clock, 446_000_000)
        task = asyncio.create_task(radio.memory_write(7, group))
        try:
            with pytest.raises(ValueError, match="switch the radio to that band first"):
                await _drive_store(task, virtual_clock, "the foreign-band Store")
        finally:
            radio._connected = False
        assert transport.sent_packets == []

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_store_refuses_if_band_changes_while_waiting_for_slot_lock(
        self, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
    ) -> None:
        _store_clock(monkeypatch, virtual_clock)
        transport = _StoreAckTransport()
        radio = _store_radio("IC-9700", transport, virtual_clock, 446_000_000)
        try:
            async with radio._memory_select_lock:
                task = asyncio.create_task(radio.memory_write(7, 2))
                await virtual_clock.elapse(0)
                radio._radio_state.receiver("MAIN").freq = 145_000_000
            with pytest.raises(ValueError, match="frequency 145000000 Hz is in band 1"):
                await _drive_store(task, virtual_clock, "the queued Store")
        finally:
            radio._connected = False
        assert transport.sent_packets == []

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_store_with_an_unknown_frequency_is_refused_before_any_frame(
        self, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
    ) -> None:
        _store_clock(monkeypatch, virtual_clock)
        transport = _StoreAckTransport()
        radio = _store_radio("IC-9700", transport, virtual_clock)
        task = asyncio.create_task(radio.memory_write(7, 2))
        try:
            with pytest.raises(ValueError, match="switch the radio to that band first"):
                await _drive_store(task, virtual_clock, "the unknown-frequency Store")
        finally:
            radio._connected = False
        assert transport.sent_packets == []

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_store_outside_every_range_is_refused_before_any_frame(
        self, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
    ) -> None:
        _store_clock(monkeypatch, virtual_clock)
        transport = _StoreAckTransport()
        radio = _store_radio("IC-9700", transport, virtual_clock, 100_000_000)
        task = asyncio.create_task(radio.memory_write(7, 1))
        try:
            with pytest.raises(ValueError, match="switch the radio to that band first"):
                await _drive_store(task, virtual_clock, "the out-of-range Store")
        finally:
            radio._connected = False
        assert transport.sent_packets == []

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_store_reads_the_active_receiver_not_main(
        self, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
    ) -> None:
        """The band guard reads the ACTIVE receiver (MOR-6205).

        MAIN sits on band 2 (446 MHz) while the active SUB sits on band 1
        (145 MHz): storing into band 1 must succeed. Reading MAIN instead
        would refuse it as a foreign band.
        """
        _store_clock(monkeypatch, virtual_clock)
        transport = _StoreAckTransport()
        radio = _store_radio("IC-9700", transport, virtual_clock, 446_000_000)
        radio._radio_state.receiver("SUB").freq = 145_000_000
        radio._radio_state.active = "SUB"
        task = asyncio.create_task(radio.memory_write(7, 1))
        try:
            await _drive_store(task, virtual_clock, "the active-receiver Store")
        finally:
            radio._connected = False
        sent = [packet[CIV_HEADER_SIZE:] for packet in transport.sent_packets]
        assert [frame[4] for frame in sent] == [0x08, 0x09]


# ---------------------------------------------------------------------------
# Capability tags: the window's Store/Clear buttons follow these (MOR-6205)
# ---------------------------------------------------------------------------


class TestWriteTagMatrix:
    """``projected_memory_write_tags`` per radio (MOR-6205).

    The new Memory window offers Store exactly where the old window writes
    (``set_memory_mode`` + ``memory_write``) and Clear where the profile
    additionally passes the write-layout gate with the documented
    ``"1a00_ff"`` clear form — derived from what the radio admits, never
    from the model name. The FTX-1 (no channel write at all) and the
    layout-less Xiegu pair publish nothing; the IC-905 (write, no clear)
    and the IC-7610 (legacy ``"0b_channel"`` clear, MOR-2055) publish
    ``memory_write`` only.
    """

    def _tags(self, model: str) -> frozenset[str]:
        from rigplane.web.runtime_helpers import projected_memory_write_tags

        if model == "FTX-1":
            from rigplane.backends.yaesu_cat.radio import YaesuCatRadio

            radio = YaesuCatRadio("/dev/null", profile="ftx1")
        else:
            # Clock-free like ``_radio`` but without its ``time.monotonic``
            # stamp (the realtime guard): the tags never touch the
            # transport, so no liveness stamp is needed.
            radio = IcomRadio("192.168.1.100", timeout=2.0, model=model)
            radio._civ_transport = radio._ctrl_transport = MockTransport()
            radio._connected = True
            radio._civ_stream_ready = True
            radio._last_civ_data_received = 0.0
        try:
            return projected_memory_write_tags(radio)
        finally:
            radio._connected = False

    @pytest.mark.parametrize("model", ["IC-705", "IC-7300", "IC-7300MK2", "IC-9700"])
    def test_store_and_clear_radios_publish_both_tags(self, model: str) -> None:
        assert self._tags(model) == frozenset({"memory_write", "memory_clear"})

    def test_ic905_publishes_store_only(self) -> None:
        assert self._tags("IC-905") == frozenset({"memory_write"})

    def test_legacy_clear_form_publishes_store_only(self) -> None:
        assert self._tags("IC-7610") == frozenset({"memory_write"})

    @pytest.mark.parametrize("model", ["FTX-1", "X6100", "X6200"])
    def test_radios_without_the_write_publish_no_tag(self, model: str) -> None:
        assert self._tags(model) == frozenset()
