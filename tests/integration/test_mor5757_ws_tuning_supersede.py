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

Scenario: a simulator-side reply hold (``_SetFreqReplyHold``, the
deterministic pattern of ``tests/integration/test_split_write_two_clients.py``:
``_SplitModeFrameHold``) parks the first set-frequency write's radio
answer, so that write is *in flight on the wire* — already claimed by the
poller, not yet settled — while two further ``set_freq`` commands arrive
from the same client, each past the 50 ms WebSocket pacing window so the
pacing coalescer forwards them individually. The queue's tuning segment
keeps only the newest write per receiver: the middle write is replaced
before it ever reaches the wire. No ``response_delay`` anywhere: the
verdict never depends on scheduling, only on the held reply.

Pins, all through the public seam:

* both further writes get the normal enqueue ACK (``ok: true``);
* the replaced write's outcome arrives as a ``command_lifecycle`` frame
  with state ``superseded`` on the issuing client only, decoded through
  the producer's typed contract (``CommandLifecycleEvent.from_dict``) and
  required to re-encode to the exact wire payload before any typed-field
  assertion — a second subscribed client, proven live by a ping/pong
  after its subscribe, never sees a lifecycle frame for the replaced
  command ahead of the broadcast ``freq_changed`` that closes the run;
* the in-flight write is not cancelled: its CI-V frame is on the wire
  (parsed with the shared ``parse_civ_frame``, never byte indexing) and
  its lifecycle never fails;
* the latest frequency is the one the radio ends on, and the replaced
  frequency never reaches the wire.

Timing: the harness is real sockets end to end, so synchronization is
bounded ``asyncio.wait_for`` on the hold's arrival event and monotonic-
deadline reads; the two pacing windows are real 60 ms sleeps — exactly
what the reused harness does. The ``integration`` mark exempts the file
from the realtime guard (``rigplane_testkit/realtime_guard.py:
REAL_HARDWARE_MARKS``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import struct
import time
from typing import Any

import pytest

from rigplane.commands import parse_civ_frame
from rigplane.core.state_pipeline_contracts import CommandLifecycleEvent
from rigplane.types import bcd_decode
from rigplane.web.radio_poller import CommandQueue, SetFreq
from rigplane_testkit.icom.simulator import _CIV_HEADER_SIZE, MockIcomRadio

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

# Just past ControlHandler's 50 ms pacing window, so each frame dispatches
# immediately instead of merging in the pacing coalescer.
_PACING_WINDOW_S = 0.06
# Bounded waits: every frame and event the test awaits uses these budgets.
_EVENT_WAIT_S = 5.0
_OUTCOME_WAIT_S = 10.0
# A held reply nobody releases (a lost test) must not wedge the simulator
# past teardown: the deferred processing is dropped after this bound.
_HOLD_RELEASE_TIMEOUT_S = 10.0


def _queued_set_freqs(queue: CommandQueue) -> list[int]:
    """The frequencies of every SetFreq still waiting in the queue."""
    return [
        entry.command.freq
        for segment in queue._segments  # noqa: SLF001
        for entry in segment.entries()
        if isinstance(entry.command, SetFreq)
    ]


def _civ_set_freq_value(frame: bytes) -> int | None:
    """The frequency a CI-V set-frequency (0x05) write carries, else None.

    Parsed with the shared ``parse_civ_frame`` — never byte indexing.
    """
    try:
        parsed = parse_civ_frame(bytes(frame))
    except ValueError:
        return None
    if parsed.command != 0x05 or parsed.sub is not None:
        return None
    try:
        return bcd_decode(parsed.data)
    except ValueError:
        return None


def _packet_civ_frame(packet: bytes) -> bytes | None:
    """Extract the CI-V frame a LAN DATA packet carries, else ``None``.

    The same slice ``MockIcomRadio._handle_civ_data`` performs: datalen at
    0x11, frame at ``_CIV_HEADER_SIZE``.
    """
    if len(packet) < _CIV_HEADER_SIZE + 6:
        return None
    datalen = struct.unpack_from("<H", packet, 0x11)[0]
    end = _CIV_HEADER_SIZE + datalen
    if end > len(packet):
        return None
    return packet[_CIV_HEADER_SIZE:end]


class _SetFreqReplyHold:
    """Hold the simulator's processing of one set-frequency (0x05) frame.

    Wraps ``MockIcomRadio._handle_civ_data`` — the simulator's parsed CI-V
    reply funnel — with no production change, the deterministic pattern of
    ``test_split_write_two_clients.py``'s ``_SplitModeFrameHold``. The
    first DATA packet whose CI-V frame writes ``freq`` is received but not
    processed: ``received`` fires at arrival, so the test knows the write
    owns the wire (claimed by the poller, its radio answer pending), and
    the original handler — echo, capture, state, reply — runs only after
    the test sets ``release``. Every other frame passes straight through,
    so polling traffic can never wedge the radio.
    """

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, sim: MockIcomRadio, *, freq: int
    ) -> None:
        self.received = asyncio.Event()
        self._release = asyncio.Event()
        self._held = False
        self._sim = sim
        original = sim._handle_civ_data  # noqa: SLF001

        def held(data: bytes, addr: object, sender_id: int, proto: object) -> None:
            frame = _packet_civ_frame(data)
            if (
                not self._held
                and frame is not None
                and _civ_set_freq_value(frame) == freq
            ):
                self._held = True
                self.received.set()

                async def deliver() -> None:
                    try:
                        await asyncio.wait_for(
                            self._release.wait(), _HOLD_RELEASE_TIMEOUT_S
                        )
                        original(data, addr, sender_id, proto)  # type: ignore[arg-type]
                    except Exception:
                        pass  # a lost test must not wedge teardown

                asyncio.get_running_loop().create_task(deliver())
                return
            original(data, addr, sender_id, proto)  # type: ignore[arg-type]

        monkeypatch.setattr(sim, "_handle_civ_data", held)

    async def wait_received(self) -> None:
        """Bounded wait for the held set-frequency frame to arrive."""
        try:
            await asyncio.wait_for(self.received.wait(), _EVENT_WAIT_S)
        except TimeoutError:
            frames = ", ".join(f.hex(" ") for f in self._sim.civ_frames_received)
            raise AssertionError(
                "the in-flight set-frequency write never reached the simulator; "
                f"frames seen: [{frames}]"
            ) from None

    def release(self) -> None:
        self._release.set()


