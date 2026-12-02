"""MOR-5193: LAN audio keepalive + shared anti-flap mechanics.

Two independent fixes, pinned here on two radio families — the default
IC-7610-like personality and the G7250 wfview personality
(``substream_discovery="ping"``):

1. **TX silence keepalive (the cause fix).** The client now streams
   silence audio DATA frames at the audio cadence whenever the audio
   stream is open and no real TX flows — the documented wfview client
   behaviour ("both ends of the audio connection (wfview and radio) are
   sending around 1 KB packets EVERY 20ms" — wfview forum, behavioural
   reference only). A wfview-protocol audio server (Xiegu G7250 "wfview
   mode") stops the RX stream seconds after the client's last audio DATA
   frame; genuine Icom firmware keeps the stream session-scoped and sees
   exactly the reference client's traffic.

2. **Anti-flap (independent of the cause).** Any datagram on the audio
   socket is a second liveness stamp (``IcomTransport.last_rx_datagram_
   monotonic``): an open-but-silent wire caps the repair episode at ONE
   re-open, then FAILED with the Retry surface retained. A repair episode
   closes only on SUSTAINED audio (≥ ``_LAN_AUDIO_SILENCE_SUSTAINED_
   FRAMES`` real frames) — isolated trickle frames neither stop a running
   repair nor refund a spent budget.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from rigplane.audio import AudioPacket
from rigplane.audio.lan_stream import (
    MAX_AUDIO_PAYLOAD,
    TX_IDENT,
    TX_KEEPALIVE_PERIOD_S,
    AudioCodec,
    AudioState,
    AudioStream,
    parse_audio_packet,
)
from rigplane.core.exceptions import ConnectionError as CoreConnectionError
from rigplane.runtime._audio_recovery import AudioRecoveryState
from rigplane.testing.timing import VirtualClock, await_until
from scripts.soak import soak_driver

from test_audio_only_death_repair import (
    _SANITY_FIRST_FRAME_S,
    _drive_rx_silent,
    _kill_client_audio_only,
    _next_frame_or_none,
    _spy_method,
)

pytestmark = pytest.mark.timeout(90)

_PCM_SILENCE = b"\x00"


async def _first_frames(radio: object, name: str = "web-audio") -> object:
    """Subscribe RX and wait for the first real frame (stream sanity)."""
    sub = await radio.audio_session.subscribe_rx(name)  # type: ignore[union-attr]
    assert await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S) is not None
    return sub


# ---------------------------------------------------------------------------
# Anti-flap: dead wire → one re-open → FAILED (both radio families)
# ---------------------------------------------------------------------------


async def _wire_dead_one_reopen_then_failed(stack: object) -> None:
    """The shared assertion body for both personalities.

    With the audio port answering NOTHING (no RX data, no ping replies, no
    handshake), the episode budget is one re-open: the sender is gone and
    local rebuilds cannot make it send. FAILED fires once and the session
    retains the restore failure (the UI Retry surface), with no flap.
    """
    radio = stack.radio  # type: ignore[attr-defined]
    sim = stack.sim  # type: ignore[attr-defined]
    session = radio.audio_session
    recovery: list[AudioRecoveryState] = []
    radio._on_audio_recovery = recovery.append  # noqa: SLF001

    sub = await _first_frames(radio)
    teardown_calls, restore = _spy_method(radio, "_teardown_audio_transport")
    try:
        sim.audio_port_silence(0.0, 3600.0)  # the port answers NOTHING now
        await _drive_rx_silent(radio)

        assert await await_until(
            lambda: (
                radio._audio_silence_repair_task is None  # noqa: SLF001
                and recovery == [AudioRecoveryState.FAILED]
            ),
            timeout=30.0,
            description="one re-open round, then FAILED",
        )
        assert len(teardown_calls) == 1, (
            f"a dead wire got {len(teardown_calls)} re-open rounds, expected 1"
        )
        assert session.rx_restore_failed is True, "Retry surface not retained"

        # No flap: past every backoff window there are no further attempts.
        async with VirtualClock.on_running_loop() as clock:
            await clock.elapse(10.0)
        assert len(teardown_calls) == 1
        assert recovery == [AudioRecoveryState.FAILED]
    finally:
        restore()
        await sub.release()


async def test_wire_dead_audio_port_one_reopen_then_failed_ic7610() -> None:
    """IC-7610-like personality: dead audio wire → 1 re-open → FAILED."""
    stack = await soak_driver._start_simulator_stack()
    try:
        await _wire_dead_one_reopen_then_failed(stack)
    finally:
        await stack.aclose()


async def test_wire_dead_audio_port_one_reopen_then_failed_g7250_wfview() -> None:
    """G7250 wfview personality: dead audio wire → 1 re-open → FAILED."""
    stack = await soak_driver._start_simulator_stack(
        model="G7250", substream_discovery="ping"
    )
    try:
        await _wire_dead_one_reopen_then_failed(stack)
    finally:
        await stack.aclose()


# ---------------------------------------------------------------------------
# Anti-flap: wire alive but frameless → the full rebuild path (no cap-1)
# ---------------------------------------------------------------------------


async def test_wire_alive_frame_dead_runs_normal_rebuild(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Datagrams flowing while no frame decodes is a LOCAL wedge: the repair
    rebuilds the leg (full budget, no dead-wire cap) and recovers."""
    stack = await soak_driver._start_simulator_stack()
    try:
        radio = stack.radio
        session = radio.audio_session
        recovery: list[AudioRecoveryState] = []
        radio._on_audio_recovery = recovery.append  # noqa: SLF001

        sub = await _first_frames(radio)
        assert session.rx_demand > 0
        bus = radio.audio_bus
        on_packet = bus._on_opus_packet  # noqa: SLF001
        gate_open = False

        def gate_frames(packet: AudioPacket | None) -> None:
            # Datagrams keep arriving (the transport stamps wire liveness);
            # the bus never sees a decodable frame.
            if gate_open:
                on_packet(packet)

        monkeypatch.setattr(bus, "_on_opus_packet", gate_frames)
        teardown_calls, restore = _spy_method(radio, "_teardown_audio_transport")
        try:
            await _drive_rx_silent(radio)
            # A successful round ends its own task (MOR-4214); with the wire
            # alive the rebuild runs and NO dead-wire cap fires.
            assert await await_until(
                lambda: (
                    len(teardown_calls) >= 1
                    and radio._audio_silence_repair_task is None  # noqa: SLF001
                ),
                timeout=15.0,
                description="the rebuild ran while the wire stayed alive",
            )
            assert recovery == [], "a live wire went to FAILED"
            assert radio._audio_silence_repair_attempts == 1  # noqa: SLF001
            # The wedge clears: frames flow again, sustained audio closes
            # the episode (watchdog rx_resumed → budget reset).
            gate_open = True
            assert await _next_frame_or_none(sub, 5.0) is not None
            assert await await_until(
                lambda: radio._audio_silence_repair_attempts == 0,  # noqa: SLF001
                timeout=8.0,
                description="sustained frames closed the episode",
            )
            assert recovery == []
        finally:
            restore()
        await sub.release()
    finally:
        await stack.aclose()


