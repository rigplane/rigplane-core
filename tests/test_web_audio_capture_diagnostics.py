"""Safe microphone reports reuse audio_stats; no radio/capture is invoked."""

import asyncio
import json
import logging
import math

import pytest

from rigplane.web.handlers.audio import AudioBroadcaster, AudioHandler
from test_web_audio_link_quality import PLAYBACK, _make_radio, _make_ws


@pytest.mark.parametrize(
    "category",
    [
        "NotAllowedError",
        "NotFoundError",
        "NotReadableError",
        "OverconstrainedError",
        "AbortError",
        "SecurityError",
        "InvalidStateError",
        "TypeError",
        "unknown",
    ],
)
async def test_capture_category_is_retained_and_logged_without_identity(
    category, caplog
):
    radio, _ = _make_radio()
    broadcaster = AudioBroadcaster(radio)
    handler = AudioHandler(_make_ws(), radio, broadcaster)
    await handler._start_rx()
    with caplog.at_level(logging.DEBUG, logger="rigplane.web.handlers.audio"):
        for _ in range(2):
            await handler._handle_control(
                {
                    "type": "audio_stats",
                    "microphoneCaptureError": category,
                    "deviceId": "private-device",
                    "message": "private-exception",
                }
            )
    expected = {"schemaVersion": 1, "lastFailureCategory": category}
    assert broadcaster.capture_diagnostics() == expected
    assert sum("microphone capture rejected" in r.message for r in caplog.records) == 1
    assert category in caplog.text
    assert "private" not in caplog.text + json.dumps(expected)
    assert handler._tx_active is False
    await handler._stop_rx()
    assert broadcaster.capture_diagnostics() == expected  # survives disconnect
    expected["lastFailureCategory"] = "private"
    assert broadcaster.capture_diagnostics()["lastFailureCategory"] == category


@pytest.mark.parametrize(
    "value", [None, "private-device", "NotFoundError\nprivate", {}, [], 1, True]
)
def test_invalid_or_legacy_reports_cannot_overwrite_retained_failure(value):
    broadcaster = AudioBroadcaster(None)
    queue = asyncio.Queue()
    broadcaster._clients[id(queue)] = queue
    broadcaster.record_client_stats(
        queue, {"microphoneCaptureError": "NotReadableError"}
    )
    broadcaster.record_client_stats(queue, {"microphoneCaptureError": value})
    broadcaster.record_client_stats(queue, {"underruns": 0})
    assert broadcaster.capture_diagnostics() == {
        "schemaVersion": 1,
        "lastFailureCategory": "NotReadableError",
    }


async def test_silent_while_fed_flag_is_latched_and_logged_once_per_session(caplog):
    """MOR-4740: the client's ``rxSilentWhileFed`` flag rides ``audio_stats``;
    the server latches it into playback diagnostics (the audio section of the
    retained runtime diagnostics) and logs one allowlisted, identity-free
    line per session — the same support-bundle path as the capture line."""
    radio, _ = _make_radio()
    broadcaster = AudioBroadcaster(radio)
    handler = AudioHandler(_make_ws(), radio, broadcaster)
    await handler._start_rx()
    with caplog.at_level(logging.DEBUG, logger="rigplane.web.handlers.audio"):
        for _ in range(3):
            await handler._handle_control(
                {
                    "type": "audio_stats",
                    "rxSilentWhileFed": True,
                    "deviceId": "private-device",
                    "message": "private-exception",
                }
            )
    assert (
        sum("playback silent while frames arrive" in r.message for r in caplog.records)
        == 1
    )
    assert "private" not in caplog.text
    assert broadcaster.playback_diagnostics()["rxSilentWhileFed"] is True
    await handler._stop_rx()
    # Latched for the process lifetime, like the capture failure category.
    assert broadcaster.playback_diagnostics()["rxSilentWhileFed"] is True


@pytest.mark.parametrize("value", [None, False, "true", "private", 1, 0, 1.0, {}, []])
def test_silent_while_fed_invalid_or_legacy_reports_do_not_latch(value):
    broadcaster = AudioBroadcaster(None)
    queue = asyncio.Queue()
    broadcaster._clients[id(queue)] = queue
    broadcaster.record_client_stats(queue, {"rxSilentWhileFed": value})
    assert broadcaster.playback_diagnostics()["rxSilentWhileFed"] is False


def test_no_report_and_unsubscribed_report_do_not_invent_failure():
    broadcaster = AudioBroadcaster(None)
    broadcaster.record_client_stats(
        asyncio.Queue(), {"microphoneCaptureError": "NotAllowedError"}
    )
    assert broadcaster.capture_diagnostics() == {
        "schemaVersion": 1,
        "lastFailureCategory": None,
    }


# ---------------------------------------------------------------------------
# MOR-5732: the rxSession no-silent-failure record — retention, deduped
# support-bundle log lines, and whole-field rejection of anything outside
# the closed vocabulary.
# ---------------------------------------------------------------------------

