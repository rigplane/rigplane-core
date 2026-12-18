"""Tests for cw_auto_tune command wiring in ControlHandler."""

from __future__ import annotations

import asyncio
import math
import struct
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import StateStore
from rigplane.dsp.tap_registry import TapRegistry
from rigplane.radio_state import RadioState, ReceiverState
from rigplane.web.handlers.control import ControlHandler

_DEFAULT_RADIO = object()
_UNOBSERVED = object()


def _make_handler(
    *,
    radio_state: RadioState | None = None,
    radio: Any = _DEFAULT_RADIO,
    audio_fft_available: bool = True,
    active_observation: str = "fresh",
    ptt: object = False,
    ptt_stale: bool = False,
) -> ControlHandler:
    """Build a ControlHandler with a fake server and WebSocket."""
    ws = MagicMock(outbound_progress=0)
    ws.send_text = AsyncMock()

    tap_registry = TapRegistry()
    broadcaster = MagicMock()
    broadcaster.release_relay_if_idle = AsyncMock()
    broadcaster._tap_registry = tap_registry
    broadcaster.ensure_relay = AsyncMock()

    command_queue = MagicMock()

    if radio_state is None:
        radio_state = RadioState(
            main=ReceiverState(freq=14_074_000),
            cw_pitch=600,
        )

    state_store = StateStore()
    if active_observation != "missing":
        state_store.apply(
            Observation(
                path=FieldPath.global_("slow_state", "active"),
                value=radio_state.active,
                source=SourceMetadata(source="state_poller", provider="test"),
                timestamp_monotonic=1.0,
                max_age=0.5 if active_observation == "stale" else None,
            )
        )
        if active_observation == "stale":
            state_store.mark_stale_due(now=2.0)
    if ptt is not _UNOBSERVED:
        state_store.apply(
            Observation(
                path=FieldPath.global_("tx_state", "ptt"),
                value=ptt,
                source=SourceMetadata(source="state_poller", provider="test"),
                timestamp_monotonic=1.0,
                max_age=0.5 if ptt_stale else None,
            )
        )
        if ptt_stale:
            state_store.mark_stale_due(now=2.0)

    server = SimpleNamespace(
        _audio_broadcaster=broadcaster,
        _radio_state=radio_state,
        _audio_scope_source=object() if audio_fft_available else None,
        command_queue=command_queue,
        command_state_store=state_store,
    )

    if radio is _DEFAULT_RADIO:
        radio = SimpleNamespace(capabilities={"cw", "audio"}, has_usb_audio=True)

    handler = ControlHandler(
        ws=ws,
        radio=radio,
        server_version="test",
        radio_model="IC-7610",
        server=server,
    )
    return handler


