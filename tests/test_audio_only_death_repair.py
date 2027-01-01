"""MOR-3401: repair an audio-only death from the existing ``rx_silent`` signal.

Phase 1 characterized the defect: killing only the client's LAN audio leg
(``radio._audio_transport._udp_transport.close()``) while CI-V keeps answering
is never repaired — the session surfaces ``rx_silent``, but
``audio_error_watchdog_loop`` needs ≥ 50 UDP errors and ``soft_reconnect`` is
a no-op while CI-V flows. Phase 2 (this file) lands the fix and pins it.

The fix: ``CoreRadio`` registers a local ``AudioSession`` listener that
schedules ONE bounded repair task per ``rx_silent`` episode. Each round runs
the positive-control calls — ``_teardown_audio_transport`` →
``_ensure_audio_transport`` → ``AudioSession.reestablish`` — up to three
rounds (1 s then 2 s backoff); after the cap it reports FAILED once through
the existing ``on_audio_recovery`` callback. (``AudioRecoveryRuntime.recover``
is deliberately NOT called per round: it would report FAILED on every failed
round instead of once at the cap.) USB-audio backends (serial Icom, Yaesu)
run the SAME loop through their own surface since MOR-6056 A2: their
transport teardown/rebuild are no-ops (a serial radio has no LAN audio
transport) and the dead capture is closed through the typed
``DeadAudioCaptureClosable`` surface — never through the LAN
``_teardown_audio_transport``. The tests below use the same
``IcomRadio`` + ``MockIcomRadio`` stack as
``tests/test_web_owner_reconnect_audio.py``
(``scripts/soak/soak_driver.py::_start_simulator_stack``).
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

from _audio_rx_heartbeat import advance_rx_silence, await_rx_heartbeat
from rigplane.audio import AudioPacket, build_audio_packet
from rigplane.audio.lan_stream import _RX_MIN_DELAY, _RxPlayoutBuffer
from rigplane.audio.session import (
    AudioSessionEvent,
    AudioSessionState,
)
import rigplane.audio.rx_repair as rx_repair
from rigplane.core.exceptions import ConnectionError as CoreConnectionError
from rigplane.runtime import _control_phase
from rigplane.runtime._audio_recovery import AudioRecoveryState
from rigplane.runtime._connection_state import RadioConnectionState
from scripts.soak import soak_driver
from rigplane.testing.timing import ManualClock, VirtualClock, await_until
from rigplane.web.server import WebConfig, WebServer

#: Bound for "frames reach the subscription again" (the property a fix must give).
RESUME_BOUND_S = 10.0
_SANITY_FIRST_FRAME_S = 10.0
_CIV_CHECK_TIMEOUT_S = 5.0


async def _next_frame_or_none(sub: object, timeout_s: float) -> AudioPacket | None:
    """Next RX packet, or None on timeout (``asyncio.TimeoutError`` → None)."""
    try:
        return await sub.get(timeout=timeout_s)  # type: ignore[union-attr]
    except asyncio.TimeoutError:
        return None


async def _next_post_cut_real_frame(
    sub: object, cut_at: float, timeout_s: float
) -> AudioPacket | None:
    """First non-concealed frame that arrived after ``cut_at``, or None.

    Concealment filler and buffered pre-cut frames are discarded: neither
    proves the leg recovered after the cut.
    """
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return None
        packet = await _next_frame_or_none(sub, remaining)
        if packet is None:
            return None
        if (
            not packet.concealed
            and packet.received_at is not None
            and packet.received_at > cut_at
        ):
            return packet


async def _resume_within_one_deadline(
    die_and_repair: Callable[[], Awaitable[None]],
    subscribe: Callable[[], Awaitable[Any]],
    bound_s: float = RESUME_BOUND_S,
) -> AudioPacket | None:
    """Repair completion, a fresh subscription and its first fresh frame, all
    inside ONE ``bound_s`` window that starts at the death (MOR-4214).

    Two stacked ``bound_s`` waits would let a 9 s repair plus a 2 s frame pass
    as an 11 s recovery. Overrunning the shared window raises
    ``TimeoutError``; returns ``None`` only when the frame wait itself times out.
    """
    async with asyncio.timeout(bound_s):
        await die_and_repair()
        post_sub = await subscribe()
        try:
            return await _next_frame_or_none(post_sub, bound_s)
        finally:
            await post_sub.release()


def _kill_client_audio_only(radio: object) -> object:
    """Kill ONLY the client's audio leg; CI-V and control stay untouched.

    Closes the underlying asyncio datagram endpoint under the client's
    audio ``IcomTransport``. The transport object stays attached (so the
    audio-error watchdog still sees a transport, just one with no error
    storm), the simulator keeps streaming into the void, and CI-V keeps
    flowing — a client-side audio death.
    """
    audio_t = radio._audio_transport  # noqa: SLF001
    assert audio_t is not None, "no client audio transport to kill"
    udp = audio_t._udp_transport  # noqa: SLF001
    assert udp is not None, "client audio transport has no UDP endpoint"
    udp.close()
    return audio_t


def _ephemeral_port_range() -> tuple[int, int]:
    """Kernel range handed out for ``bind(port 0)`` (MOR-5589)."""
    try:
        with open("/proc/sys/net/ipv4/ip_local_port_range") as f:
            low, high = (int(v) for v in f.read().split())
            return low, high
    except (OSError, ValueError):
        # No procfs (macOS): ephemeral ports are 49152-65535.
        return 49152, 65535


def _claim_repair_safe_audio_port() -> tuple[int, socket.socket]:
    """Claim a local audio port no parallel run can take (MOR-5589).

    The audio repair rebinds the session's fixed ``_audio_local_port``
    after tearing the socket down; in between, a parallel worker's
    ``bind(port 0)`` could draw the just-freed port and fail the rebind
    with EADDRINUSE. Ports below the ephemeral range are never handed
    out for ``bind(port 0)``, so the gap itself is safe — but two
    processes on one host could still claim the same below-range port
    explicitly. The claim is therefore held with a TCP socket bound to
    the same number for the life of the stack: TCP and UDP port spaces
    are separate, so it never blocks the product's UDP bind, yet any
    other claimer — same process or another — meets EADDRINUSE and
    moves on. The kernel serializes the claims, so no lanes, slots, or
    counters are needed. Returns the port and its holder; the holder
    stays open until the test ends.
    """
    low, _ = _ephemeral_port_range()
    port = low - 1
    while port > 1024:
        holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            holder.bind(("127.0.0.1", port))
        except OSError:
            holder.close()
            port -= 1
            continue
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            holder.close()
            port -= 1
            continue
        finally:
            probe.close()
        return port, holder
    raise AssertionError(f"no free non-ephemeral local audio port below {low}")


@pytest.fixture(autouse=True)
def _repair_safe_audio_port(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Give every stack one claimed audio port, held for its life (MOR-5589).

    Wraps ``_start_simulator_stack`` so the product's own login bind
    takes the claimed below-ephemeral port for audio (CI-V keeps port
    0), held across processes by a TCP socket until the test ends.
    """
    holders: list[socket.socket] = []
    real_start = soak_driver._start_simulator_stack

    async def _start_with_fixed_audio_port(*args: Any, **kwargs: Any) -> Any:
        port, holder = _claim_repair_safe_audio_port()
        holders.append(holder)
        # Shim ``_control_phase._socket`` alone (other modules keep
        # their own reference): binds through it are exactly the
        # login CI-V/audio pair, so the second takes the claimed
        # port, which the product records, advertises and reuses.
        real_module, binds = _control_phase._socket, [0]

        class _ClaimSocket(real_module.socket):  # type: ignore[misc]
            def bind(self, addr: Any) -> None:
                host, bport, *rest = addr
                if bport == 0:
                    binds[0] += 1
                    if binds[0] % 2 == 0:
                        addr = (host, port, *rest)
                return super().bind(addr)

        class _Shim:
            socket = _ClaimSocket

            def __getattr__(self, name: str) -> Any:
                return getattr(real_module, name)

        _control_phase._socket = _Shim()  # type: ignore[assignment]
        try:
            return await real_start(*args, **kwargs)
        except BaseException:
            holder.close()
            raise
        finally:
            _control_phase._socket = real_module

    monkeypatch.setattr(
        soak_driver, "_start_simulator_stack", _start_with_fixed_audio_port
    )
    yield
    for holder in holders:
        holder.close()


