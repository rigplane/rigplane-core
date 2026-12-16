"""MOR-5757: the WebSocket tuning-supersede seam, end to end.

Review-finding coverage: the unit test
``tests/test_handlers_coverage.py::
test_websocket_queued_tuning_write_replaced_ends_superseded`` calls
``ControlHandler._handle_command`` directly against a bare ``CommandQueue``
and reads ``lifecycle_events()``; the transport tests populate the queue
directly. Neither crosses the changed user-visible seam. This test does:
two real ``/api/v1/ws`` clients of a real ``WebServer`` with the real
command queue and poller, the radio faked by the ``MockIcomRadio`` LAN
simulator — the harness of ``tests/integration/test_refused_write_polygon.py``
(imported, not rebuilt).

Scenario: the simulator's ``response_delay`` holds the first
set-frequency write's radio answer, so that write is *in flight on the
wire* — already claimed by the poller, not yet settled — while two further
``set_freq`` commands arrive from the same client, each past the 50 ms
WebSocket pacing window so the pacing coalescer forwards them individually.
The queue's tuning segment keeps only the newest write per receiver: the
middle write is replaced before it ever reaches the wire.

Pins, all through the public seam:

* both further writes get the normal enqueue ACK (``ok: true``);
* the replaced write's outcome arrives as a ``command_lifecycle`` frame
  with state ``superseded`` on the issuing client only — a second
  subscribed client never sees a lifecycle frame;
* the in-flight write is not cancelled: its CI-V frame is on the wire and
  its lifecycle never fails;
* the latest frequency is the one the radio ends on, and the replaced
  frequency never reaches the wire.

Timing: the harness is real sockets end to end, so synchronization is
real monotonic-deadline polling (``await_until``) and the two pacing
windows are real 60 ms sleeps — exactly what the reused harness does. The
``integration`` mark exempts the file from the realtime guard
(``rigplane_testkit/realtime_guard.py: REAL_HARDWARE_MARKS``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from typing import Any

import pytest

from rigplane.testing.timing import await_until
from rigplane.types import bcd_decode
from rigplane.web.radio_poller import CommandQueue, SetFreq

from test_refused_write_polygon import (
    _Stack,
    _ws_connect_loud,
    _ws_read,
    stack,  # noqa: F401  (pytest fixture from the reused harness)
)
from test_web_server import _ws_recv_frame, _ws_send_text

pytestmark = [pytest.mark.integration, pytest.mark.mock_integration]

_IN_FLIGHT_FREQ = 7_074_000
_REPLACED_FREQ = 7_100_000
_LATEST_FREQ = 7_200_000

# Below the radio client's CI-V answer window (the stack fixture builds
# IcomRadio with timeout=1.0 s), with margin for event-loop scheduling under
# load; long enough to enqueue the two follow-up writes while it holds.
_WIRE_HOLD_S = 0.5
# Just past ControlHandler's 50 ms pacing window, so each frame dispatches
# immediately instead of merging in the pacing coalescer.
_PACING_WINDOW_S = 0.06
# Bound for straggler frames on the second client: any misrouted lifecycle
# frame was queued long before this window starts.
_SECOND_CLIENT_DRAIN_S = 0.5


def _queued_set_freqs(queue: CommandQueue) -> list[int]:
    """The frequencies of every SetFreq still waiting in the queue."""
    return [
        entry.command.freq
        for segment in queue._segments  # noqa: SLF001
        for entry in segment.entries()
        if isinstance(entry.command, SetFreq)
    ]


def _civ_set_freq_value(frame: bytes) -> int | None:
    """Decode a CI-V set-frequency (0x05) write's frequency, else ``None``."""
    if (
        len(frame) == 11
        and frame[:2] == b"\xfe\xfe"
        and frame[4] == 0x05
        and frame[-1:] == b"\xfd"
    ):
        return bcd_decode(frame[5:-1])
    return None


async def _send_set_freq(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    command_id: str,
    freq: int,
) -> dict[str, Any]:
    """Send one WS ``set_freq`` and wait for its enqueue ACK."""
    await _ws_send_text(
        writer,
        json.dumps(
            {
                "type": "cmd",
                "id": command_id,
                "name": "set_freq",
                "params": {"freq": freq, "receiver": 0},
            }
        ),
    )
    return await _ws_read(
        reader,
        lambda message: (
            message.get("type") == "response" and message.get("id") == command_id
        ),
    )


async def _drain_command_lifecycle(
    reader: asyncio.StreamReader, window: float
) -> list[dict[str, Any]]:
    """Collect ``command_lifecycle`` frames arriving within ``window``."""
    deadline = time.monotonic() + window
    frames: list[dict[str, Any]] = []
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return frames
        try:
            _, payload = await _ws_recv_frame(reader, timeout=remaining)
        except TimeoutError:
            return frames
        message = json.loads(payload)
        if message.get("type") == "command_lifecycle":
            frames.append(message)