def _decode_lifecycle_frame(message: dict[str, Any]) -> CommandLifecycleEvent:
    """Decode a wire ``command_lifecycle`` frame via the producer contract.

    The typed decode must re-encode to the exact wire payload: a frame
    whose fields only *look* right after coercion (e.g. a non-string
    ``message``) fails here, before any typed-field assertion runs.
    """
    assert message.get("type") == "command_lifecycle"
    wire = {key: value for key, value in message.items() if key != "type"}
    event = CommandLifecycleEvent.from_dict(wire)
    assert event.to_dict() == wire
    return event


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


def _is_freq_changed(message: dict[str, Any], freq: int) -> bool:
    """True for the broadcast ``freq_changed`` event applying ``freq``."""
    return (
        message.get("type") == "event"
        and message.get("name") == "freq_changed"
        and message.get("data", {}).get("freq") == freq
    )


async def _read_lifecycle_until_freq_changed(
    reader: asyncio.StreamReader, freq: int
) -> list[dict[str, Any]]:
    """Read until the broadcast ``freq_changed`` for ``freq`` arrives.

    Returns every ``command_lifecycle`` frame seen on the way. The
    superseded outcome is queued at replacement time — strictly before the
    latest write completes and its ``freq_changed`` is broadcast — so each
    session's FIFO queue delivers any misrouted lifecycle frame ahead of
    that event. A missing ``freq_changed`` is loud harness trouble, never
    a silent pass.
    """
    deadline = time.monotonic() + _OUTCOME_WAIT_S
    lifecycle: list[dict[str, Any]] = []
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise TimeoutError(
                f"no freq_changed event for {freq} arrived within {_OUTCOME_WAIT_S} s"
            )
        _, payload = await _ws_recv_frame(reader, timeout=remaining)
        message = json.loads(payload)
        if message.get("type") == "command_lifecycle":
            lifecycle.append(message)
        elif _is_freq_changed(message, freq):
            return lifecycle


async def test_ws_tuning_burst_supersede_notifies_issuer_and_writes_latest(
    stack: _Stack,  # noqa: F811  (reuses the imported harness fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim = stack.sim
    # Record inbound CI-V frames: the wire truth the assertions below read.
    sim.capture_civ_frames = True
    # Hold the first write's radio answer at the simulator: deterministic,
    # no response_delay — the write stays in flight until released below.
    hold = _SetFreqReplyHold(monkeypatch, sim, freq=_IN_FLIGHT_FREQ)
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
        # Prove the second client's subscription and socket are live
        # before its silence is ever trusted: the pong answers a frame
        # sent after its subscribe, in order.
        await _ws_send_text(writer2, json.dumps({"type": "ping"}))
        pong = await _ws_read(reader2, lambda message: message.get("type") == "pong")
        assert pong == {"type": "pong"}

        response = await _send_set_freq(
            reader1, writer1, "tuning-inflight", _IN_FLIGHT_FREQ
        )
        assert response["ok"] is True
        assert response["result"] == {"freq": _IN_FLIGHT_FREQ, "receiver": 0}
        # The poller claimed the write and its frame reached the simulator;
        # the held reply keeps it in flight on the wire, no longer queued.
        await hold.wait_received()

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
        # Matched on identity only, then decoded through the producer's
        # typed contract; the assertions below read typed fields.
        outcome_frame = await _ws_read(
            reader1,
            lambda message: (
                message.get("type") == "command_lifecycle"
                and message.get("commandId") == "tuning-replaced"
            ),
            timeout=_OUTCOME_WAIT_S,
        )
        outcome = _decode_lifecycle_frame(outcome_frame)
        assert outcome.command_id == "tuning-replaced"
        assert outcome.state == "superseded"
        assert outcome.source == "websocket"
        assert outcome.message is None
        assert outcome.details == {}

        # Release the held reply: the in-flight write settles and the
        # latest write dispatches right after it. Both surviving writes
        # complete, in wire order — each completion is its freq_changed.
        hold.release()
        for freq in (_IN_FLIGHT_FREQ, _LATEST_FREQ):
            completion = await _ws_read(
                reader1,
                lambda message, freq=freq: _is_freq_changed(message, freq),
                timeout=_OUTCOME_WAIT_S,
            )
            assert completion["data"] == {"freq": freq, "receiver": 0}

        # Wire truth: the in-flight write ran, the latest followed it, and
        # the replaced frequency never reached the radio. (The held write's
        # frame is captured when its deferred processing runs at release —
        # still ahead of the latest write, which the poller only dispatches
        # once the held exchange settles.)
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

        # Only the issuing client gets the lifecycle frame. The second
        # subscribed client — proven live by the ping/pong above — is read
        # through the broadcast freq_changed that closes the run: its queue
        # is FIFO and the superseded outcome was queued long before that
        # event, so any misrouted lifecycle frame shows up ahead of it.
        stray = await _read_lifecycle_until_freq_changed(reader2, _LATEST_FREQ)
        assert stray == []
    finally:
        hold.release()
        for writer in (writer1, writer2):
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