async def _await_rx_playout_drained(radio: Any) -> None:
    # MOR-5212: Retire pre-death packets before driving the silence decision.
    def drained() -> bool:
        stream = radio._audio_stream
        jitter_buffer = stream._jitter_buffer if stream is not None else None
        return jitter_buffer is None or not jitter_buffer._buffer

    await await_until(drained, description="held RX packets to play out")


async def _drive_rx_silent(radio: Any, heartbeat: float | None = None) -> float:
    """Drive one ``rx_silent`` DECISION from an established heartbeat.

    The heartbeat must come from healthy RX — established BEFORE killing
    UDP, stopping RX, or suppressing frames, and passed in here. After that
    point only buffered frames can stamp a newer one. When omitted the
    current bus value is used.
    """
    session = radio.audio_session
    await _await_rx_playout_drained(radio)
    current_heartbeat = radio.audio_bus.last_rx_frame_monotonic
    if heartbeat is None:
        heartbeat = current_heartbeat
    elif current_heartbeat is not None:
        heartbeat = max(heartbeat, current_heartbeat)
    assert heartbeat is not None, "no RX heartbeat to drive silence from"
    started = max(heartbeat, session._rx_armed_at)
    decision = ManualClock(start=started)
    advance_rx_silence(decision)
    async with session._lock:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(session, "_monotonic", decision)
            session._check_liveness_locked()
    return started


async def _civ_answers(radio: object) -> int:
    """Wire-level frequency read (bypasses the state cache fallback)."""
    return await asyncio.wait_for(
        radio.get_freq(bypass_cache=True),  # type: ignore[union-attr]
        _CIV_CHECK_TIMEOUT_S,
    )


def _drain(sub: object) -> None:
    while True:
        try:
            sub.get_nowait()  # type: ignore[union-attr]
        except asyncio.QueueEmpty:
            break


def _spy_method(radio: object, name: str) -> tuple[list[int], Callable[[], object]]:
    """Wrap ``radio.<name>`` to count calls; returns ``(calls, restore)``."""
    calls: list[int] = []
    original = getattr(radio, name)

    async def wrapper(*args: object, **kwargs: object) -> object:
        calls.append(1)
        return await original(*args, **kwargs)

    setattr(radio, name, wrapper)

    def restore() -> None:
        setattr(radio, name, original)

    return calls, restore


async def test_audio_only_death_never_repaired() -> None:
    """GREEN: an audio-only death with live CI-V is repaired by the fix."""
    stack = await soak_driver._start_simulator_stack()
    events: list[AudioSessionEvent] = []
    try:
        radio = stack.radio
        sim = stack.sim
        radio.audio_session.add_listener(events.append)

        sub = await radio.audio_session.subscribe_rx("web-audio")
        assert await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S) is not None

        sent_before = sim.audio_rx_frames_sent
        # Healthy setup first (MOR-5258): after the kill no real frame can
        # stamp the heartbeat any more.
        heartbeat = await await_rx_heartbeat(
            radio.audio_bus, timeout=_SANITY_FIRST_FRAME_S
        )
        assert heartbeat is not None
        _kill_client_audio_only(radio)
        cut_at = asyncio.get_running_loop().time()
        # Drain AFTER the heartbeat and the cut (MOR-5247 r2): the real
        # frame that ended the heartbeat wait is also queued on ``sub``,
        # and draining before the wait would let that pre-death frame
        # pass as post-repair recovery.
        _drain(sub)
        t_death = await _drive_rx_silent(radio, heartbeat)

        # CI-V stayed healthy throughout: isolate the death to audio-only.
        freq = await _civ_answers(radio)
        assert freq > 0, "CI-V did not answer right after the audio death"

        packet = await _next_post_cut_real_frame(sub, cut_at, RESUME_BOUND_S)

        freq_after = await _civ_answers(radio)
        assert freq_after > 0, "CI-V stopped answering during the audio death"
        assert sim.audio_rx_frames_sent > sent_before, (
            "simulator stopped sending RX audio — the death was not client-side"
        )

        silent_at = [e.timestamp - t_death for e in events if e.reason == "rx_silent"]
        print(f"[MOR-3401] rx_silent delays after death: {silent_at}")
        print(f"[MOR-3401] session state at bound: {radio.audio_session.state}")

        # The fix rebuilds the dead audio leg, so a frame arrives in the bound.
        assert packet is not None, (
            "MOR-3401: RX frames never resumed on the held subscription within "
            f"{RESUME_BOUND_S}s after a client-side audio death while CI-V "
            "kept answering — the audio-only death was not repaired"
        )
        await sub.release()
    finally:
        radio.audio_session.remove_listener(events.append)
        await stack.aclose()


async def test_manual_audio_rebuild_repairs_audio_only_death() -> None:
    """GREEN positive control: the hand-driven repair restores RX frames."""
    stack = await soak_driver._start_simulator_stack()
    events: list[AudioSessionEvent] = []
    try:
        radio = stack.radio
        radio.audio_session.add_listener(events.append)

        sub = await radio.audio_session.subscribe_rx("web-audio")
        assert await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S) is not None

        _drain(sub)
        heartbeat = await await_rx_heartbeat(
            radio.audio_bus, timeout=_SANITY_FIRST_FRAME_S
        )
        assert heartbeat is not None
        old_audio_t = _kill_client_audio_only(radio)

        await _drive_rx_silent(radio, heartbeat)
        assert any(e.reason == "rx_silent" for e in events)

        # The repair a fix would trigger — the same path
        # ``ControlPhaseRuntime._after_reconnect_parts`` runs for audio.
        await radio._teardown_audio_transport()  # noqa: SLF001
        await radio._ensure_audio_transport()  # noqa: SLF001
        await radio.audio_session.reestablish()
        assert radio._audio_transport is not old_audio_t  # noqa: SLF001

        _drain(sub)
        packet = await _next_frame_or_none(sub, RESUME_BOUND_S)
        assert packet is not None, (
            "manual audio rebuild (teardown → ensure → reestablish) did not "
            "restore RX frames — the positive control is broken"
        )
        assert await _civ_answers(radio) > 0, "CI-V stopped answering"
        await sub.release()
    finally:
        radio.audio_session.remove_listener(events.append)
        await stack.aclose()


async def test_rx_silent_repairs_but_soft_reconnect_and_error_watchdog_do_not() -> None:
    """Require completed repair and fresh RX, without another recovery trigger."""
    stack = await soak_driver._start_simulator_stack()
    events: list[AudioSessionEvent] = []
    repair_tasks: list[asyncio.Task[None]] = []
    silent_seen = asyncio.Event()
    radio = stack.radio
    session = radio.audio_session

    def record_event(event: AudioSessionEvent) -> None:
        events.append(event)
        if event.reason == "rx_silent":
            task = radio.audio_session._rx_repair._audio_silence_repair_task
            if task is not None:
                repair_tasks.append(task)
            silent_seen.set()

    session.add_listener(record_event)
    try:
        soft_calls: list[str] = []
        orig_soft = radio.soft_reconnect

        async def _spy() -> None:
            soft_calls.append("called")
            await orig_soft()

        radio.soft_reconnect = _spy  # type: ignore[method-assign]
        sub = post_sub = None
        try:
            sub = await session.subscribe_rx("web-audio")
            assert await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S) is not None
            _drain(sub)
            heartbeat = await await_rx_heartbeat(
                radio.audio_bus, timeout=_SANITY_FIRST_FRAME_S
            )
            assert heartbeat is not None
            async with asyncio.timeout(RESUME_BOUND_S):
                audio_t = _kill_client_audio_only(radio)
                # Settle the dead leg's reader and playout before the silence
                # decision (MOR-5548, MOR-5584): the playout timer still holds
                # pre-death frames, and its callback can land after the episode
                # opens, so the repair reads "frames resumed" and stops before
                # its first teardown. ``stop_rx`` drops the held frames and
                # cancels that timer.
                await radio.stop_rx()
                _drain(sub)
                t_death = await _drive_rx_silent(radio, heartbeat)
                assert silent_seen.is_set()
                assert repair_tasks, "rx_silent did not start a repair task"
                await asyncio.shield(repair_tasks[0])
                replacement = radio._audio_transport
                assert replacement is not None and replacement is not audio_t
                assert session.rx_demand > 0
                assert session._bus.rx_active, (
                    "repair did not re-arm RX before subscribing"
                )

                # Keep demand while opening a fresh, empty post-repair queue.
                _drain(sub)
                post_sub = await session.subscribe_rx("post-repair")
                packet = await _next_frame_or_none(post_sub, RESUME_BOUND_S)
                assert packet is not None
                assert radio._audio_transport is replacement

                silent = [e for e in events if e.reason == "rx_silent"]
                assert silent, "rx_silent never fired during the audio-only death"
                delay = silent[0].timestamp - t_death
                assert 2.9 <= delay < 10.0, f"rx_silent fired after {delay:.1f}s"
                assert not soft_calls, "soft_reconnect ran during healthy CI-V"
                assert audio_t._udp_error_count < 50, (  # noqa: SLF001
                    "UDP error storm — audio_error_watchdog_loop territory, "
                    "not a silent death"
                )
                assert await _civ_answers(radio) > 0, "CI-V stopped answering"
        finally:
            radio.soft_reconnect = orig_soft  # type: ignore[method-assign]
            if post_sub is not None:
                await post_sub.release()
            if sub is not None:
                await sub.release()
    finally:
        session.remove_listener(record_event)
        await stack.aclose()


