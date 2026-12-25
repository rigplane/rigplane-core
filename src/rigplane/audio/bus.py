"""AudioBus — pub/sub distribution for radio audio streams.

Provides a fan-out mechanism so multiple consumers (WebSocket broadcaster,
virtual audio bridge, WAV recorder, etc.) can independently subscribe to
the same audio stream from the radio.

Architecture::

    Radio ──(opus packets)──► AudioBus ──► subscriber 1 (browser)
                                       ──► subscriber 2 (virtual cable)
                                       ──► subscriber 3 (recorder)
                                       ──► ...

Usage::

    bus = AudioBus(radio)

    # Subscribe — returns an async context manager
    sub = bus.subscribe(name="wsjt-bridge")
    await sub.start()
    async for packet in sub:
        process(packet)
    sub.stop()

    # Or with async context manager:
    async with bus.subscribe(name="recorder") as sub:
        async for packet in sub:
            save(packet)

Lifecycle:
    - First subscriber triggers ``radio.start_rx()`` (or the legacy
      ``radio.start_audio_rx_opus()`` for radios without the neutral
      AudioTransport surface)
    - Last subscriber removal triggers ``radio.stop_rx()`` (or the legacy
      ``radio.stop_audio_rx_opus()``)
    - Subscribers can join/leave at any time
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from rigplane.audio.backend import AudioLibraryMissingError
from rigplane.audio.usb_driver import (
    AudioAlreadyStartedError,
    audio_start_failure_reason,
)
from rigplane.dsp.tap_registry import TapRegistry

if TYPE_CHECKING:
    from rigplane.audio import AudioPacket
    from rigplane.audio.lan_stream import AudioStatsValue

logger = logging.getLogger(__name__)

__all__ = ["STAGE_RX_PCM", "STAGE_RX_POST_DSP", "AudioBus", "AudioSubscription"]

# ── Named RX tap stages (MOR-565, ADR §3.7 "observable by construction") ─────
#
# Uniform stage-naming scheme for passive PCM tap points along the RX tract.
# Only stages with a live frame source today have an instantiated
# :class:`~rigplane.dsp.tap_registry.TapRegistry`:
#
#   ``rx.pcm``      — radio-native RX frames at the AudioBus fan-out
#                     (post jitter-buffer/decode by the radio transport,
#                     pre-DSP). Hosted on :class:`AudioBus`.
#   ``rx.post_dsp`` — decoded PCM16 after the broadcaster's optional DSP
#                     pipeline. Hosted on ``AudioBroadcaster``
#                     (``rigplane.web.handlers.audio``) — this is the
#                     pre-existing ``_tap_registry``, renamed into the scheme.
#
# Reserved stage names (documented, NOT instantiated — no producer yet):
# ``rx.raw`` (pre jitter-buffer wire payload), ``rx.egress`` (per-consumer
# transport frames), ``tx.pcm`` / ``tx.egress`` (TX-side mirror stages).
# Asking a host for a reserved stage raises ``KeyError`` by design.
STAGE_RX_PCM = "rx.pcm"
STAGE_RX_POST_DSP = "rx.post_dsp"

_DEFAULT_QUEUE_SIZE = 64

#: Freshness window for the frame-based "already started" verdict on a
#: re-arm (MOR-6056): an "already started" answer only means "live" while
#: the bus heartbeat is younger than this — the same 3 s the session's
#: liveness watchdog applies (``AudioSession.RX_LIVENESS_TIMEOUT_S``),
#: duplicated here because the session imports the bus, never the other
#: way around.
_RX_REARM_FRAMES_FRESH_S: float = 3.0
_DEFAULT_CLOSE_TIMEOUT = 2.0


@runtime_checkable
class DeadAudioCaptureClosable(Protocol):
    """A radio that can close the audio capture the frames proved dead
    (MOR-6056).

    Only a USB-capture radio offers this (its close also drops the dead
    transmit leg of the same device and invalidates the USB tree read,
    which a PortAudio re-scan needs). A LAN radio does not, so the
    frame-verdict re-arm never touches it — typed, no ``getattr`` guess.
    """

    async def close_dead_audio_capture(self) -> None:
        """Close the dead capture (and the dead TX leg of the device)."""
        ...


def _accepts_jitter_depth(start_rx: Any) -> bool:
    """True when *start_rx* accepts a ``jitter_depth`` keyword argument.

    The neutral ``AudioTransport.start_rx`` is minimal (callback only); the
    LAN mixin widens it with a keyword-optional ``jitter_depth`` (MOR-539)
    while the serial and Yaesu implementations do not (MOR-540/541).
    """
    try:
        parameters = inspect.signature(start_rx).parameters
    except (TypeError, ValueError):  # pragma: no cover — exotic callables
        return False
    if "jitter_depth" in parameters:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())


class AudioSubscription:
    """A single subscriber to the audio bus.

    Receives copies of every audio packet via an internal asyncio.Queue.
    Can be iterated with ``async for`` or read manually with :meth:`get`.

    Args:
        bus: Parent AudioBus.
        name: Human-readable subscriber name (for logging).
        queue_size: Maximum buffered packets before dropping.
    """

    def __init__(
        self,
        bus: AudioBus,
        name: str = "",
        queue_size: int = _DEFAULT_QUEUE_SIZE,
    ) -> None:
        self._bus = bus
        self.name = name or f"sub-{id(self):x}"
        self._queue: asyncio.Queue[AudioPacket | None] = asyncio.Queue(
            maxsize=queue_size,
        )
        self._active = False
        self._close_task: asyncio.Task[None] | None = None
        self._dropped = 0
        self._received = 0

    @property
    def active(self) -> bool:
        return self._active

    @property
    def dropped(self) -> int:
        """Packets evicted (oldest first) because this subscriber's queue was full."""
        return self._dropped

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "active": self._active,
            "received": self._received,
            "dropped": self._dropped,
            "queued": self._queue.qsize(),
        }

    async def start(self) -> None:
        """Activate this subscription (registers with the bus).

        Raises if this subscription's demand triggers the radio RX start
        and the start fails (MOR-582): the subscription is left inactive
        and unregistered — never "attached" to a bus that is not receiving.
        """
        if self._active:
            return
        if self._close_task is not None and not self._close_task.done():
            await self._close_task
        self._active = True
        try:
            await self._bus._add_subscriber(self)
        except BaseException:
            self._active = False
            raise

    def stop(self) -> None:
        """Deactivate this subscription and schedule bus removal.

        This method is intentionally synchronous for backward compatibility.
        Prefer :meth:`aclose` in async teardown paths when callers need to know
        removal has completed.
        """
        if not self._active:
            return
        self._active = False
        self._schedule_close()

    async def aclose(self, timeout: float | None = _DEFAULT_CLOSE_TIMEOUT) -> None:
        """Deactivate this subscription and await bus removal.

        Args:
            timeout: Maximum seconds to wait for teardown. ``None`` disables
                the timeout for callers that intentionally want unbounded
                cleanup.
        """
        if not self._active and self._close_task is None:
            return
        self._active = False

        task = self._close_task
        if task is None:
            close_coro = self._bus._remove_subscriber(self)
            if timeout is None:
                await close_coro
            else:
                try:
                    await asyncio.wait_for(close_coro, timeout=timeout)
                except asyncio.TimeoutError:
                    logger.warning(
                        "audio-bus: timed out closing subscriber %r",
                        self.name,
                    )
            return

        try:
            if timeout is None:
                await task
            else:
                await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(
                "audio-bus: timed out closing subscriber %r",
                self.name,
            )
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    def _schedule_close(self) -> None:
        """Schedule async bus removal for synchronous ``stop()`` callers."""
        if self._close_task is not None and not self._close_task.done():
            return
        task = asyncio.create_task(self._bus._remove_subscriber(self))
        self._close_task = task
        task.add_done_callback(self._on_close_done)

    def _on_close_done(self, task: asyncio.Task[None]) -> None:
        if self._close_task is task:
            self._close_task = None
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug(
                "audio-bus: subscriber close task failed",
                exc_info=True,
            )

    def deliver(self, packet: AudioPacket | None) -> None:
        """Called by the bus to deliver a packet (non-blocking)."""
        if not self._active:
            return
        self._received += 1
        try:
            self._queue.put_nowait(packet)
        except asyncio.QueueFull:
            # Drop oldest, enqueue newest (sliding window)
            self._dropped += 1
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                self._queue.put_nowait(packet)
            except asyncio.QueueFull:
                pass

    async def get(self, timeout: float | None = None) -> AudioPacket | None:
        """Get the next packet (blocks until available or timeout)."""
        if timeout is not None:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        return await self._queue.get()

    def get_nowait(self) -> AudioPacket | None:
        """Get a packet without blocking (raises QueueEmpty)."""
        return self._queue.get_nowait()

    def __aiter__(self) -> AudioSubscription:
        return self

    async def __anext__(self) -> AudioPacket | None:
        if not self._active and self._queue.empty():
            raise StopAsyncIteration
        try:
            # asyncio.timeout runs in this task (unlike 3.11 wait_for's
            # helper task, which could swallow a delivered cancellation
            # when the inner get() completed in the same pass — the
            # relay-stop deadlock of MOR-3575), and it never reinterprets
            # a cancellation that was requested before this receive.
            async with asyncio.timeout(1.0):
                pkt = await self._queue.get()
        except TimeoutError:
            if not self._active:
                raise StopAsyncIteration
            # Still active — just no data yet, keep iterating
            return None
        return pkt

    async def __aenter__(self) -> AudioSubscription:
        await self.start()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()