async def test_ws_tuning_burst_supersede_notifies_issuer_and_writes_latest(
    stack: _Stack,  # noqa: F811  (reuses the imported harness fixture)
) -> None:
    sim = stack.sim
    # Record inbound CI-V frames: the wire truth the assertions below read.
    sim.capture_civ_frames = True
    # Hold the first write in flight: every simulator dispatch (including
    # the ACK the poller's set-frequency write waits for) is delayed.
    sim.response_delay = _WIRE_HOLD_S
    reader1, writer1, _ = await _ws_connect_loud(
        "127.0.0.1", stack.web.port, "/api/v1/ws"
    )
    reader2, writer2, _ = await _ws_connect_loud(
        "127.0.0.1", stack.web.port, "/api/v1/ws"
    )
    try:
        # The sender loop forwards command_lifecycle only to subscribed
        # streams — subscribe both clients, like the frontend does.
        for writer in (writer1, writer2):
            await _ws_send_text(
                writer, json.dumps({"type": "subscribe", "streams": ["events"]})
            )

        response = await _send_set_freq(
            reader1, writer1, "tuning-inflight", _IN_FLIGHT_FREQ
        )
        assert response["ok"] is True
        assert response["result"] == {"freq": _IN_FLIGHT_FREQ, "receiver": 0}
        # The poller claimed the write; its radio answer is still delayed,
        # so the write is in flight on the wire, no longer queued.
        await await_until(
            lambda: _IN_FLIGHT_FREQ not in _queued_set_freqs(stack.web.command_queue),
            timeout=5.0,
            description="the in-flight write leaving the command queue",
        )

        # Two further writes from the same client, each outside the 50 ms
        # pacing window while the first write is held on the wire.
        await asyncio.sleep(_PACING_WINDOW_S)
        response = await _send_set_freq(
            reader1, writer1, "tuning-replaced", _REPLACED_FREQ
        )
        assert response["ok"] is True
        assert response["result"] == {"freq": _REPLACED_FREQ, "receiver": 0}
        # Positive control: the middle write really is still queued.
        assert _queued_set_freqs(stack.web.command_queue) == [_REPLACED_FREQ]

        await asyncio.sleep(_PACING_WINDOW_S)
        response = await _send_set_freq(reader1, writer1, "tuning-latest", _LATEST_FREQ)
        assert response["ok"] is True
        assert response["result"] == {"freq": _LATEST_FREQ, "receiver": 0}
        # The tuning segment replaced the middle write with the latest one.
        assert _queued_set_freqs(stack.web.command_queue) == [_LATEST_FREQ]

        # The replaced write's outcome is a lifecycle frame on the issuing
        # client, correlated by commandId — never a second response frame.
        outcome = await _ws_read(
            reader1,
            lambda message: (
                message.get("type") == "command_lifecycle"
                and message.get("commandId") == "tuning-replaced"
                and message.get("state") == "superseded"
            ),
            timeout=10.0,
        )
        assert outcome["commandId"] == "tuning-replaced"
        assert outcome["state"] == "superseded"

        # Let the wire finish: the held write's ACK was already scheduled;
        # stop delaying so the latest write completes promptly after it.
        sim.response_delay = 0.0
        await await_until(
            lambda: sim._frequency == _LATEST_FREQ,  # noqa: SLF001
            timeout=10.0,
            description="the latest frequency applied on the wire",
        )

        # Wire truth: the in-flight write ran, the latest followed it, and
        # the replaced frequency never reached the radio.
        freq_writes = [
            value
            for frame in sim.civ_frames_received
            if (value := _civ_set_freq_value(frame)) is not None
        ]
        assert freq_writes[-2:] == [_IN_FLIGHT_FREQ, _LATEST_FREQ]
        assert _REPLACED_FREQ not in freq_writes
        assert sim._frequency == _LATEST_FREQ  # noqa: SLF001

        # The in-flight write was not cancelled: no failure outcome, and the
        # latest write was never superseded in turn.
        events = stack.web.command_service.lifecycle_events()
        in_flight = [e.state for e in events if e.command_id == "tuning-inflight"]
        assert in_flight
        assert not {"failed", "timed_out", "superseded"} & set(in_flight)
        latest = [e.state for e in events if e.command_id == "tuning-latest"]
        assert latest
        assert "superseded" not in latest

        # Only the issuing client gets the lifecycle frame: the second
        # subscribed client sees none of this session's command_lifecycle.
        stray = await _drain_command_lifecycle(reader2, _SECOND_CLIENT_DRAIN_S)
        assert stray == []
    finally:
        sim.response_delay = 0.0
        for writer in (writer1, writer2):
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