async def test_no_repair_without_rx_demand() -> None:
    """No RX demand → the rx_silent listener schedules no repair task."""
    stack = await soak_driver._start_simulator_stack()
    try:
        radio = stack.radio
        session = radio.audio_session  # registers the runtime listener
        assert session.rx_demand == 0

        calls, restore = _spy_method(radio, "_teardown_audio_transport")
        try:
            session._emit("rx_silent")  # noqa: SLF001
            async with VirtualClock.on_running_loop() as clock:
                await clock.elapse(0.5)
            assert calls == []
            assert radio.audio_session._rx_repair._audio_silence_repair_task is None
        finally:
            restore()
    finally:
        await stack.aclose()


async def test_no_repair_when_civ_not_healthy() -> None:
    """A soft-reconnect-in-progress (``RECONNECTING``) blocks the repair."""
    stack = await soak_driver._start_simulator_stack()
    try:
        radio = stack.radio
        sub = await radio.audio_session.subscribe_rx("web-audio")
        assert await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S) is not None

        calls, restore = _spy_method(radio, "_teardown_audio_transport")
        try:
            radio._conn_state = RadioConnectionState.RECONNECTING
            radio.audio_session._emit("rx_silent")  # noqa: SLF001
            async with VirtualClock.on_running_loop() as clock:
                await clock.elapse(0.5)
            assert calls == []
            assert radio.audio_session._rx_repair._audio_silence_repair_task is None
        finally:
            radio._conn_state = RadioConnectionState.CONNECTED
            restore()
        await sub.release()
    finally:
        await stack.aclose()


async def test_owner_stop_during_backoff_cancels_pending_repair() -> None:
    """Owner ``disconnect()`` during the backoff cancels the pending repair."""
    stack = await soak_driver._start_simulator_stack()
    try:
        radio = stack.radio
        sub = await radio.audio_session.subscribe_rx("web-audio")
        assert await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S) is not None

        ensure_calls: list[int] = []
        orig_ensure = radio._ensure_audio_transport

        async def _fail_ensure(*, reestablish: bool = True) -> None:
            ensure_calls.append(1)
            raise CoreConnectionError("audio leg never returns")

        radio._ensure_audio_transport = _fail_ensure  # type: ignore[method-assign]
        try:
            heartbeat = await await_rx_heartbeat(
                radio.audio_bus, timeout=_SANITY_FIRST_FRAME_S
            )
            assert heartbeat is not None
            _kill_client_audio_only(radio)
            await _drive_rx_silent(radio, heartbeat)
            # Wait for the first attempt to fail and the task to enter backoff.
            assert await await_until(lambda: len(ensure_calls) >= 1, timeout=8.0)
            await radio.disconnect()  # owner stops during the backoff sleep
            # The stop cancels the pending repair synchronously: no task
            # lingers in its backoff sleep after disconnect() returns.
            assert radio.audio_session._rx_repair._audio_silence_repair_task is None
            async with VirtualClock.on_running_loop() as clock:
                await clock.elapse(3.0)  # past every backoff window
            assert len(ensure_calls) == 1, "a stopped owner still got another attempt"
        finally:
            radio._ensure_audio_transport = orig_ensure  # type: ignore[method-assign]
        await sub.release()
    finally:
        await stack.aclose()


async def test_silence_repair_caps_at_three_attempts_and_reports_failed_once() -> None:
    """An audio leg that never returns: exactly 3 attempts, one FAILED, then
    nothing for ≥ 5 s."""
    stack = await soak_driver._start_simulator_stack()
    try:
        radio = stack.radio
        recovery: list[AudioRecoveryState] = []
        radio._on_audio_recovery = recovery.append

        sub = await radio.audio_session.subscribe_rx("web-audio")
        assert await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S) is not None

        ensure_calls: list[int] = []
        orig_ensure = radio._ensure_audio_transport

        async def _fail_ensure(*, reestablish: bool = True) -> None:
            ensure_calls.append(1)
            raise CoreConnectionError("audio leg never returns")

        radio._ensure_audio_transport = _fail_ensure  # type: ignore[method-assign]
        try:
            heartbeat = await await_rx_heartbeat(
                radio.audio_bus, timeout=_SANITY_FIRST_FRAME_S
            )
            assert heartbeat is not None
            _kill_client_audio_only(radio)
            await _drive_rx_silent(radio, heartbeat)

            # 3 attempts with 1 s + 2 s backoff, then FAILED once.
            def _repair_done() -> bool:
                done = radio.audio_session._rx_repair._audio_silence_repair_task is None
                return done and len(ensure_calls) == 3

            assert await await_until(_repair_done, timeout=15.0), (
                f"expected 3 attempts and a finished task, got {len(ensure_calls)}"
            )
            assert len(ensure_calls) == 3
            assert radio.audio_session._rx_repair._audio_silence_repair_attempts == 3
            assert recovery == [AudioRecoveryState.FAILED]

            # No further attempts for ≥ 5 s after the cap.
            async with VirtualClock.on_running_loop() as clock:
                await clock.elapse(5.0)
            assert len(ensure_calls) == 3
            assert radio.audio_session._rx_repair._audio_silence_repair_attempts == 3
            assert recovery == [AudioRecoveryState.FAILED]
        finally:
            radio._ensure_audio_transport = orig_ensure  # type: ignore[method-assign]
        await sub.release()
    finally:
        await stack.aclose()


@pytest.mark.parametrize("callback", ["absent", "present", "raises"])
async def test_rx_restore_failure_is_retained_at_third_attempt_and_clears_on_frames(
    callback: str, caplog: pytest.LogCaptureFixture
) -> None:
    stack = await soak_driver._start_simulator_stack()
    try:
        radio = stack.radio
        session = radio.audio_session
        recovery: list[AudioRecoveryState] = []

        def report(state: AudioRecoveryState) -> None:
            recovery.append(state)
            if callback == "raises":
                raise RuntimeError("embedder callback failed")

        radio._on_audio_recovery = None if callback == "absent" else report
        server = WebServer(radio, WebConfig(radio_model="IC-7610"))
        server._attach_audio_session_listener()
        broadcaster = server._audio_broadcaster
        deliveries: list[object] = []

        def record_delivery() -> None:
            deliveries.append(broadcaster.rx_start_status()["failure"])

        server._on_rx_start_status_change = record_delivery
        sub = await session.subscribe_rx("restore-failure-test")
        try:
            assert await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S) is not None
            assert session.rx_restore_failed is False
            assert broadcaster.rx_start_status()["failure"] is None
            attempts: list[int] = []
            observed_failures: list[tuple[bool, object]] = []
            original_ensure = radio._ensure_audio_transport

            async def fail_ensure(*, reestablish: bool = True) -> None:
                attempts.append(1)
                # Neither a partial budget nor an in-flight final attempt is FAILED.
                observed_failures.append(
                    (
                        session.rx_restore_failed,
                        broadcaster.rx_start_status()["failure"],
                    )
                )
                raise CoreConnectionError("audio leg never returns")

            radio._ensure_audio_transport = fail_ensure
            try:
                heartbeat = await await_rx_heartbeat(
                    radio.audio_bus, timeout=_SANITY_FIRST_FRAME_S
                )
                assert heartbeat is not None
                _kill_client_audio_only(radio)
                await _drive_rx_silent(radio, heartbeat)
                assert await await_until(
                    lambda: (
                        len(attempts) == 3
                        and radio.audio_session._rx_repair._audio_silence_repair_task
                        is None
                    ),
                    timeout=15.0,
                )
            finally:
                radio._ensure_audio_transport = original_ensure

            assert session.rx_restore_failed is True
            assert observed_failures == [(False, None)] * 3
            assert recovery == (
                [] if callback == "absent" else [AudioRecoveryState.FAILED]
            )
            failure = {
                "stage": "rx_recovery",
                "code": "core_rx_restore_failed",
                "reason": "retries_exhausted",
            }
            assert broadcaster.rx_start_status()["failure"] == failure
            assert server.build_public_state()["audioReceive"]["failure"] == failure
            assert deliveries[-1] == failure
            deliveries.clear()
            warnings = [
                record
                for record in caplog.records
                if "event=rx_audio_restore_failed" in record.getMessage()
            ]
            assert len(warnings) == 1
            assert warnings[0].levelname == "WARNING"
            assert "RX audio could not be restored" in warnings[0].getMessage()
            async with session._lock:
                session._check_liveness_locked()
            assert session.rx_restore_failed is True

            # Re-arming alone is not evidence of recovery.
            await radio._ensure_audio_transport()
            assert session.rx_restore_failed is True
            await session.reestablish()
            _drain(sub)
            assert await _next_frame_or_none(sub, RESUME_BOUND_S) is not None
            assert await await_until(
                lambda: not session.rx_restore_failed, timeout=RESUME_BOUND_S
            )
            assert broadcaster.rx_start_status()["failure"] is None
            assert server.build_public_state()["audioReceive"]["failure"] is None
            assert deliveries[-1] is None
        finally:
            server._detach_audio_session_listener()
            await sub.release()
    finally:
        await stack.aclose()


