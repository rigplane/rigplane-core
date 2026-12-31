"""Tests for audio transport EPIPE-storm watchdog (GH#942).

Verifies:
- Audio error count exceeding the threshold triggers audio-only recovery.
- The error count does not grow unbounded after recovery (new transport starts at 0).
- The watchdog exits cleanly when the radio disconnects.
- The watchdog skips checks when no audio transport is active.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from rigplane.runtime import radio_reconnect


# ---------------------------------------------------------------------------
# Minimal stubs
# ---------------------------------------------------------------------------


class _FakeTransport:
    """Minimal IcomTransport stand-in."""

    def __init__(self, error_count: int = 0) -> None:
        self._udp_error_count = error_count
        self.send_seq = 0
        self.rx_packet_count = 0
        self.disconnected = False

    async def disconnect(self) -> None:
        self.disconnected = True


class _FakeAudioStream:
    def __init__(self) -> None:
        self.stopped_rx = False
        self.stopped_tx = False

    async def stop_rx(self) -> None:
        self.stopped_rx = True

    async def stop_tx(self) -> None:
        self.stopped_tx = True


class _FakeAudioRuntime:
    def __init__(self) -> None:
        self.snapshot = MagicMock(name="snapshot")
        self.recovered = False

    def capture_snapshot(self):
        return self.snapshot

    async def recover(self, snapshot) -> None:
        self.recovered = True


class _FakeRadio:
    """Minimal IcomRadio stand-in for watchdog tests."""

    def __init__(self, *, connected: bool = True) -> None:
        self._connected = connected
        self._audio_transport: _FakeTransport | None = None
        self._audio_stream: _FakeAudioStream | None = None
        self._auto_recover_audio = True
        self._audio_runtime = _FakeAudioRuntime()
        self._audio_resume_seq: int | None = None
        self._rebuild_resume_seqs: list[int | None] = []
        self._ensure_audio_calls: int = 0
        self._ensure_audio_exception: Exception | None = None
        self._audio_tx_admission_lock = asyncio.Lock()

    async def _ensure_audio_transport(self) -> None:
        # The real rebuild restores ``_audio_resume_seq``; capture the
        # number this rebuild saw.
        self._rebuild_resume_seqs.append(self._audio_resume_seq)
        self._ensure_audio_calls += 1
        if self._ensure_audio_exception is not None:
            raise self._ensure_audio_exception
        # Simulate fresh transport (error_count starts at 0)
        self._audio_transport = _FakeTransport(error_count=0)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_THRESHOLD = radio_reconnect._AUDIO_ERROR_THRESHOLD


async def _run_watchdog_n_ticks(
    radio: _FakeRadio,
    n: int,
    *,
    sleep_side_effect=None,
) -> None:
    """Run audio_error_watchdog_loop for exactly n sleep ticks then cancel."""
    tick = 0

    async def fake_sleep(_interval: float) -> None:
        nonlocal tick
        tick += 1
        if tick > n:
            raise asyncio.CancelledError
        if sleep_side_effect:
            await sleep_side_effect(tick)

    with patch(
        "rigplane.runtime.radio_reconnect.asyncio.sleep", side_effect=fake_sleep
    ):
        try:
            await radio_reconnect.audio_error_watchdog_loop(radio)  # type: ignore[arg-type]
        except asyncio.CancelledError:
            pass


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestAudioWatchdogNoTransport:
    """Watchdog with no audio transport active."""

    @pytest.mark.asyncio
    async def test_skips_when_no_audio_transport(self) -> None:
        radio = _FakeRadio()
        radio._audio_transport = None

        await _run_watchdog_n_ticks(radio, 3)

        # No recovery attempted
        assert radio._ensure_audio_calls == 0

    @pytest.mark.asyncio
    async def test_exits_cleanly_on_disconnect(self) -> None:
        radio = _FakeRadio(connected=False)
        radio._audio_transport = _FakeTransport(error_count=0)

        # Should exit without recovery
        await _run_watchdog_n_ticks(radio, 1)
        assert radio._ensure_audio_calls == 0


class TestAudioWatchdogBelowThreshold:
    """Error counts below threshold should not trigger recovery."""

    @pytest.mark.asyncio
    async def test_no_recovery_below_threshold(self) -> None:
        radio = _FakeRadio()
        radio._audio_transport = _FakeTransport(error_count=_THRESHOLD - 1)

        await _run_watchdog_n_ticks(radio, 2)

        assert radio._ensure_audio_calls == 0

    @pytest.mark.asyncio
    async def test_exactly_at_threshold_triggers_recovery(self) -> None:
        radio = _FakeRadio()
        radio._audio_transport = _FakeTransport(error_count=_THRESHOLD)
        radio._audio_stream = _FakeAudioStream()
        old_stream = radio._audio_stream

        await _run_watchdog_n_ticks(radio, 2)

        assert radio._ensure_audio_calls == 1
        assert old_stream.stopped_rx
        assert old_stream.stopped_tx


class TestAudioWatchdogRecovery:
    """EPIPE storm triggers teardown and reconnect of audio transport."""

    @pytest.mark.asyncio
    async def test_tears_down_old_transport(self) -> None:
        radio = _FakeRadio()
        old_transport = _FakeTransport(error_count=_THRESHOLD + 100)
        radio._audio_transport = old_transport

        await _run_watchdog_n_ticks(radio, 2)

        assert old_transport.disconnected

    @pytest.mark.asyncio
    async def test_reconnects_audio_transport(self) -> None:
        radio = _FakeRadio()
        radio._audio_transport = _FakeTransport(error_count=_THRESHOLD + 10)

        await _run_watchdog_n_ticks(radio, 2)

        assert radio._ensure_audio_calls == 1

    @pytest.mark.asyncio
    async def test_new_transport_starts_at_zero_errors(self) -> None:
        radio = _FakeRadio()
        radio._audio_transport = _FakeTransport(error_count=_THRESHOLD + 50)

        await _run_watchdog_n_ticks(radio, 2)

        # _ensure_audio_transport installs a fresh transport with error_count=0
        assert radio._audio_transport is not None
        assert radio._audio_transport._udp_error_count == 0

    @pytest.mark.asyncio
    async def test_stream_stopped_before_reconnect(self) -> None:
        radio = _FakeRadio()
        radio._audio_transport = _FakeTransport(error_count=_THRESHOLD)
        stream = _FakeAudioStream()
        radio._audio_stream = stream

        await _run_watchdog_n_ticks(radio, 2)

        assert stream.stopped_rx
        assert stream.stopped_tx

    @pytest.mark.asyncio
    async def test_restores_streams_via_audio_runtime(self) -> None:
        radio = _FakeRadio()
        radio._audio_transport = _FakeTransport(error_count=_THRESHOLD)

        await _run_watchdog_n_ticks(radio, 2)

        assert radio._audio_runtime.recovered

    @pytest.mark.asyncio
    async def test_recovery_records_packet_numbering_for_rebuild(self) -> None:
        """The rebuild sees the recorded packet number.

        The audio transport torn down by the recovery ran on a session the
        radio still holds, so the watchdog must record its ``send_seq``
        before the ``_ensure_audio_transport`` rebuild: the fake captures
        the value each rebuild saw, and the one rebuild of this recovery
        must have seen the torn-down transport's number (mirrors the CI-V
        continuity fix).
        """
        radio = _FakeRadio()
        old_transport = _FakeTransport(error_count=_THRESHOLD)
        old_transport.send_seq = 2543
        radio._audio_transport = old_transport

        await _run_watchdog_n_ticks(radio, 2)

        assert radio._rebuild_resume_seqs == [2543]
        assert radio._audio_resume_seq == 2543

    @pytest.mark.asyncio
    async def test_no_restore_when_auto_recover_disabled(self) -> None:
        radio = _FakeRadio()
        radio._auto_recover_audio = False
        radio._audio_transport = _FakeTransport(error_count=_THRESHOLD)

        await _run_watchdog_n_ticks(radio, 2)

        assert not radio._audio_runtime.recovered

    @pytest.mark.asyncio
    async def test_watchdog_continues_after_recovery(self) -> None:
        """After recovery, watchdog keeps monitoring (doesn't exit)."""
        radio = _FakeRadio()
        radio._audio_transport = _FakeTransport(error_count=_THRESHOLD)

        # Run 4 ticks — should recover on tick 1 and keep going
        await _run_watchdog_n_ticks(radio, 4)

        # Should have reconnected once (on tick 1), then kept checking
        assert radio._ensure_audio_calls == 1

    @pytest.mark.asyncio
    async def test_recovery_failure_does_not_crash_watchdog(self) -> None:
        """A failing _ensure_audio_transport is logged but doesn't crash the loop."""
        radio = _FakeRadio()
        radio._audio_transport = _FakeTransport(error_count=_THRESHOLD)
        radio._ensure_audio_exception = OSError("connect failed")

        await _run_watchdog_n_ticks(radio, 2)
        # Should not raise

    @pytest.mark.asyncio
    async def test_teardown_holds_tx_admission_lock(self) -> None:
        """The watchdog teardown must hold the TX admission lock (MOR-6892).

        ``stop_rx`` makes the stream IDLE while the slot still names it;
        a ``start_tx`` in that window would re-arm held RX demand on the
        dying stream, which then waits forever. The whole teardown
        (stream stops, transport disconnect, slot clears) must run under
        ``_audio_tx_admission_lock``; the rebuild runs after the release.
        """
        radio = _FakeRadio()
        radio._audio_transport = _FakeTransport(error_count=_THRESHOLD)
        radio._audio_stream = _FakeAudioStream()
        observed: dict[str, bool] = {}

        stream = radio._audio_stream
        original_stop_rx = stream.stop_rx
        original_stop_tx = stream.stop_tx

        async def stop_rx() -> None:
            observed["stop_rx"] = radio._audio_tx_admission_lock.locked()
            await original_stop_rx()

        async def stop_tx() -> None:
            observed["stop_tx"] = radio._audio_tx_admission_lock.locked()
            await original_stop_tx()

        stream.stop_rx = stop_rx  # type: ignore[method-assign]
        stream.stop_tx = stop_tx  # type: ignore[method-assign]

        transport = radio._audio_transport
        original_disconnect = transport.disconnect

        async def disconnect() -> None:
            observed["disconnect"] = radio._audio_tx_admission_lock.locked()
            await original_disconnect()

        transport.disconnect = disconnect  # type: ignore[method-assign]

        original_ensure = radio._ensure_audio_transport

        async def ensure() -> None:
            observed["ensure"] = radio._audio_tx_admission_lock.locked()
            await original_ensure()

        radio._ensure_audio_transport = ensure  # type: ignore[method-assign]

        await _run_watchdog_n_ticks(radio, 1)

        assert observed == {
            "stop_rx": True,
            "stop_tx": True,
            "disconnect": True,
            "ensure": False,
        }


class TestAudioWatchdogDisconnectDuringRecovery:
    """Radio disconnects while recovery is in flight."""

    @pytest.mark.asyncio
    async def test_aborts_recovery_on_disconnect(self) -> None:
        radio = _FakeRadio()
        radio._audio_transport = _FakeTransport(error_count=_THRESHOLD)

        original_ensure = radio._ensure_audio_transport

        async def disconnect_then_ensure() -> None:
            radio._connected = False
            await original_ensure()

        radio._ensure_audio_transport = disconnect_then_ensure  # type: ignore[method-assign]

        await _run_watchdog_n_ticks(radio, 2)
        # Should not recover (disconnected before reconnect)
        assert not radio._audio_runtime.recovered