RX_SESSION = {
    "schemaVersion": 1,
    "attach": {
        "contextState": "running",
        "sampleRate": 48000,
        "sinkSelection": "supported",
        "sinkClass": "non_default",
    },
    "recentStops": [
        {
            "seq": 1,
            "originator": "user_toggle",
            "contextState": "running",
            "sampleRate": 48000,
            "resumeOutcome": "not_attempted",
            "lastResumeError": None,
            "receivedFrames": 857,
            "validFrames": 857,
            "decodedFrames": 857,
            "scheduledFrames": 0,
            "droppedFrames": 0,
            "suspendedDrops": 857,
            "underruns": 0,
        }
    ],
    "stopCount": 1,
}


async def test_rx_session_record_is_retained_and_logged_once_per_event(caplog):
    """The attach line and every stop record log once per connection (stops
    deduped by seq) — the same support-bundle path as the capture line."""
    radio, _ = _make_radio()
    broadcaster = AudioBroadcaster(radio)
    handler = AudioHandler(_make_ws(), radio, broadcaster)
    await handler._start_rx()
    with caplog.at_level(logging.DEBUG, logger="rigplane.web.handlers.audio"):
        for _ in range(3):
            await handler._handle_control(
                {
                    "type": "audio_stats",
                    "rxSession": RX_SESSION,
                    "deviceId": "private-device",
                    "message": "private-exception",
                }
            )
        # A second stop with a new seq logs; the repeated ring entry does not.
        later = {
            **RX_SESSION,
            "stopCount": 2,
            "recentStops": [
                RX_SESSION["recentStops"][0],
                {
                    **RX_SESSION["recentStops"][0],
                    "seq": 2,
                    "originator": "server_refusal",
                    "contextState": "closed",
                },
            ],
        }
        await handler._handle_control({"type": "audio_stats", "rxSession": later})
    assert sum("playback attached" in r.message for r in caplog.records) == 1
    stops = [r for r in caplog.records if "audio stopped" in r.message]
    assert len(stops) == 2
    assert "originator=user_toggle" in caplog.text
    assert "originator=server_refusal" in caplog.text
    assert "sink=non_default" in caplog.text
    assert "private" not in caplog.text
    retained = broadcaster.client_link_quality(handler._frame_queue)
    assert retained["rxSession"]["stopCount"] == 2
    assert "private" not in json.dumps(retained)
    await handler._stop_rx()


@pytest.mark.parametrize(
    "session",
    [
        # Free text or anything outside the closed vocabularies drops the
        # whole field; the playback report alongside survives.
        {**RX_SESSION, "recentStops": [
            {**RX_SESSION["recentStops"][0], "originator": "private text"}]},
        {**RX_SESSION, "recentStops": [
            {**RX_SESSION["recentStops"][0], "originator": "user toggle"}]},
        {**RX_SESSION, "attach": {**RX_SESSION["attach"], "sinkClass": "private-device"}},
        {**RX_SESSION, "attach": {**RX_SESSION["attach"], "label": "private"}},
        {**RX_SESSION, "attach": {**RX_SESSION["attach"], "sampleRate": math.inf}},
        {**RX_SESSION, "recentStops": [{**RX_SESSION["recentStops"][0], "seq": -1}]},
        {**RX_SESSION, "recentStops": [
            {**RX_SESSION["recentStops"][0], "receivedFrames": 2**32}]},
        {**RX_SESSION, "recentStops": [
            {**RX_SESSION["recentStops"][0], "sinkId": "private-device"}]},
        {**RX_SESSION, "recentStops": [
            {**RX_SESSION["recentStops"][0], "resumeOutcome": "rejected"}]},
        {**RX_SESSION, "recentStops": [RX_SESSION["recentStops"][0]] * 5},
        {**RX_SESSION, "stopCount": True},
        {**RX_SESSION, "stopCount": -1},
        {**RX_SESSION, "schemaVersion": 2},
        {"schemaVersion": 1, "attach": None, "recentStops": "private", "stopCount": 0},
        {"schemaVersion": 1, "attach": None, "recentStops": [], "stopCount": 0,
         "device": "private"},
    ],
)
def test_invalid_rx_session_is_dropped_whole_without_touching_playback(session):
    broadcaster = AudioBroadcaster(None)
    queue = asyncio.Queue()
    broadcaster._clients[id(queue)] = queue
    broadcaster.record_client_stats(
        queue, {"rxSession": session, "playback": dict(PLAYBACK)}
    )
    snapshot = broadcaster.client_link_quality(queue)
    assert "rxSession" not in snapshot
    assert snapshot["playback"] == PLAYBACK
    assert "private" not in json.dumps(snapshot)
    assert broadcaster.playback_diagnostics()["clientSessions"] == []


def test_rx_session_reaches_client_sessions_bounded_and_detached():
    broadcaster = AudioBroadcaster(None)
    queues = [asyncio.Queue() for _ in range(10)]
    for queue in queues:
        broadcaster._clients[id(queue)] = queue
        broadcaster.record_client_stats(queue, {"rxSession": RX_SESSION})
    snapshot = broadcaster.playback_diagnostics()
    assert snapshot["clientSessions"] == [RX_SESSION] * 8
    # Detached export: mutating the snapshot must not touch retained state.
    snapshot["clientSessions"][0]["attach"]["sinkClass"] = "private"
    assert (
        broadcaster.playback_diagnostics()["clientSessions"][0]["attach"]["sinkClass"]
        == "non_default"
    )