async def test_rx_resumed_during_backoff_does_not_grant_extra_attempt() -> None:
    """A stray ``rx_resumed`` while the repair task still runs does not reset
    the episode budget: still exactly 3 rounds, one FAILED (MOR-3401 r2)."""
    stack = await soak_driver._start_simulator_stack()
    try:
        radio = stack.radio
        recovery: list[AudioRecoveryState] = []
        radio._on_audio_recovery = recovery.append

        sub = await radio.audio_session.subscribe_rx("web-audio")
        assert await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S) is not None

        ensure_calls: list[int] = []
        orig_ensure = radio._ensure_audio_transport

        async def _fail_ensure(*, reestablish: bool = True) -> None:
            ensure_calls.append(1)
            raise CoreConnectionError("audio leg never returns")

        radio._ensure_audio_transport = _fail_ensure  # type: ignore[method-assign]
        try:
            heartbeat = await await_rx_heartbeat(
                radio.audio_bus, timeout=_SANITY_FIRST_FRAME_S
            )
            assert heartbeat is not None
            _kill_client_audio_only(radio)
            await _drive_rx_silent(radio, heartbeat)
            assert await await_until(lambda: len(ensure_calls) >= 1, timeout=8.0)
            # A buffered frame landing mid-episode must not fund another round.
            radio.audio_session._emit("rx_resumed")  # noqa: SLF001
            assert await await_until(
                lambda: (
                    radio.audio_session._rx_repair._audio_silence_repair_task is None
                ),
                timeout=15.0,
            ), f"repair never finished, got {len(ensure_calls)} ensure calls"
            assert len(ensure_calls) == 3
            assert radio.audio_session._rx_repair._audio_silence_repair_attempts == 3
            assert recovery == [AudioRecoveryState.FAILED]
        finally:
            radio._ensure_audio_transport = orig_ensure  # type: ignore[method-assign]
        await sub.release()
    finally:
        await stack.aclose()


async def test_successful_round_consumes_budget_and_frames_reopen_episode() -> None:
    """Two repair rounds restore frames, closing the episode before another death."""
    stack = await soak_driver._start_simulator_stack()
    try:
        radio = stack.radio
        sub = await radio.audio_session.subscribe_rx("web-audio")
        assert await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S) is not None

        teardown_calls, restore_teardown = _spy_method(
            radio, "_teardown_audio_transport"
        )
        ensure_calls: list[int] = []
        orig_ensure = radio._ensure_audio_transport

        async def _fail_first_ensure(*, reestablish: bool = True) -> None:
            ensure_calls.append(1)
            if len(ensure_calls) == 1:
                raise CoreConnectionError("first round fails")
            await orig_ensure(reestablish=reestablish)

        radio._ensure_audio_transport = _fail_first_ensure  # type: ignore[method-assign]
        try:
            heartbeat = await await_rx_heartbeat(
                radio.audio_bus, timeout=_SANITY_FIRST_FRAME_S
            )
            assert heartbeat is not None
            _kill_client_audio_only(radio)
            # Settle the dead leg's reader and playout before the silence
            # decision (MOR-5548). The playout timer still holds pre-death
            # frames, and on a loaded host its callback can sit ahead of the
            # just-created repair task in the loop's ready queue. That frame
            # lands after the episode opened, so the repair reads "frames
            # resumed" and stops before its first teardown. ``stop_rx`` drops
            # the held frames and cancels that timer.
            await radio.stop_rx()
            _drain(sub)
            await _drive_rx_silent(radio, heartbeat)
            assert await _next_frame_or_none(sub, RESUME_BOUND_S) is not None
            assert await await_until(
                lambda: (
                    radio.audio_session._rx_repair._audio_silence_repair_task is None
                ),
                timeout=15.0,
            ), "repair never finished"
            assert len(teardown_calls) == 2, (
                f"teardowns={len(teardown_calls)} ensures={len(ensure_calls)} "
                f"attempts={radio.audio_session._rx_repair._audio_silence_repair_attempts} "
                f"heartbeat={radio.audio_bus.last_rx_frame_monotonic!r} "
                f"episode_start={radio.audio_session._rx_repair._audio_silence_repair_episode_start_heartbeat!r} "
                f"session={radio.audio_session.state}"
            )

            # Frames flowed after the repair, so a later death opens a new
            # episode with a fresh budget and is repaired again. Require a
            # stamp past the first episode while RX is still live BEFORE
            # asserting the reset (MOR-5247 r2): the first post-repair
            # packet may be concealment filler (never stamped), and the
            # reset assertions below only hold once a real frame landed.
            heartbeat = await await_rx_heartbeat(
                radio.audio_bus, baseline=heartbeat, timeout=_SANITY_FIRST_FRAME_S
            )
            radio.audio_session._check_liveness_locked()
            assert radio.audio_session._rx_repair._audio_silence_repair_attempts == 0

            _kill_client_audio_only(radio)
            await radio.stop_rx()  # settle the old playout, as above
            _drain(sub)
            await _drive_rx_silent(radio, heartbeat)
            assert await _next_frame_or_none(sub, RESUME_BOUND_S) is not None
            assert len(teardown_calls) > 2
        finally:
            radio._ensure_audio_transport = orig_ensure  # type: ignore[method-assign]
            restore_teardown()
        await sub.release()
    finally:
        await stack.aclose()