class TestCwAutoTuneWiring:
    """Test cw_auto_tune command dispatch in ControlHandler."""

    async def test_cw_auto_tune_in_commands_set(self) -> None:
        """cw_auto_tune is an RX correction, not a TX-class command."""
        assert "cw_auto_tune" in ControlHandler._COMMANDS
        assert "cw_auto_tune" not in ControlHandler._TX_COMMANDS

    @pytest.mark.parametrize(
        ("radio", "audio_fft_available"),
        [
            (None, True),
            (SimpleNamespace(capabilities={"audio"}, has_usb_audio=True), True),
            (SimpleNamespace(capabilities={"cw"}, has_usb_audio=True), True),
            (SimpleNamespace(capabilities={"cw", "audio"}, has_usb_audio=True), False),
        ],
        ids=("missing-radio", "missing-cw", "missing-audio", "missing-fft"),
    )
    async def test_missing_rx_analysis_prerequisite_rejects_before_side_effects(
        self, radio: Any, audio_fft_available: bool
    ) -> None:
        """CW auto-tune needs CW, RX audio, and an active server FFT source."""
        handler = _make_handler(
            radio=radio,
            audio_fft_available=audio_fft_available,
        )
        registry = MagicMock()
        handler._server._audio_broadcaster._tap_registry = registry

        with (
            patch("rigplane.cw_auto_tuner.CwAutoTuner") as tuner,
            pytest.raises(RuntimeError, match="CW auto-tune requires RX audio FFT"),
        ):
            await handler._cw_auto_tune()

        tuner.return_value.start_collection.assert_not_called()
        registry.register.assert_not_called()
        handler._server._audio_broadcaster.ensure_relay.assert_not_awaited()
        handler._server.command_queue.put.assert_not_called()

    async def test_timeout_returns_not_detected(self) -> None:
        """If no audio arrives within 3s, return detected=None."""
        handler = _make_handler()

        async def _raise_timeout(coro: Any, timeout: float) -> None:
            # Close the Event.wait() coroutine so it isn't left un-awaited.
            coro.close()
            raise asyncio.TimeoutError

        # No audio fed → tuner never fires → timeout
        with patch(
            "rigplane.web.handlers.control.asyncio.wait_for",
            side_effect=_raise_timeout,
        ):
            result = await handler._cw_auto_tune()

        assert result == {"detected": None, "applied": False}

    @pytest.mark.parametrize(
        ("active", "receiver", "expected_freq"),
        [("MAIN", 0, 14_074_050), ("SUB", 1, 7_030_050)],
    )
    async def test_successful_detection_routes_observed_active_receiver(
        self, active: str, receiver: int, expected_freq: int
    ) -> None:
        """Correction source and target are the observed active receiver."""
        handler = _make_handler(
            radio_state=RadioState(
                main=ReceiverState(freq=14_074_000),
                sub=ReceiverState(freq=7_030_000),
                active=active,
                cw_pitch=600,
            ),
        )
        # Patch CwAutoTuner to immediately call the callback with 650 Hz
        with patch("rigplane.cw_auto_tuner.CwAutoTuner") as MockTuner:
            instance = MockTuner.return_value
            instance.feed_audio = MagicMock()
            instance.cancel = MagicMock()

            def fake_start(callback):
                # Immediately call callback to simulate detection
                callback(650)

            instance.start_collection = MagicMock(side_effect=fake_start)

            result = await handler._cw_auto_tune()

        assert result["detected"] == 650
        assert result["cw_pitch"] == 600
        assert result["delta"] == 50
        assert result["applied"] is True

        # Verify frequency was shifted
        q = handler._server.command_queue
        q.put.assert_called_once()
        cmd = q.put.call_args[0][0]
        assert cmd.freq == expected_freq
        assert cmd.receiver == receiver

    @pytest.mark.parametrize(
        ("ptt", "ptt_stale"),
        [
            (True, False),
            (_UNOBSERVED, False),
            (False, True),
            (1, False),
        ],
        ids=("tx", "missing", "stale", "invalid"),
    )
    async def test_correction_now_proceeds_regardless_of_rf_state(
        self, ptt: object, ptt_stale: bool
    ) -> None:
        """MOR-1940: the production behaviour change in this ticket.

        This replaces test_correction_fails_closed_before_frequency_enqueue,
        which pinned the opposite (now-superseded) behaviour: FREQUENCY was
        reclassified DEFER -> tx-safe (both bench radios accept and apply a
        frequency write while keyed).
        The same four not-confirmed-RX cases that used to raise
        ``CommandError`` before enqueuing (TX, missing/unobserved PTT, stale
        PTT, an unmapped PTT value) now enqueue the correction exactly like
        the confirmed-RX case does.
        """
        handler = _make_handler(ptt=ptt, ptt_stale=ptt_stale)
        with patch("rigplane.cw_auto_tuner.CwAutoTuner") as mock_tuner:
            mock_tuner.return_value.start_collection.side_effect = lambda callback: (
                callback(650)
            )

            result = await handler._cw_auto_tune()

        assert result["detected"] == 650
        assert result["applied"] is True
        q = handler._server.command_queue
        q.put.assert_called_once()
        cmd = q.put.call_args[0][0]
        assert cmd.freq == 14_074_050
        assert cmd.receiver == 0

    @pytest.mark.parametrize(
        ("active", "active_observation"),
        [("MAIN", "missing"), ("MAIN", "stale"), ("UNKNOWN", "fresh")],
    )
    async def test_unavailable_active_receiver_rejects_before_side_effects(
        self, active: str, active_observation: str
    ) -> None:
        """Missing, stale, or invalid active-RX evidence fails closed."""
        handler = _make_handler(
            radio_state=RadioState(
                main=ReceiverState(freq=14_074_000),
                sub=ReceiverState(freq=7_030_000),
                active=active,
                cw_pitch=600,
            ),
            active_observation=active_observation,
        )
        registry = MagicMock()
        handler._server._audio_broadcaster._tap_registry = registry

        with patch("rigplane.cw_auto_tuner.CwAutoTuner") as tuner:
            tuner.return_value.start_collection.side_effect = lambda callback: callback(
                None
            )
            with pytest.raises(
                RuntimeError, match="CW auto-tune requires observed active RX"
            ):
                await handler._cw_auto_tune()

        tuner.return_value.start_collection.assert_not_called()
        registry.register.assert_not_called()
        handler._server._audio_broadcaster.ensure_relay.assert_not_awaited()
        handler._server.command_queue.put.assert_not_called()

    async def test_detection_none_returns_not_applied(self) -> None:
        """Detected=None (silence) returns applied=False."""
        handler = _make_handler()

        with patch("rigplane.cw_auto_tuner.CwAutoTuner") as MockTuner:
            instance = MockTuner.return_value
            instance.feed_audio = MagicMock()
            instance.cancel = MagicMock()

            def fake_start(callback):
                callback(None)

            instance.start_collection = MagicMock(side_effect=fake_start)

            result = await handler._cw_auto_tune()

        assert result == {"detected": None, "applied": False}

    async def test_small_delta_not_applied(self) -> None:
        """Delta <= 5 Hz does not shift frequency."""
        handler = _make_handler(
            radio_state=RadioState(
                main=ReceiverState(freq=7_030_000),
                cw_pitch=600,
            ),
        )

        with patch("rigplane.cw_auto_tuner.CwAutoTuner") as MockTuner:
            instance = MockTuner.return_value
            instance.feed_audio = MagicMock()
            instance.cancel = MagicMock()

            def fake_start(callback):
                callback(603)  # delta = 3 Hz, below threshold

            instance.start_collection = MagicMock(side_effect=fake_start)

            result = await handler._cw_auto_tune()

        assert result["detected"] == 603
        assert result["delta"] == 3
        assert result["applied"] is False
        handler._server.command_queue.put.assert_not_called()

    @pytest.mark.parametrize("cw_pitch", [0, -1], ids=("unset", "unusable"))
    async def test_unobserved_pitch_returns_unknown_without_retune(
        self, cw_pitch: int
    ) -> None:
        """MOR-2482: an unobserved CW pitch must not fabricate a 600 Hz default.

        Response contract for the unknown case, pinned here: the existing
        keys stay present, ``cw_pitch`` and ``delta`` are ``None``,
        ``applied`` is ``False``, and ``reason`` states the pitch is
        unknown. No ``SetFreq`` is queued and the profile is not consulted.
        """
        handler = _make_handler(
            radio_state=RadioState(
                main=ReceiverState(freq=14_074_000),
                cw_pitch=cw_pitch,
            ),
        )

        with patch("rigplane.cw_auto_tuner.CwAutoTuner") as MockTuner:
            instance = MockTuner.return_value
            instance.feed_audio = MagicMock()
            instance.cancel = MagicMock()
            # 650 Hz against the fabricated 600 Hz default used to shift the
            # VFO by +50 Hz; with the pitch unobserved nothing may move.
            instance.start_collection = MagicMock(side_effect=lambda cb: cb(650))

            result = await handler._cw_auto_tune()

        assert result == {
            "detected": 650,
            "cw_pitch": None,
            "delta": None,
            "applied": False,
            "reason": "cw_pitch_unknown",
        }
        handler._server.command_queue.put.assert_not_called()

    async def test_observed_pitch_retunes_exactly_as_before(self) -> None:
        """MOR-2482: with an observed pitch the correction is unchanged."""
        handler = _make_handler(
            radio_state=RadioState(
                main=ReceiverState(freq=14_074_000),
                cw_pitch=750,
            ),
        )

        with patch("rigplane.cw_auto_tuner.CwAutoTuner") as MockTuner:
            instance = MockTuner.return_value
            instance.feed_audio = MagicMock()
            instance.cancel = MagicMock()
            instance.start_collection = MagicMock(side_effect=lambda cb: cb(650))

            result = await handler._cw_auto_tune()

        assert result == {
            "detected": 650,
            "cw_pitch": 750,
            "delta": -100,
            "applied": True,
        }
        q = handler._server.command_queue
        q.put.assert_called_once()
        cmd = q.put.call_args[0][0]
        assert cmd.freq == 14_073_900
        assert cmd.receiver == 0

    async def test_no_server_raises(self) -> None:
        """Raises RuntimeError when server is None."""
        ws = MagicMock(outbound_progress=0)
        ws.send_text = AsyncMock()
        handler = ControlHandler(
            ws=ws,
            radio=MagicMock(),
            server_version="test",
            radio_model="IC-7610",
            server=None,
        )
        with pytest.raises(RuntimeError, match="server not available"):
            await handler._cw_auto_tune()

    async def test_tap_is_unregistered_on_success(self) -> None:
        """Tap handle is removed from registry after detection."""
        handler = _make_handler()
        registry = handler._server._audio_broadcaster._tap_registry

        with patch("rigplane.cw_auto_tuner.CwAutoTuner") as MockTuner:
            instance = MockTuner.return_value
            instance.feed_audio = MagicMock()
            instance.cancel = MagicMock()

            def fake_start(callback):
                callback(700)

            instance.start_collection = MagicMock(side_effect=fake_start)

            await handler._cw_auto_tune()

        # Registry should have no active taps after completion
        assert not registry.active

    async def test_tap_is_unregistered_on_timeout(self) -> None:
        """Tap handle is removed from registry even on timeout."""
        handler = _make_handler()
        registry = handler._server._audio_broadcaster._tap_registry

        async def _raise_timeout(coro: Any, timeout: float) -> None:
            # Close the Event.wait() coroutine so it isn't left un-awaited.
            coro.close()
            raise asyncio.TimeoutError

        with patch(
            "rigplane.web.handlers.control.asyncio.wait_for",
            side_effect=_raise_timeout,
        ):
            await handler._cw_auto_tune()

        assert not registry.active

    async def test_ensure_relay_called(self) -> None:
        """ensure_relay is called so audio flows to the tap."""
        handler = _make_handler()

        with patch("rigplane.cw_auto_tuner.CwAutoTuner") as MockTuner:
            instance = MockTuner.return_value
            instance.feed_audio = MagicMock()
            instance.cancel = MagicMock()

            def fake_start(callback):
                callback(700)

            instance.start_collection = MagicMock(side_effect=fake_start)

            await handler._cw_auto_tune()

        handler._server._audio_broadcaster.ensure_relay.assert_awaited_once()