# ---------------------------------------------------------------------------
# Anti-flap: trickle frames do not close the episode
# ---------------------------------------------------------------------------


async def test_trickle_frames_do_not_close_repair_episode(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Isolated frames mid-episode change nothing; sustained audio does.

    Under the pre-MOR-5193 rule the stamped trickle frames would have
    stopped the repair after round 1 (one fresh heartbeat was enough) and
    each later rx_silent would have re-funded the budget — the endless
    G7250 flap. Now: the repair runs to the cap, FAILED fires once, a
    trickle ``rx_resumed`` keeps the spent budget, and only a sustained
    flow closes the episode.
    """
    stack = await soak_driver._start_simulator_stack()
    try:
        radio = stack.radio
        session = radio.audio_session
        bus = radio.audio_bus
        recovery: list[AudioRecoveryState] = []
        radio._on_audio_recovery = recovery.append  # noqa: SLF001

        sub = await _first_frames(radio)

        # No unrequested watchdog edges: every rx_silent here is driven.
        watchdog = session._watchdog_task  # noqa: SLF001
        assert watchdog is not None
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)
        monkeypatch.setattr(session, "_watchdog_loop", asyncio.Event().wait)

        stamp_seq = 0

        def stamp_frames(count: int) -> None:
            nonlocal stamp_seq
            for _ in range(count):
                stamp_seq += 1
                bus._on_opus_packet(  # noqa: SLF001
                    AudioPacket(ident=0x9781, send_seq=stamp_seq, data=b"\x00" * 4)
                )

        orig_ensure = radio._ensure_audio_transport  # noqa: SLF001
        ensure_calls: list[int] = []

        async def _fail_ensure(*, reestablish: bool = True) -> None:
            ensure_calls.append(1)
            raise CoreConnectionError("audio leg never returns")

        radio._ensure_audio_transport = _fail_ensure  # type: ignore[method-assign]
        try:
            _kill_client_audio_only(radio)
            await _drive_rx_silent(radio)
            assert await await_until(lambda: len(ensure_calls) >= 1, timeout=8.0)

            # A trickle during the backoff: fewer frames than the sustained
            # bar. The repair must NOT stop here.
            stamp_frames(3)
            assert await await_until(
                lambda: (
                    radio._audio_silence_repair_task is None  # noqa: SLF001
                    and len(ensure_calls) == 3
                ),
                timeout=15.0,
                description="trickle frames did not stop the repair",
            )
            assert recovery == [AudioRecoveryState.FAILED]
            assert radio._audio_silence_repair_attempts == 3  # noqa: SLF001

            # A trickle rx_resumed keeps the spent budget.
            stamp_frames(3)
            session._emit("rx_resumed")  # noqa: SLF001
            assert radio._audio_silence_repair_attempts == 3  # noqa: SLF001

            # Sustained audio closes the episode: the next death gets a
            # fresh budget.
            stamp_frames(30)
            session._emit("rx_resumed")  # noqa: SLF001
            assert radio._audio_silence_repair_attempts == 0  # noqa: SLF001
        finally:
            radio._ensure_audio_transport = orig_ensure  # type: ignore[method-assign]
        await sub.release()
    finally:
        await stack.aclose()


# ---------------------------------------------------------------------------
# Cause fix: TX silence keepalive on the audio channel (both families)
# ---------------------------------------------------------------------------


async def _keepalive_reaches_radio(stack: object) -> None:
    """RX-only session: the radio's TX sink records our silence keepalive."""
    radio = stack.radio  # type: ignore[attr-defined]
    sim = stack.sim  # type: ignore[attr-defined]
    sub = await _first_frames(radio)
    try:
        before = len(sim.audio_tx_frames)
        assert await await_until(
            lambda: len(sim.audio_tx_frames) - before >= 10,
            timeout=5.0,
            description="TX silence keepalive frames reaching the radio",
        )
        frames = sim.audio_tx_frames[before:]
        assert all(frame.payload_len <= MAX_AUDIO_PAYLOAD for frame in frames)
        assert all(
            not frame.payload or set(frame.payload) <= {_PCM_SILENCE[0]}
            for frame in frames
        ), "keepalive payloads must be silence"
        # The cadence is the audio frame period, not the 100 ms idle one.
        deltas = [
            b.received_at - a.received_at
            for a, b in zip(frames, frames[1:], strict=False)
        ]
        assert deltas and max(deltas) < 10 * TX_KEEPALIVE_PERIOD_S
    finally:
        await sub.release()


async def test_tx_silence_keepalive_flows_ic7610() -> None:
    """IC-7610-like personality: RX-only streams silence keepalive frames."""
    stack = await soak_driver._start_simulator_stack()
    try:
        await _keepalive_reaches_radio(stack)
    finally:
        await stack.aclose()


async def test_tx_silence_keepalive_flows_g7250_wfview() -> None:
    """G7250 wfview personality: the server sees the client's audio flow."""
    stack = await soak_driver._start_simulator_stack(
        model="G7250", substream_discovery="ping"
    )
    try:
        await _keepalive_reaches_radio(stack)
    finally:
        await stack.aclose()


# ---------------------------------------------------------------------------
# Cause fix, unit level (virtual clock): cadence, TX suppression, teardown
# ---------------------------------------------------------------------------


def _mock_transport() -> MagicMock:
    async def _never(timeout: float = 5.0) -> bytes:
        await asyncio.sleep(timeout)
        raise asyncio.TimeoutError

    t = MagicMock()
    t.my_id = 0x1234
    t.remote_id = 0x5678
    t.send_tracked = AsyncMock()
    t.receive_packet = _never
    return t


async def test_keepalive_cadence_and_silence_payload(virtual_clock: VirtualClock) -> None:
    """20 ms cadence, TX_IDENT, all-zero PCM payload, one packet per period."""
    t = _mock_transport()
    stream = AudioStream(
        t,
        rx_codec=AudioCodec.PCM_1CH_16BIT,
        rx_sample_rate=48000,
        tx_keepalive=True,
    )
    await stream.start_rx(MagicMock(), jitter_depth=0)
    try:
        await virtual_clock.elapse(0.1)
        calls = t.send_tracked.call_args_list
        assert 4 <= len(calls) <= 6, f"expected ~5 keepalive frames, got {len(calls)}"
        for call in calls:
            pkt = parse_audio_packet(call[0][0])
            assert pkt is not None
            assert pkt.ident == TX_IDENT
            assert pkt.data
            assert set(pkt.data) <= {_PCM_SILENCE[0]}
            assert len(pkt.data) <= MAX_AUDIO_PAYLOAD
    finally:
        await stream.stop_rx()
    assert stream._tx_keepalive_task is None  # noqa: SLF001


async def test_keepalive_suppressed_while_real_tx_flows(
    virtual_clock: VirtualClock,
) -> None:
    """A real TX frame resets the keepalive timer; the loop stops in IDLE."""
    t = _mock_transport()
    stream = AudioStream(
        t,
        rx_codec=AudioCodec.PCM_1CH_16BIT,
        rx_sample_rate=48000,
        tx_keepalive=True,
    )
    await stream.start_rx(MagicMock(), jitter_depth=0)
    try:
        await virtual_clock.elapse(0.05)
        baseline = t.send_tracked.call_count
        await stream.start_tx()
        await stream.push_tx(b"\xaa" * 100)
        assert t.send_tracked.call_count == baseline + 1
        # Less than one period since the real frame: no keepalive fires.
        await virtual_clock.elapse(TX_KEEPALIVE_PERIOD_S / 2)
        assert t.send_tracked.call_count == baseline + 1
        # Past the period with no TX: the keepalive resumes.
        await virtual_clock.elapse(TX_KEEPALIVE_PERIOD_S * 2)
        assert t.send_tracked.call_count > baseline + 1
        await stream.stop_tx()
        assert stream.state is AudioState.RECEIVING  # RX still armed
    finally:
        await stream.stop_rx()
    idle_calls = t.send_tracked.call_count
    await virtual_clock.elapse(0.2)
    assert t.send_tracked.call_count == idle_calls, "keepalive ran in IDLE"


async def test_keepalive_does_not_stamp_real_tx_liveness(
    virtual_clock: VirtualClock,
) -> None:
    """Keepalive frames must not mark the stream as transmitting: the audio
    repair's TX gate reads ``last_tx_frame_monotonic`` (real TX only)."""
    t = _mock_transport()
    stream = AudioStream(
        t,
        rx_codec=AudioCodec.PCM_1CH_16BIT,
        rx_sample_rate=48000,
        tx_keepalive=True,
    )
    await stream.start_rx(MagicMock(), jitter_depth=0)
    try:
        await virtual_clock.elapse(0.1)
        assert t.send_tracked.call_count >= 3, "keepalive did not run"
        assert stream.last_tx_frame_monotonic is None
    finally:
        await stream.stop_rx()