@pytest.mark.parametrize("frames_before_return", [False, True])
async def test_third_successful_round_waits_for_real_frames(
    frames_before_return: bool,
) -> None:
    """Real frames on the third round prevent FAILED across the return edge.

    Three rounds run, the third waits for real frames, and the frames close
    the episode back to idle (counter 0, teardown stamp cleared).
    """
    stack = await soak_driver._start_simulator_stack()
    try:
        radio = stack.radio
        recovery: list[AudioRecoveryState] = []
        radio._on_audio_recovery = recovery.append
        session = radio.audio_session
        sub = await session.subscribe_rx("web-audio")
        assert await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S) is not None
        # Healthy setup first (MOR-5258): the real-frame gate below stops
        # every future stamp before the kill.
        heartbeat = await await_rx_heartbeat(
            radio.audio_bus, timeout=_SANITY_FIRST_FRAME_S
        )
        assert heartbeat is not None

        teardown_calls, restore_teardown = _spy_method(
            radio, "_teardown_audio_transport"
        )
        orig_ensure = radio._ensure_audio_transport
        orig_reestablish = session._reestablish_locked
        bus = radio.audio_bus
        orig_callback = bus._on_opus_packet
        allow_frames = asyncio.Event()
        delivery_order: list[str] = []
        heartbeats: list[float] = []
        ensure_calls: list[int] = []
        release_frames: asyncio.TimerHandle | None = None
        teardown_completed_in_third_round: list[float | None] = []

        def _gate_real_frames(packet: AudioPacket | None) -> None:
            if allow_frames.is_set() and packet is not None:
                before = bus.last_rx_frame_monotonic
                orig_callback(packet)
                heartbeat = bus.last_rx_frame_monotonic
                # Recovery evidence only (MOR-5247 r2): concealment filler
                # is delivered but never stamps the heartbeat, so a
                # concealed packet followed by a real post-repair frame
                # records exactly the real frame that advanced it.
                if (
                    not packet.concealed
                    and heartbeat is not None
                    and (before is None or heartbeat > before)
                ):
                    heartbeats.append(heartbeat)
                    delivery_order.append("frame")

        async def _fail_first_two_ensures(*, reestablish: bool = True) -> None:
            ensure_calls.append(1)
            if len(ensure_calls) <= 2:
                raise CoreConnectionError("first two rounds fail")
            await orig_ensure(reestablish=reestablish)

        async def _reestablish_with_frame_gate() -> None:
            nonlocal release_frames
            await orig_reestablish()
            # Inside the third round: its teardown already ran and the
            # episode finalizer cannot have reset it yet (the repair task
            # holds the locks). Records that the round reached reestablish.
            teardown_completed_in_third_round.append(
                radio.audio_session._rx_repair._audio_silence_repair_teardown_completed
            )
            if frames_before_return:
                allow_frames.set()
                assert await await_until(lambda: bool(heartbeats), timeout=2.0)
            else:
                release_frames = asyncio.get_running_loop().call_later(
                    0.3, allow_frames.set
                )
            delivery_order.append("return")

        radio._ensure_audio_transport = _fail_first_two_ensures  # type: ignore[method-assign]
        session._reestablish_locked = _reestablish_with_frame_gate  # type: ignore[method-assign]
        bus._on_opus_packet = _gate_real_frames  # type: ignore[method-assign]
        try:
            _kill_client_audio_only(radio)
            _drain(sub)
            await _drive_rx_silent(radio, heartbeat)
            assert await await_until(lambda: "return" in delivery_order, timeout=12.0)
            assert await _next_frame_or_none(sub, 2.0) is not None
            assert await await_until(
                lambda: (
                    radio.audio_session._rx_repair._audio_silence_repair_task is None
                ),
                timeout=5.0,
            ), "third-round frame observation did not finish"
            assert len(teardown_calls) == 3
            assert len(teardown_completed_in_third_round) == 1
            third_teardown_completed = teardown_completed_in_third_round[0]
            assert third_teardown_completed is not None
            assert recovery == [], "healthy third round falsely reported FAILED"
            assert (
                delivery_order.index("frame") < delivery_order.index("return")
            ) is frames_before_return
            assert heartbeats[0] > third_teardown_completed
            # Real RX frames closed the episode: the counter is back to 0
            # and the teardown stamp cleared (idle), not left at 3.
            assert radio.audio_session._rx_repair._audio_silence_repair_attempts == 0
            assert (
                radio.audio_session._rx_repair._audio_silence_repair_teardown_completed
                is None
            )
        finally:
            if release_frames is not None:
                release_frames.cancel()
            radio._ensure_audio_transport = orig_ensure  # type: ignore[method-assign]
            session._reestablish_locked = orig_reestablish  # type: ignore[method-assign]
            bus._on_opus_packet = orig_callback  # type: ignore[method-assign]
            restore_teardown()
        await sub.release()
    finally:
        await stack.aclose()


async def test_genuine_rx_resumed_reopens_episode() -> None:
    """After FAILED, audio healed by another path WITHOUT reestablish lets
    the session watchdog emit a genuine ``rx_resumed`` (not a test emit):
    the episode reopens and the next death is repaired (MOR-3401 r3)."""
    stack = await soak_driver._start_simulator_stack()
    events: list[AudioSessionEvent] = []
    try:
        radio = stack.radio
        recovery: list[AudioRecoveryState] = []
        radio._on_audio_recovery = recovery.append
        radio.audio_session.add_listener(events.append)

        sub = await radio.audio_session.subscribe_rx("web-audio")
        assert await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S) is not None

        teardown_calls, restore_teardown = _spy_method(
            radio, "_teardown_audio_transport"
        )
        orig_ensure = radio._ensure_audio_transport
        ensure_calls: list[int] = []

        async def _fail_ensure(*, reestablish: bool = True) -> None:
            ensure_calls.append(1)
            raise CoreConnectionError("audio leg never returns")

        radio._ensure_audio_transport = _fail_ensure  # type: ignore[method-assign]
        try:
            # Spend the whole budget: 3 failed attempts, FAILED once.
            _kill_client_audio_only(radio)
            assert await await_until(
                lambda: (
                    radio.audio_session._rx_repair._audio_silence_repair_task is None
                    and len(ensure_calls) == 3
                ),
                timeout=15.0,
            ), f"expected 3 attempts and a finished task, got {len(ensure_calls)}"
            assert recovery == [AudioRecoveryState.FAILED]
            resumed_before = sum(1 for e in events if e.reason == "rx_resumed")
            assert resumed_before == 0, (
                "watchdog resumed from a pre-death heartbeat before audio was healed"
            )

            # Another path rebuilds the transport and re-arms the stream
            # underneath the session but never reestablishes demand, so the
            # session stays RECOVERING until real frames arrive — and the
            # watchdog itself emits rx_resumed.
            radio._ensure_audio_transport = orig_ensure  # type: ignore[method-assign]
            await radio._teardown_audio_transport()
            await radio._ensure_audio_transport(reestablish=False)
            await radio.audio_bus.restart_rx()
            assert await await_until(
                lambda: (
                    sum(1 for e in events if e.reason == "rx_resumed") > resumed_before
                ),
                timeout=8.0,
            ), "the session watchdog never emitted a genuine rx_resumed"
            assert radio.audio_session._rx_repair._audio_silence_repair_attempts == 0
            repaired_teardowns = len(teardown_calls)

            # A new real death gets a fresh budget and is repaired again.
            _kill_client_audio_only(radio)
            killed_at = asyncio.get_running_loop().time()
            _drain(sub)
            async with asyncio.timeout(RESUME_BOUND_S):
                while True:
                    packet = await sub.get()
                    if (
                        packet is not None
                        and not packet.concealed
                        and packet.received_at is not None
                        and packet.received_at > killed_at
                    ):
                        break
            assert len(teardown_calls) > repaired_teardowns
        finally:
            radio._ensure_audio_transport = orig_ensure  # type: ignore[method-assign]
            restore_teardown()
        await sub.release()
    finally:
        radio.audio_session.remove_listener(events.append)
        await stack.aclose()