class AudioBus:
    """Fan-out distribution bus for radio audio packets.

    Args:
        radio: A radio instance implementing AudioCapable.
        jitter_depth: Jitter buffer depth passed to radio RX start.
        monotonic: Clock stamping the RX liveness heartbeat; defaults to
            ``time.monotonic``.
        rx_stats: Optional runtime snapshot for the LAN playout diagnostics.
    """

    def __init__(
        self,
        radio: Any,
        *,
        jitter_depth: int = 5,
        monotonic: Callable[[], float] = time.monotonic,
        rx_stats: Callable[[], dict[str, AudioStatsValue]] | None = None,
    ) -> None:
        self._radio = radio
        self._jitter_depth = jitter_depth
        self._monotonic = monotonic
        self._rx_stats = rx_stats
        self._subscribers: list[AudioSubscription] = []
        self._rx_active = False
        self._lock = asyncio.Lock()
        self._rx_library_missing = False
        self._last_rx_frame_monotonic: float | None = None
        # Named RX tap stages (MOR-565): the bus hosts ``rx.pcm`` — a passive
        # observer of radio-native frames, fed alongside (never instead of)
        # the subscriber fan-out. Local-only, no telemetry (open-core).
        self._rx_pcm_taps = TapRegistry()
        self._stage_taps: dict[str, TapRegistry] = {STAGE_RX_PCM: self._rx_pcm_taps}

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    @property
    def rx_active(self) -> bool:
        return self._rx_active

    @property
    def last_rx_frame_monotonic(self) -> float | None:
        """Arrival time of the newest real RX packet seen by the bus."""
        return self._last_rx_frame_monotonic

    @property
    def stats(self) -> dict[str, Any]:
        stats: dict[str, Any] = {
            "rx_active": self._rx_active,
            "subscriber_count": len(self._subscribers),
            "last_rx_frame_monotonic": self._last_rx_frame_monotonic,
            "subscribers": [s.stats for s in self._subscribers],
        }
        if self._rx_stats is not None:
            rx_stats = self._rx_stats()
            for key in ("playout_delay_ms", "playout_target_ms"):
                stats[key] = rx_stats.get(key, 0.0)
            stats["late_playout_packets_dropped"] = rx_stats.get(
                "late_playout_packets_dropped", 0
            )
        return stats

    def subscribe(
        self,
        name: str = "",
        queue_size: int = _DEFAULT_QUEUE_SIZE,
    ) -> AudioSubscription:
        """Create a new subscription (not yet active — call start() or use as context manager)."""
        return AudioSubscription(self, name=name, queue_size=queue_size)

    def taps(self, stage: str) -> TapRegistry:
        """Return the :class:`TapRegistry` for a named RX stage on this bus.

        Only ``STAGE_RX_PCM`` is hosted here; reserved stage names raise
        ``KeyError``. Taps are attachable/detachable at runtime and add no
        cost when empty (the registry no-ops without subscribers).
        """
        return self._stage_taps[stage]

    def _on_opus_packet(self, packet: "AudioPacket | None") -> None:
        """Internal callback — distributes packet to all active subscribers."""
        if packet is not None and not packet.concealed:
            arrived = packet.received_at
            if arrived is None:
                arrived = self._monotonic()
            if (
                self._last_rx_frame_monotonic is None
                or arrived > self._last_rx_frame_monotonic
            ):
                self._last_rx_frame_monotonic = arrived
        for sub in self._subscribers:
            sub.deliver(packet)
        # ``rx.pcm`` stage tap (MOR-565): passive observer of radio-native
        # frames, fed after subscriber delivery so the hot path is untouched.
        # The empty-registry check keeps the no-tap cost to one attribute read.
        # NOTE: despite the stage name, this carries RADIO-NATIVE wire bytes
        # (not guaranteed s16le); the decode-at-ingress s16le path is the
        # MOR-591 PcmFrame ingress on the runtime audio mixin.
        if packet is not None and self._rx_pcm_taps.active:
            self._rx_pcm_taps.feed(packet.data)

    async def _add_subscriber(self, sub: AudioSubscription) -> None:
        """Register a subscriber and start RX if this is the first one.

        When this subscriber's demand triggers the RX start and the start
        fails, the registration is rolled back before the error propagates
        (MOR-582, ADR §3.4 rule 3): a subscriber must never be left
        registered on a bus that is not actually receiving.
        """
        async with self._lock:
            added = sub not in self._subscribers
            if added:
                self._subscribers.append(sub)
                logger.info(
                    "audio-bus: +subscriber %r (%d total)",
                    sub.name,
                    len(self._subscribers),
                )
            if not self._rx_active and len(self._subscribers) > 0:
                try:
                    await self._start_rx()
                except BaseException:
                    if added:
                        self._subscribers.remove(sub)
                    raise

    async def _remove_subscriber(self, sub: AudioSubscription) -> None:
        """Unregister a subscriber. Stops RX if no subscribers remain."""
        async with self._lock:
            try:
                self._subscribers.remove(sub)
            except ValueError:
                pass
            logger.info(
                "audio-bus: -subscriber %r (%d remaining)",
                sub.name,
                len(self._subscribers),
            )
            if self._rx_active and len(self._subscribers) == 0:
                # Stop RX synchronously while holding the lock
                # to prevent new subscribers from seeing a dying stream
                await self._stop_rx()

    async def _begin_rx(self) -> None:
        """Invoke radio RX start, preferring the neutral AudioTransport surface.

        Falls back to the legacy ``start_audio_rx_opus`` for radios that only
        implement the Opus-specific surface (third-party/Pro radios, MOR-542).
        ``jitter_depth`` is threaded through only when the implementation
        accepts it — the minimal ``AudioTransport.start_rx`` takes the
        callback alone.
        """
        start_rx = getattr(self._radio, "start_rx", None)
        if start_rx is None:
            await self._radio.start_audio_rx_opus(
                self._on_opus_packet,
                jitter_depth=self._jitter_depth,
            )
        elif _accepts_jitter_depth(start_rx):
            await start_rx(self._on_opus_packet, jitter_depth=self._jitter_depth)
        else:
            await start_rx(self._on_opus_packet)

    async def _start_rx(self) -> None:
        """Start receiving audio from the radio.

        A start failure is NOT swallowed (MOR-582, ADR §3.4 rule 3): the
        demanding caller must never believe it is attached to a live
        stream. The radio error is chained into a ``RuntimeError`` so every
        backend surfaces the same exception type to subscribers;
        ``rx_active`` stays False, reflecting reality.
        """
        if self._rx_active:
            return
        if self._rx_library_missing:
            raise RuntimeError(
                f"radio RX failed to start: {AudioLibraryMissingError.MESSAGE}"
            ) from AudioLibraryMissingError()
        try:
            await self._begin_rx()
        except Exception as exc:
            if audio_start_failure_reason(exc) == "audio_library_missing":
                self._rx_library_missing = True
                logger.warning("audio-bus: %s", AudioLibraryMissingError.MESSAGE)
                raise RuntimeError(f"radio RX failed to start: {exc}") from exc
            logger.exception("audio-bus: failed to start RX")
            raise RuntimeError(f"radio RX failed to start: {exc}") from exc
        self._rx_active = True
        logger.info("audio-bus: RX started")

    async def reset_rx_start_failure(self) -> None:
        """Allow an explicit RX retry after a missing native audio library."""
        async with self._lock:
            self._rx_library_missing = False

    async def restart_rx(self, *, frames_decide: bool = False) -> None:
        """Re-establish RX on the radio using the bus's own callback.

        Used after a half-duplex TX cycle (e.g. the web poller's PTT-off
        transition on Icom CI-V backends): the radio's single-slot RX
        callback must be restored to :meth:`_on_opus_packet` so subscribers
        keep receiving frames. No-op when the bus has no active subscribers.

        A re-arm failure is non-fatal for the established session (a hiccup
        must not crash healthy subscribers) but never masked as success:
        ``rx_active`` drops to False so stats and the recovery watchdog see
        the dead RX leg (MOR-582).

        ``frames_decide`` (MOR-6056) says who is asking. The default is
        the re-arm after a transmission: an "already started" answer means
        the stream is live, as it always has (MOR-582) — a radio that
        delivers no receive frames while it transmits keeps its stream,
        and a stream that really died is the liveness watchdog's to find.
        ``True`` is the repair-round re-arm: there the FRAMES decide,
        never the kind of radio — but only a radio offering
        ``DeadAudioCaptureClosable`` (a USB capture) is ever closed; any
        other radio (LAN) keeps the PR 1 verdict. While the bus heartbeat
        is fresh the running stream is live and is not touched; an
        "already started" with no frames arriving is a dead stream (a USB
        capture whose device vanished under it) and is closed first, then
        re-opened fresh. The heartbeat is read under the bus lock: a
        late first frame is the session's liveness watchdog's to see —
        the repair round runs only once the watchdog has declared the
        silence (``AudioSession`` RECOVERING, ``RxSilenceRepair``).
        """
        async with self._lock:
            if not self._subscribers:
                return
            try:
                await self._begin_rx()
            except AudioAlreadyStartedError:
                if frames_decide and await self._close_dead_rx_locked():
                    logger.info(
                        "audio-bus: 'already started' with no RX frames on re-arm "
                        "— the dead stream was closed; reopening fresh"
                    )
                    try:
                        await self._begin_rx()
                    except Exception:
                        self._rx_active = False
                        logger.exception("audio-bus: failed to re-arm RX")
                        return
                    self._rx_active = True
                    logger.info("audio-bus: RX re-armed on a fresh stream")
                    return
                self._rx_active = True
                logger.debug("audio-bus: RX already live on re-arm", exc_info=True)
                return
            except Exception:
                self._rx_active = False
                logger.exception("audio-bus: failed to re-arm RX")
                return
            self._rx_active = True
            logger.info("audio-bus: RX re-armed after TX")

    def _rearm_frames_fresh(self) -> bool:
        """Whether RX frames are arriving on the current stream right now.

        The same freshness window the session's liveness watchdog applies
        (``AudioSession.RX_LIVENESS_TIMEOUT_S``), duplicated as a constant
        here because the session imports the bus, never the other way.
        """
        last = self._last_rx_frame_monotonic
        return last is not None and self._monotonic() - last < _RX_REARM_FRAMES_FRESH_S

    async def close_dead_rx(self) -> bool:
        """Close the capture the FRAMES proved dead, both legs of its
        device, under the bus lock (MOR-6056).

        The session's re-establish edge calls it before it reads the
        transmit leg: a dead duplex stream still reads as a live TX leg,
        and without this close the edge hands the device to plain receive
        (``stop_tx`` with an RX callback wired), has the repair re-arm
        close that and open another, then opens the duplex — three device
        opens where one is due, and a frame of such a temporary stream
        reads as restored sound. The verdict is the one :meth:`restart_rx`
        applies with ``frames_decide``: while the bus heartbeat is fresh
        the running stream is live and nothing is closed, and a radio
        without ``DeadAudioCaptureClosable`` (LAN) is never closed.
        Returns whether a stream was closed.
        """
        async with self._lock:
            return await self._close_dead_rx_locked()

    async def _close_dead_rx_locked(self) -> bool:
        """The frame verdict of a re-arm; the caller holds the bus lock."""
        if self._rearm_frames_fresh():
            return False
        return await self._force_close_rx()

    async def _force_close_rx(self) -> bool:
        """Best-effort close of a stream the frames proved dead.

        Only a radio offering the typed ``DeadAudioCaptureClosable``
        surface (a USB capture, MOR-6056) is closed: its close also drops
        the dead transmit leg of the same device and invalidates the USB
        tree read, which a PortAudio re-scan needs before the returned
        device becomes visible to the reopen. Any other radio (LAN)
        answers False and keeps the PR 1 verdict: "already started" means
        live.
        """
        radio = self._radio
        if not isinstance(radio, DeadAudioCaptureClosable):
            return False
        self._rx_active = False
        try:
            await radio.close_dead_audio_capture()
        except Exception:
            logger.debug("audio-bus: closing the dead RX stream failed", exc_info=True)
        return True

    async def _stop_rx(self) -> None:
        """Stop receiving audio from the radio."""
        if not self._rx_active:
            return
        self._rx_active = False
        try:
            stop_rx = getattr(self._radio, "stop_rx", None)
            if stop_rx is not None:
                await stop_rx()
            else:
                await self._radio.stop_audio_rx_opus()
            logger.info("audio-bus: RX stopped")
        except Exception:
            logger.debug("audio-bus: stop RX error", exc_info=True)

    async def stop(self) -> None:
        """Stop the bus and all subscribers."""
        for sub in list(self._subscribers):
            await sub.aclose()
        if self._rx_active:
            await self._stop_rx()