def _tone(period_samples: float, samples: int = 9600) -> list[int]:
    return [
        int(8000 * math.sin(2 * math.pi * index / period_samples))
        for index in range(samples)
    ]


def _stereo(left: list[int], right: list[int]) -> bytes:
    """Interleaved stereo s16le: L = MAIN, R = SUB (the stereo contract)."""
    return struct.pack(
        f"<{2 * len(left)}h", *(value for pair in zip(left, right) for value in pair)
    )


def _tone_hz(pcm: bytes) -> int:
    """The single tone of mono s16le PCM at 48 kHz, from its zero crossings."""
    values = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    crossings = sum(1 for a, b in zip(values, values[1:]) if (a < 0) != (b < 0))
    return round(crossings / (2 * len(values)) * 48_000)


class TestCwAutoTuneReadsItsReceiver:
    """MOR-5865: the tuner reads the channel of the receiver it corrects."""

    @pytest.mark.parametrize(
        ("active", "detected", "applied_freq"),
        [("SUB", 600, None), ("MAIN", 900, 14_074_300)],
        ids=("sub-active", "main-active"),
    )
    async def test_the_tap_selects_the_channel_of_the_active_receiver(
        self, active: str, detected: int, applied_freq: int | None
    ) -> None:
        """900 Hz on MAIN, 600 Hz on SUB, pitch 600.

        With SUB active the tuner reads SUB: its station is on the pitch, so
        nothing is written — MAIN's 900 Hz used to queue a +300 Hz write to
        SUB. With MAIN active MAIN's tone is corrected as before.
        """
        handler = _make_handler(
            radio_state=RadioState(
                main=ReceiverState(freq=14_074_000),
                sub=ReceiverState(freq=7_030_000),
                active=active,
                cw_pitch=600,
            )
        )
        registry = handler._server._audio_broadcaster._tap_registry
        callbacks: list = []
        with patch("rigplane.cw_auto_tuner.CwAutoTuner") as MockTuner:
            instance = MockTuner.return_value
            instance.cancel = MagicMock()
            # The tuner reports the tone of the bytes the registry hands it.
            instance.feed_audio = MagicMock(
                side_effect=lambda pcm: callbacks[0](_tone_hz(pcm))
            )
            instance.start_collection = MagicMock(
                side_effect=lambda callback: callbacks.append(callback)
            )
            task = asyncio.create_task(handler._cw_auto_tune())
            while not callbacks:
                await asyncio.sleep(0)
            registry.feed(_stereo(_tone(48_000 / 900), _tone(80)), channels=2)
            # The callback has fired: the handler finishes without a timeout.
            result = await task
        # Zero crossings over 0.2 s count the tone to within a hertz or two.
        assert result["detected"] == pytest.approx(detected, abs=2)
        queue = handler._server.command_queue
        if applied_freq is None:
            assert result["applied"] is False
            queue.put.assert_not_called()
            return
        assert result["applied"] is True
        queue.put.assert_called_once()
        command = queue.put.call_args[0][0]
        assert command.receiver == 0
        assert command.freq == pytest.approx(applied_freq, abs=3)