@pytest.mark.parametrize("later_watchdog_edge", [False, True])
async def test_two_rx_silent_start_one_repair_task(
    monkeypatch: pytest.MonkeyPatch, later_watchdog_edge: bool
) -> None:
    """Duplicate emits share a task; a later watchdog recovery may start another."""
    stack = await soak_driver._start_simulator_stack()
    try:
        radio = stack.radio
        session = radio.audio_session
        sub = await session.subscribe_rx("web-audio")
        assert await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S) is not None
        # Healthy setup first (MOR-5258): the frame gate below (with
        # later_watchdog_edge), the UDP kill and stop_rx stop every future
        # stamp, so a wait after them could never succeed filler-first.
        await await_rx_heartbeat(radio.audio_bus, timeout=_SANITY_FIRST_FRAME_S)

        # Inject the watchdog loop so wall time cannot add an unrequested edge.
        watchdog = session._watchdog_task
        assert watchdog is not None
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)
        monkeypatch.setattr(session, "_watchdog_loop", asyncio.Event().wait)

        repair_tasks: list[asyncio.Task[None]] = []

        def record_task(event: AudioSessionEvent) -> None:
            if event.reason == "rx_silent":
                task = radio.audio_session._rx_repair._audio_silence_repair_task
                assert task is not None
                repair_tasks.append(task)

        session.add_listener(record_task)
        bus = session.bus
        on_packet = bus._on_opus_packet
        allow_frames = not later_watchdog_edge

        def gate_frames(packet: AudioPacket | None) -> None:
            if allow_frames:
                on_packet(packet)

        monkeypatch.setattr(bus, "_on_opus_packet", gate_frames)
        teardown_tasks: list[asyncio.Task[None] | None] = []
        teardown = radio._teardown_audio_transport

        async def record_teardown() -> None:
            nonlocal allow_frames
            teardown_tasks.append(asyncio.current_task())
            await teardown()
            if teardown_tasks[-1] is not first_task:
                allow_frames = True

        monkeypatch.setattr(radio, "_teardown_audio_transport", record_teardown)
        try:
            _kill_client_audio_only(radio)
            # Settle the old reader and its playout before emitting silence.
            await radio.stop_rx()
            _drain(sub)
            heartbeat_before_death = bus.last_rx_frame_monotonic
            assert heartbeat_before_death is not None
            session._emit("rx_silent")  # noqa: SLF001
            first_task = radio.audio_session._rx_repair._audio_silence_repair_task
            assert first_task is not None
            session._emit("rx_silent")  # noqa: SLF001
            assert repair_tasks == [first_task, first_task]
            await await_until(
                first_task.done, timeout=RESUME_BOUND_S, description="first repair"
            )
            await first_task
            assert radio.audio_session._rx_repair._audio_silence_repair_task is None
            assert teardown_tasks == [first_task]

            if later_watchdog_edge:
                # A replacement without frames gets the real liveness decision,
                # with only its clock advanced; no socket callback runs here.
                # The heartbeat was established during healthy setup above:
                # gate_frames suppresses every packet from here on, so no
                # real frame could stamp a fresh one any more (MOR-5258).
                clock = ManualClock(
                    start=max(heartbeat_before_death, session._rx_armed_at)
                )
                advance_rx_silence(clock)
                async with session._lock:
                    with monkeypatch.context() as clock_patch:
                        clock_patch.setattr(session, "_monotonic", clock)
                        session._check_liveness_locked()
                second_task = radio.audio_session._rx_repair._audio_silence_repair_task
                assert second_task is not None
                assert second_task is not first_task
                assert first_task.done()
                assert repair_tasks == [first_task, first_task, second_task]
                await await_until(
                    second_task.done,
                    timeout=RESUME_BOUND_S,
                    description="second repair",
                )
                await second_task
                assert radio.audio_session._rx_repair._audio_silence_repair_task is None
                assert teardown_tasks == [first_task, second_task]

            def received_real_frame() -> bool:
                while True:
                    try:
                        packet = sub.get_nowait()
                    except asyncio.QueueEmpty:
                        return False
                    if packet is not None and not packet.concealed:
                        return True

            await await_until(
                received_real_frame,
                timeout=RESUME_BOUND_S,
                description="a real RX frame from the rebuilt leg",
            )
            assert bus.last_rx_frame_monotonic != heartbeat_before_death
            print(
                f"[MOR-4351] tasks={[id(task) for task in repair_tasks]} "
                f"teardowns={[id(task) for task in teardown_tasks]} "
                f"later_watchdog_edge={later_watchdog_edge}"
            )
        finally:
            session.remove_listener(record_task)
            monkeypatch.undo()
        await sub.release()
    finally:
        await stack.aclose()


async def test_serial_backend_runs_the_repair_without_the_lan_transport(
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    """A serial Icom backend runs the SAME session-owned repair, through its
    own surface (MOR-6056 A2): an ``rx_silent`` starts the shared repair
    loop, but the LAN ``_teardown_audio_transport`` is never touched — the
    serial base's ``rx_repair_teardown_transport``/``rx_repair_rebuild_transport``
    are no-ops, and a dead USB capture is closed through
    ``close_dead_audio_capture`` (the typed ``DeadAudioCaptureClosable``
    surface), never through the LAN transport. Here the fake USB driver's
    re-arm refuses (its RX leg is already running), so the loop spends its
    three attempts and reports ONE ``rx_restore_failed``."""
    from rigplane.backends._icom_serial_base import _IcomSerialRadioBase
    from rigplane.backends.icom7610 import Icom7610SerialRadio
    from test_icom7610_serial_radio import _FakeSerialCivLink, _FakeUsbAudioDriver

    monkeypatch.setattr(
        _IcomSerialRadioBase,
        "_default_enumerate_serial_ports",
        lambda self: [],
    )

    async def _no_probe(self: object, port: str) -> int | None:
        raise AssertionError(f"unexpected real serial I/O on {port!r}")

    monkeypatch.setattr(_IcomSerialRadioBase, "_default_civ_identity_probe", _no_probe)

    link = _FakeSerialCivLink()
    usb_audio = _FakeUsbAudioDriver()
    radio = Icom7610SerialRadio(
        device="/dev/ttyUSB0",
        civ_link=link,
        audio_driver=usb_audio,
    )
    await radio.connect()
    try:
        session = radio.audio_session
        sub = await session.subscribe_rx("web-audio")
        assert session.rx_demand == 1

        calls, restore = _spy_method(radio, "_teardown_audio_transport")
        try:
            session._emit("rx_silent")  # noqa: SLF001
            async with VirtualClock.on_running_loop() as clock:
                await clock.elapse(0.5)
                # The repair started — through the serial surface.
                repair = radio.audio_session._rx_repair
                assert repair._audio_silence_repair_task is not None
                # The budget spends out and reports ONE failure.
                await clock.elapse(10.0)
            assert calls == []  # the LAN transport was never torn down
            assert repair._audio_silence_repair_attempts == 3
            assert repair._audio_silence_repair_task is None
            assert session.rx_restore_failed
            assert radio._audio_transport is None  # never built: no LAN leg
        finally:
            restore()
        await sub.release()
    finally:
        await radio.disconnect()


async def test_spent_budget_reopens_after_audio_fixed_by_another_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A budget spent to FAILED does not leak into the next death (MOR-3401
    r3): audio fixed by another path (teardown → ensure → reestablish,
    which emits no ``rx_resumed``) reopens the episode, so a later real
    death is repaired again with a fresh budget."""
    stack = await soak_driver._start_simulator_stack()
    try:
        radio = stack.radio
        recovery: list[AudioRecoveryState] = []
        radio._on_audio_recovery = recovery.append

        sub = await radio.audio_session.subscribe_rx("web-audio")
        assert await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S) is not None

        teardown_calls, restore_teardown = _spy_method(
            radio, "_teardown_audio_transport"
        )
        orig_ensure = radio._ensure_audio_transport
        ensure_calls: list[int] = []

        async def _fail_ensure(*, reestablish: bool = True) -> None:
            ensure_calls.append(1)
            raise CoreConnectionError("audio leg never returns")

        radio._ensure_audio_transport = _fail_ensure  # type: ignore[method-assign]
        try:
            # Spend the whole budget: 3 failed attempts, FAILED once.
            # Establish the heartbeat while RX is healthy (MOR-5258): after
            # the kill no real frame can stamp it any more.
            baseline = await await_rx_heartbeat(
                radio.audio_bus, timeout=_SANITY_FIRST_FRAME_S
            )
            assert baseline is not None
            _kill_client_audio_only(radio)
            await _drive_rx_silent(radio, baseline)
            assert await await_until(
                lambda: (
                    radio.audio_session._rx_repair._audio_silence_repair_task is None
                    and len(ensure_calls) == 3
                ),
                timeout=15.0,
            ), f"expected 3 attempts and a finished task, got {len(ensure_calls)}"
            assert recovery == [AudioRecoveryState.FAILED]
            assert radio.audio_session._rx_repair._audio_silence_repair_attempts == 3

            # The settled episode baseline (MOR-5247 r2): the failed
            # repair's finalizer settles its baseline at the newest stamp
            # seen while it ran (radio.py finalizer) — a buffered
            # pre-death frame can have advanced it past ``baseline``.
            # Capture that settled value now, before the external rebuild,
            # and judge post-rebuild recovery against it: concealment
            # after the rebuild must not pass on the settled stamp.
            settled_baseline = radio.audio_bus.last_rx_frame_monotonic
            assert settled_baseline is not None

            # Another path fixes audio (a soft reconnect tail's reestablish,
            # or demand dropped and re-added): the session goes straight
            # back to RX_ONLY, so no rx_resumed is emitted on this path.
            radio._ensure_audio_transport = orig_ensure  # type: ignore[method-assign]
            await radio._teardown_audio_transport()
            await radio._ensure_audio_transport()
            await radio.audio_session.reestablish()
            _drain(sub)
            assert await _next_frame_or_none(sub, RESUME_BOUND_S) is not None
            repaired_teardowns = len(teardown_calls)

            # A new real death gets a fresh budget and is repaired again.
            # Kill first, then drain: only post-death frames may pass.
            session = radio.audio_session

            # While RX is still live, require a heartbeat past the settled
            # episode baseline captured above (MOR-5247 r2, was the
            # pre-first-death ``baseline``): the first post-rebuild packet
            # may be concealment filler (never stamped), and the settled
            # stamp would make the scheduler correctly decline another
            # repair.
            fresh_heartbeat = await await_rx_heartbeat(
                radio.audio_bus,
                baseline=settled_baseline,
                timeout=_SANITY_FIRST_FRAME_S,
            )

            async def die_and_repair() -> None:
                _kill_client_audio_only(radio)
                await _await_rx_playout_drained(radio)
                _drain(sub)
                # Drive the 3 s silence DECISION deterministically (MOR-4214):
                # the same ManualClock advance the two_rx_silent test uses for
                # its later-watchdog edge. The liveness budget is a decision
                # threshold, not a real-time wait: the repair execution and
                # the frames below stay real, and the real watchdog firing
                # later sees RECOVERING with a stale heartbeat and schedules
                # nothing new. The decision reuses the live-established
                # stamp above without waiting on future ingress.
                decision = ManualClock(
                    start=max(
                        radio.audio_bus.last_rx_frame_monotonic or fresh_heartbeat,
                        fresh_heartbeat,
                        session._rx_armed_at,
                    )
                )
                advance_rx_silence(decision)
                with monkeypatch.context() as patch:
                    patch.setattr(session, "_monotonic", decision)
                    async with session._lock:
                        session._check_liveness_locked()
                task = radio.audio_session._rx_repair._audio_silence_repair_task
                assert task is not None, (
                    "MOR-3401 r3: rx_silent after the second death scheduled no "
                    "repair — the budget spent on the first episode leaked"
                )
                await asyncio.shield(task)
                assert len(teardown_calls) > repaired_teardowns, (
                    "no repair round ran for the second death"
                )

            # Fresh frames on a fresh subscription: the old queue can still
            # hold a buffered pre-death frame that would pass vacuously.
            frame = await _resume_within_one_deadline(
                die_and_repair,
                lambda: session.subscribe_rx("post-repair-second"),
            )
            assert frame is not None, (
                "MOR-3401 r3: no fresh frames after the second death was repaired"
            )
        finally:
            radio._ensure_audio_transport = orig_ensure  # type: ignore[method-assign]
            restore_teardown()
        await sub.release()
    finally:
        await stack.aclose()


class _SlowSub:
    """A subscription whose first frame arrives ``delay_s`` after the ask."""

    def __init__(self, delay_s: float) -> None:
        self._delay_s = delay_s

    async def get(self, timeout: float) -> object:
        await asyncio.sleep(self._delay_s)
        return object()

    async def release(self) -> None:
        return None


@pytest.mark.timeout(30)
async def test_resume_deadline_is_shared_across_repair_and_fresh_frame(
    virtual_clock: VirtualClock,
) -> None:
    """Negative control (MOR-4214): the 10 s bound covers repair AND the fresh
    frame together. Each stage takes under 10 s, together 12 s: rejected. The
    same stages at 4 s + 4 s pass, so the control is not just always red."""

    async def run(repair_s: float, frame_s: float) -> object:
        async def die_and_repair() -> None:
            await asyncio.sleep(repair_s)

        async def subscribe() -> _SlowSub:
            return _SlowSub(frame_s)

        task = asyncio.ensure_future(
            _resume_within_one_deadline(die_and_repair, subscribe)
        )
        await virtual_clock.elapse(RESUME_BOUND_S + 2.0)
        assert task.done()
        return await task

    assert await run(4.0, 4.0) is not None
    with pytest.raises(TimeoutError):
        await run(6.0, 6.0)


@pytest.mark.parametrize("healthy_frame_before_death", [False, True])
async def test_successful_rounds_without_frames_cap_and_report_failed(
    monkeypatch: pytest.MonkeyPatch,
    healthy_frame_before_death: bool,
) -> None:
    """Rounds that re-arm the leg but never see an RX frame still cap out
    (MOR-3401 r3): exactly 3 attempts, one FAILED, then no further
    attempts — no endless teardown/reestablish loop.

    MOR-4214: one successful-but-frameless round ends its repair task, so
    rounds 2 and 3 are re-triggered by the session watchdog's next
    rx_silent — three liveness waits of RX_LIVENESS_TIMEOUT_S plus the
    watchdog interval each. Those are DECISION thresholds, not real-time
    waits: they are driven on a ManualClock here (the
    test_two_rx_silent_start_one_repair_task later-watchdog-edge
    precedent), and the real watchdog loop is stubbed so wall time cannot
    add or delay an edge. The repair itself — backoff sleeps, the rebuild,
    and the final round's frame observation window — runs for real.
    """
    stack = await soak_driver._start_simulator_stack()
    try:
        radio = stack.radio
        recovery: list[AudioRecoveryState] = []
        radio._on_audio_recovery = recovery.append
        session = radio.audio_session

        bus = radio.audio_bus
        sub = await session.subscribe_rx("web-audio")
        first_frame = await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S)
        assert first_frame is not None
        initial_heartbeat = await await_rx_heartbeat(bus, timeout=_SANITY_FIRST_FRAME_S)

        teardown_calls, restore_teardown = _spy_method(
            radio, "_teardown_audio_transport"
        )
        orig_ensure = radio._ensure_audio_transport
        orig_reestablish = session._reestablish_locked
        reestablished: list[int] = []
        release_reader = asyncio.Event()
        reader_started = asyncio.Event()

        async def _dead_ensure(*, reestablish: bool = True) -> None:
            await orig_ensure(reestablish=reestablish)
            # The new leg is dead on arrival, but the call succeeds: the
            # radio accepted the handshake yet sends no RX frames. The RX
            # callback is only (re-)registered by reestablish below, so no
            # frame can slip through between the rebuild and the kill.
            _kill_client_audio_only(radio)
            # A setup burst arrived before re-arm, then ingress stopped.
            transport = radio._audio_transport
            assert transport is not None
            _drain(transport._packet_queue)
            for seq in range(bus._jitter_depth):
                raw = build_audio_packet(
                    first_frame.data,
                    sender_id=transport.remote_id,
                    receiver_id=transport.my_id,
                    send_seq=seq,
                    ident=first_frame.ident,
                )
                transport._route_data_packet(raw, 0, seq, transport.remote_id)
            assert transport._packet_queue.qsize() == bus._jitter_depth
            receive_packet = transport.receive_packet

            async def delayed_receive(timeout: float = 5.0) -> bytes:
                await release_reader.wait()
                reader_started.set()
                return await receive_packet(timeout)

            monkeypatch.setattr(transport, "receive_packet", delayed_receive)

        async def _spy_reestablish() -> None:
            await orig_reestablish()
            reestablished.append(1)

        radio._ensure_audio_transport = _dead_ensure  # type: ignore[method-assign]
        session._reestablish_locked = _spy_reestablish  # type: ignore[method-assign]

        # Inject the watchdog loop so wall time cannot add an unrequested
        # edge (the test_two_rx_silent_start_one_repair_task precedent);
        # every rx_silent below comes from a driven liveness decision.
        watchdog = session._watchdog_task
        assert watchdog is not None
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)
        monkeypatch.setattr(session, "_watchdog_loop", asyncio.Event().wait)

        if healthy_frame_before_death:
            # Force healthy delivery across the watchdog-stop yield. A
            # negative-control baseline taken before it would be stale.
            assert await await_until(
                lambda: bus.last_rx_frame_monotonic != initial_heartbeat,
                timeout=RESUME_BOUND_S,
                description="healthy RX during watchdog shutdown",
            )

        async def _drive_rx_silent() -> None:
            """One liveness DECISION, driven deterministically (MOR-4214):
            the same ManualClock advance the spent-budget and two_rx_silent
            tests use. The repair execution and frame observation stay
            real; only the decision threshold is driven. The heartbeat is
            read, never waited on (MOR-5258): after the kill plus stop_rx
            no real frame can stamp a fresh one, so a wait could never
            succeed filler-first — and the value must be the frozen
            post-stop stamp, not an older pre-setup one, or the decision
            would fall short of the liveness threshold."""
            heartbeat = bus.last_rx_frame_monotonic
            assert heartbeat is not None, "no RX heartbeat to drive silence from"
            decision = ManualClock(start=max(heartbeat, session._rx_armed_at))
            advance_rx_silence(decision)
            with monkeypatch.context() as patch:
                patch.setattr(session, "_monotonic", decision)
                async with session._lock:
                    session._check_liveness_locked()

        try:
            _kill_client_audio_only(radio)
            # Closing UDP does not stop its consumer. Join the original
            # reader before taking the stable negative-control heartbeat.
            await radio.stop_rx()
            _drain(sub)
            heartbeat_before_death = bus.last_rx_frame_monotonic

            # One driven decision per round. Each successful-but-frameless
            # round ends its own task; the next edge continues the SAME
            # episode (no frames since the settled baseline, same CI-V
            # epoch), so the budget carries over: 1 s backoff before round
            # 2, 2 s before round 3, and the third round observes frames
            # for RX_LIVENESS_TIMEOUT_S before reporting FAILED once.
            for round_no in range(1, 4):
                release_reader.clear()
                reader_started.clear()
                await _drive_rx_silent()
                task = radio.audio_session._rx_repair._audio_silence_repair_task
                assert task is not None, (
                    f"round {round_no}: rx_silent scheduled no repair task"
                )
                assert await await_until(
                    lambda: len(reestablished) == round_no, timeout=RESUME_BOUND_S
                )
                if round_no < 3:
                    # Let the baseline settle before the queued reader runs.
                    await asyncio.wait_for(asyncio.shield(task), RESUME_BOUND_S)
                release_reader.set()
                assert await await_until(
                    lambda: (
                        reader_started.is_set()
                        and radio._audio_transport._packet_queue.empty()
                    ),
                    timeout=RESUME_BOUND_S,
                    description=f"round {round_no} queued RX retired or consumed",
                )
                await asyncio.wait_for(asyncio.shield(task), RESUME_BOUND_S)
                assert bus.last_rx_frame_monotonic == heartbeat_before_death
                assert radio.audio_session._rx_repair._audio_silence_repair_task is None
                assert (
                    radio.audio_session._rx_repair._audio_silence_repair_attempts
                    == round_no
                )
                assert session.rx_restore_failed is (round_no == 3)
                assert len(reestablished) == round_no
                assert recovery == (
                    [AudioRecoveryState.FAILED] if round_no == 3 else []
                )

            # Every round genuinely re-armed the leg…
            assert len(reestablished) == 3
            # …exactly 3 attempts, then silence: later rx_silent edges —
            # the ones the old ≥ 5 s wall wait collected from the real
            # watchdog — schedule nothing with the budget spent.
            assert len(teardown_calls) == 3
            for _ in range(2):
                await _drive_rx_silent()
                assert (
                    radio.audio_session._rx_repair._audio_silence_repair_task is None
                ), "a spent budget still scheduled a repair"
            assert len(teardown_calls) == 3
            assert len(reestablished) == 3
            assert radio.audio_session._rx_repair._audio_silence_repair_attempts == 3
            assert recovery == [AudioRecoveryState.FAILED]

            # Positive control: new ingress after re-arm still reaches the
            # unmodified bus callback and opens a fresh repair episode.
            transport = radio._audio_transport
            assert transport is not None
            stream = radio._audio_stream
            assert stream is not None
            playout = stream._jitter_buffer
            assert isinstance(playout, _RxPlayoutBuffer)
            async with VirtualClock.on_running_loop() as clock:
                with monkeypatch.context() as patch:
                    patch.setattr(playout, "clock", clock)
                    for seq in range(bus._jitter_depth):
                        raw = build_audio_packet(
                            first_frame.data,
                            sender_id=transport.remote_id,
                            receiver_id=transport.my_id,
                            send_seq=seq,
                            ident=first_frame.ident,
                        )
                        transport._route_data_packet(raw, 0, seq, transport.remote_id)
                    await clock.elapse(_RX_MIN_DELAY)
                    packet = sub.get_nowait()
                    assert packet is not None and not packet.concealed
            assert bus.last_rx_frame_monotonic != heartbeat_before_death
            assert session.state is AudioSessionState.RECOVERING
            # The real watchdog is disabled above. Observe the fresh
            # heartbeat before advancing to a later silence decision:
            # RECOVERING handles rx_resumed, not another rx_silent edge.
            heartbeat = bus.last_rx_frame_monotonic
            assert heartbeat is not None
            with monkeypatch.context() as patch:
                patch.setattr(session, "_monotonic", ManualClock(start=heartbeat))
                async with session._lock:
                    session._check_liveness_locked()
            assert session.state is AudioSessionState.RX_ONLY, (
                "fresh RX was not observed by a healthy liveness decision"
            )
            assert radio.audio_session._rx_repair._audio_silence_repair_attempts == 0
            assert session.rx_restore_failed is False
            await _drive_rx_silent()
            task = radio.audio_session._rx_repair._audio_silence_repair_task
            assert task is not None, "fresh ingress did not reopen the episode"
            await asyncio.wait_for(asyncio.shield(task), RESUME_BOUND_S)
            assert radio.audio_session._rx_repair._audio_silence_repair_attempts == 1
            assert len(teardown_calls) == 4
            assert len(reestablished) == 4
            assert recovery == [AudioRecoveryState.FAILED]
        finally:
            radio._ensure_audio_transport = orig_ensure  # type: ignore[method-assign]
            session._reestablish_locked = orig_reestablish  # type: ignore[method-assign]
            restore_teardown()
        await sub.release()
    finally:
        await stack.aclose()


async def test_frames_resumed_during_backoff_stop_repair_without_teardown() -> None:
    """Frames resuming during the backoff end the silence (MOR-3401 r3,
    review finding 3): the repair stops without another teardown."""
    stack = await soak_driver._start_simulator_stack()
    try:
        radio = stack.radio
        recovery: list[AudioRecoveryState] = []
        radio._on_audio_recovery = recovery.append

        sub = await radio.audio_session.subscribe_rx("web-audio")
        assert await _next_frame_or_none(sub, _SANITY_FIRST_FRAME_S) is not None

        teardown_calls, restore_teardown = _spy_method(
            radio, "_teardown_audio_transport"
        )
        orig_ensure = radio._ensure_audio_transport
        ensure_calls: list[int] = []

        async def _fail_ensure(*, reestablish: bool = True) -> None:
            ensure_calls.append(1)
            raise CoreConnectionError("audio leg never returns")

        radio._ensure_audio_transport = _fail_ensure  # type: ignore[method-assign]
        # The healing below must land strictly inside the repair's 1 s
        # backoff on every runner (MOR-7040): on a loaded runner the
        # wall-clock healing lands past the backoff, the repair runs a
        # second round and tears down once more. The repair reads
        # ``sleep`` off its own module, so a facade heals the leg at the
        # start of the backoff sleep instead of racing it in wall time.
        heal_started = False
        healed = asyncio.Event()

        async def _heal_during_backoff() -> None:
            radio._ensure_audio_transport = orig_ensure  # type: ignore[method-assign]
            await radio._teardown_audio_transport()
            await radio._ensure_audio_transport()
            await radio.audio_session.reestablish()
            _drain(sub)
            assert await _next_frame_or_none(sub, 2.0) is not None
            healed.set()

        _real_repair_asyncio = rx_repair.asyncio

        class _HealDuringBackoffAsyncio:
            """``asyncio`` facade for the repair module (MOR-7040).

            Forwards everything except ``sleep``: the first backoff-length
            sleep heals the audio leg first, so the healed frames always
            predate the repair's wake-up.
            """

            def __init__(self, real: Any) -> None:
                self._real = real

            def __getattr__(self, name: str) -> Any:
                return getattr(self._real, name)

            async def sleep(self, delay: float) -> None:
                nonlocal heal_started
                if not heal_started and delay >= 0.5:
                    heal_started = True
                    await _heal_during_backoff()
                await self._real.sleep(delay)

        rx_repair.asyncio = _HealDuringBackoffAsyncio(_real_repair_asyncio)  # type: ignore[assignment]
        try:
            heartbeat = await await_rx_heartbeat(
                radio.audio_bus, timeout=_SANITY_FIRST_FRAME_S
            )
            assert heartbeat is not None
            _kill_client_audio_only(radio)
            await _drive_rx_silent(radio, heartbeat)
            # Round 1 fails; the task now sleeps the 1 s backoff, and the
            # facade above heals the leg inside that sleep: frames flow
            # again before the repair wakes up.
            assert await await_until(lambda: len(ensure_calls) >= 1, timeout=8.0)
            task = radio.audio_session._rx_repair._audio_silence_repair_task
            assert task is not None

            # The healing runs inside the task's sleep and takes as long as the
            # host needs; the bound on the task starts when it has finished.
            assert await await_until(
                lambda: healed.is_set() or task.done(), timeout=8.0
            )
            assert healed.is_set(), task

            # Past every backoff window the repair ran no second round: one
            # teardown from the repair, one from the healing path.
            await asyncio.wait_for(asyncio.shield(task), 3.0)
            assert len(teardown_calls) == 2
            assert recovery == []
        finally:
            rx_repair.asyncio = _real_repair_asyncio  # type: ignore[assignment]
            radio._ensure_audio_transport = orig_ensure  # type: ignore[method-assign]
            restore_teardown()
        await sub.release()
    finally:
        await stack.aclose()
