"""One acknowledged scope-control session shared by SDK and web consumers."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Literal, Protocol, TypeAlias, cast

from rigplane.core.types import ScopeFixedEdge
from rigplane.core.exceptions import (
    CommandError,
    CommandRejectedError,
    ConnectionError,
    TimeoutError,
)
from rigplane.runtime.radio_scope_source import SPAN_APPLICABLE_SCOPE_MODES
from rigplane.scope import ScopeFrame
from rigplane.scope.models import ScopeDemand

logger = logging.getLogger(__name__)

SCOPE_RECOVERY_SILENCE_SECONDS = 5.0
SCOPE_RECOVERY_FRAME_WAIT_SECONDS = 30.0
_HIDDEN_FLAG_READ_LIMIT = 3

ScopeSetting: TypeAlias = Literal[
    "scope_on", "output_on", "mode", "span", "edge", "fixed_edge", "dual"
]
ScopeValue: TypeAlias = bool | int | ScopeFixedEdge

# MOR-5640: why the panorama is hidden though it is demanded. ``scope_off``
# is the radio's panel scope (0x27 0x10) reading OFF, ``output_off`` the
# waveform output (0x27 0x11) reading OFF, and ``scope_paused`` a live panel
# OFF after streaming with the panel ON. ``silent`` covers stopped frames
# (MOR-3690) or recovery without a frame before its deadline.
ScopeHiddenCause: TypeAlias = Literal[
    "scope_off", "output_off", "silent", "scope_paused"
]


@dataclass(frozen=True)
class ScopeState:
    scope_on: bool
    output_on: bool
    mode: int | None = 0
    span: int | None = 2
    edge: int | None = 1
    dual: bool = False


@dataclass(frozen=True)
class ScopeSessionHealth:
    hidden: bool | None
    last_frame_at: float | None
    out_of_range: bool
    # The state behind a True ``hidden``; None when hidden is None or False.
    cause: ScopeHiddenCause | None = None
    flag_readback: tuple[bool, bool] | None = None


@dataclass(frozen=True)
class ScopeHiddenDiagnostics:
    """The evidence published when scope-health flips to hidden (MOR-5640)."""

    scope_on: bool | None
    output_on: bool | None
    seconds_since_frame: float | None
    last_frames_all_zero: bool | None


class ScopeSession:
    def __init__(
        self,
        read: Callable[[], Awaitable[ScopeState]],
        write: Callable[[ScopeSetting, ScopeValue, int], Awaitable[None]],
        read_fixed: Callable[[int, int], Awaitable[ScopeFixedEdge]] | None = None,
        read_receiver: Callable[[int], Awaitable[ScopeState]] | None = None,
        frequency: Callable[[int], float] | None = None,
        spans: tuple[int, ...] = (),
        tx_probe: Callable[[], bool] | None = None,
        *,
        ready: bool = False,
        read_dual: Callable[[], Awaitable[bool]] | None = None,
        validate: Callable[[ScopeSetting, ScopeValue, int], object] | None = None,
        # False for a radio that shows one receiver's scope at a time (its
        # profile has no 27 13 command): no dual write, the operator's
        # MAIN/SUB scope selection (27 12) decides what is streamed.
        has_dual: bool = True,
        clock: Callable[[], float] = time.monotonic,
        # Web viewers vanish transiently (phone rotation, quick
        # reconnect): the last web demand waits this long before the
        # radio's original settings are restored, so a subscriber that
        # returns within it cancels the restore silently (MOR-5420).
        # Explicit SDK releases bypass the wait in set_demand.
        disable_grace_seconds: float = 5,
        silence_seconds: float = 5,
        hidden_grace_seconds: float = 30,
    ) -> None:
        self._validate = validate
        self._read_dual = read_dual
        self._has_dual = has_dual
        self._read = read
        self._write = write
        self._read_fixed = read_fixed
        self._read_receiver = read_receiver
        self._frequency = frequency
        self._spans = spans
        self.tx_probe = tx_probe
        self._lock = asyncio.Lock()
        self._ready = ready
        self._tx = bool(tx_probe and tx_probe())
        self._demands: dict[str, ScopeDemand] = {}
        self._clock = clock
        self._grace = disable_grace_seconds
        self._silence = silence_seconds
        self.hidden_grace_seconds = hidden_grace_seconds
        self._hidden_at: float | None = None
        self._silent_guard_deferred = False
        self._connection_epoch: int | None = None
        self._release_at: float | None = None
        self._release_task: asyncio.Task[None] | None = None
        self._last_frame_at: float | None = None
        self._out_of_range = False
        self._enabled_at: float | None = None
        # MOR-5640: the newest pixel-bearing frame's blank verdict; None
        # until one arrives (an empty-pixel frame proves nothing either way).
        self._last_frames_all_zero: bool | None = None
        self._scope_on_readback: bool | None = None
        self._output_on_readback: bool | None = None
        self._scope_on_with_frame = False
        self._hidden_flags: tuple[bool, bool] | None = None
        self._hidden_flag_reads = 0
        self._next_hidden_flag_read = 0.0
        self._reading_hidden_flags = False
        self._paused = False
        self.generation = 0
        self.observed: ScopeState | None = None
        self._original: ScopeState | None = None
        self._reread_pending = False
        self._recovery_at: float | None = None
        self._recovery_deadline: float | None = None
        self._adopt_flags = True
        # Reconnect verdicts use snapshots, while observed stays optimistic.
        self._proven: tuple[bool, bool] | None = None
        # One attempt is enabling; a retry follows a mismatching read.
        self._unverified_writes = 0
        self._desired: dict[tuple[int, ScopeSetting], ScopeValue] = {}
        self._previous: dict[tuple[int, ScopeSetting], ScopeValue | None] = {}
        # MOR-6156: settings the user asked for as settings, until applied.
        # An applied choice leaves the restore set (_settle_choices).
        self._chosen: dict[tuple[int, ScopeSetting], ScopeValue] = {}
        self._views: dict[int, ScopeState] = {}
        self._fixed: dict[tuple[int, int], ScopeFixedEdge] = {}
        self._applied: dict[tuple[int, ScopeSetting], ScopeValue] = {}
        # Last acknowledged comparison values, kept across invalidate_now
        # (which clears _applied): an unchanged reconnect report still
        # matches them, so it keeps restore ownership. Reset when a fresh
        # session captures its own state.
        self._acked: dict[tuple[int, ScopeSetting], ScopeValue] = {}
        self._uncertain: set[tuple[int, ScopeSetting]] = set()
        # Keys whose write awaits its answer (MOR-4507): nothing observed
        # meanwhile may renew their currency or release their protection.
        self._writing: set[tuple[int, ScopeSetting]] = set()
        # Span keys whose write ended (acknowledged or unanswered) and that
        # wait for the first frame after it (MOR-4532 bounded settle).
        self._settling: set[tuple[int, ScopeSetting]] = set()
        self._restore_pending = False
        # May the pending restore remember the span it puts back? Only a
        # restore from the last WEB viewer leaving may; an SDK release may not.
        self._restore_remembers_span = False
        # Per receiver: (user span preset, restored span preset), recorded
        # when the grace restore's span write succeeds.
        self._restored_spans: dict[int, tuple[int, int]] = {}
        self._event_tasks: set[asyncio.Task[None]] = set()

    @property
    def enabled(self) -> bool:
        return self.observed is not None and self.observed.output_on

    @property
    def transmitting(self) -> bool:
        """Whether this session counts the radio as transmitting.

        ``_tx`` keeps the last notice of a transmission; the reading behind
        ``tx_probe`` can expire meanwhile.
        """
        return self._tx or (self.tx_probe is not None and self.tx_probe())

    @property
    def restoring(self) -> bool:
        return self._restore_pending

    @property
    def active(self) -> bool:
        return (
            any(d.subscribers for d in self._demands.values())
            or self._original is not None
        )

    def tuned_frequency(self, receiver: int) -> float:
        if self._frequency is None:
            raise RuntimeError("scope frequency observation is unavailable")
        return self._frequency(receiver)

    async def observed_scope_mode(self, receiver: int) -> int | None:
        """The requested receiver's live radio-observed scope mode.

        Receiver-specific captures and waveform observations share
        ``_applied``; a failed capture must not hide a live observation.
        Sessions without a receiver reader fall back to the main
        snapshot; None before any observation.
        """
        async with self._lock:
            view = self._views.get(receiver)
            if view is None and self._read_receiver is not None:
                view = await self._receiver_view(receiver)
            if view is not None:
                return cast(int | None, self._applied.get((receiver, "mode")))
            if receiver != 0:
                return None
            if self.observed is not None:
                return self.observed.mode
            return self._original.mode if self._original is not None else None

    async def _receiver_view(self, receiver: int) -> ScopeState:
        """The radio's per-receiver scope state, captured once per session.

        A receiver-specific read when the session has a receiver reader
        — never the selected-receiver cache — else the session snapshot.
        Seeding ``_applied`` here matches what reconcile does when it
        captures restore state, so an early read (a follow-mode decision)
        and a late one (a write capture) share one mechanism.
        """
        if receiver not in self._views:
            view = (
                await self._read_receiver(receiver)
                if self._read_receiver is not None
                else self._original
            )
            assert view is not None
            self._views[receiver] = view
            for setting in ("mode", "span", "edge"):
                value = getattr(view, setting)
                if value is not None:
                    self._applied[receiver, setting] = value
                else:
                    # Later frames cannot supply the pre-write restore value.
                    self._previous[receiver, setting] = None
        return self._views[receiver]

    async def set_output(self, enabled: bool, *, release: bool = True) -> None:
        current = self._demands.get("web", ScopeDemand(0, 0))
        subscribers = max(1, current.subscribers) if enabled or not release else 0
        active = max(1, current.active) if enabled else 0
        await self.set_demand(ScopeDemand(subscribers, active))

    async def set_span(self, span_hz: float, receiver: int) -> None:
        """Span-only viewport write: the 0x27 0x15 preset and nothing else.

        ``span_hz`` is the profile preset value (``spans``), like
        ``set_center``'s — not the view width. No such writer existed:
        the control layer refuses a direct ``set_scope_span`` ("use the
        scope subscription view"), and ``set_center`` always pairs the
        span with a mode-0 write that would flip SCROLL-C away — so the
        subscription view's SCROLL-C follow branch (the only span-only
        caller) needs this next to ``set_center``. Goes through the
        same configure/reconcile mechanism, so it is captured for
        restore like every other setting.
        """
        await self.configure(receiver=receiver, span=self._spans.index(int(span_hz)))

    async def resume_span(self, span_hz: float, receiver: int) -> None:
        """Re-apply the span the grace restore put back, after a reconnect.

        The first returning web follow subscription consumes the
        remembered (user, restored) pair whether it matches or not.
        ``span_hz`` is the profile preset value, like ``set_span``'s.
        A consumed resume is either written now or dropped for good: it
        is never parked in the desired set, where a later reconcile
        would write it without looking at the radio again.
        """
        remembered = self._restored_spans.pop(receiver, None)
        if remembered is None or self._read_receiver is None:
            return
        user_span, restored_span = remembered
        try:
            preset = self._spans.index(int(span_hz))
        except ValueError:
            return
        if preset != user_span:
            return
        # Transmitting writes nothing: the remembered pair is already
        # consumed, as in the other drop paths, and the same drop log
        # covers it.
        if self._tx or (self.tx_probe is not None and self.tx_probe()):
            logger.info(
                "event=scope_span_resume_dropped receiver=%s restored_span=%s live=%r",
                receiver,
                restored_span,
                None,
            )
            return
        # A change on the radio wins: only a live per-receiver read (never
        # the cached span) may confirm the radio still sits on the restored
        # span; an unread, failed or differing read writes nothing.
        try:
            live = await self._read_receiver(receiver)
        except (CommandError, ConnectionError, TimeoutError, asyncio.TimeoutError):
            live = None
        if (
            live is None
            or live.mode not in SPAN_APPLICABLE_SCOPE_MODES
            or live.span != restored_span
        ):
            logger.info(
                "event=scope_span_resume_dropped receiver=%s restored_span=%s live=%r",
                receiver,
                restored_span,
                live,
            )
            return
        # The last checks and the write share one hold of the lock, so a
        # transmit that begins or a radio report that arrives while the
        # resume waits for the lock is seen here, never overwritten.
        async with self._lock:
            # A radio report observed while the read was in flight moved
            # the applied span — it wins too. Transmit may also have
            # begun during the read, so it is re-checked before the write.
            applied_span = self._applied.get((receiver, "span"))
            if (
                (applied_span is not None and applied_span != restored_span)
                or self._tx
                or (self.tx_probe is not None and self.tx_probe())
            ):
                logger.info(
                    "event=scope_span_resume_dropped receiver=%s "
                    "restored_span=%s live=%r",
                    receiver,
                    restored_span,
                    live,
                )
                return
            # Through configure's own locked body, so the span is captured
            # and restored again later; a radio failure is a follow write
            # failure (MOR-4532).
            wrote = False
            try:
                await self._configure_locked(receiver=receiver, span=preset)
            except RuntimeError:
                # Transmit began (or readiness was lost) inside the
                # reconcile, after the checks above and before the write.
                pass
            else:
                wrote = self._applied.get((receiver, "span")) == preset
            finally:
                if not wrote:
                    # The reconcile did not actually write the span
                    # (transmit began inside it, the session is not
                    # ready, the write raised): the desired span leaves
                    # with the lock, so no later reconcile writes it.
                    self._desired.pop((receiver, "span"), None)
            if not wrote:
                logger.info(
                    "event=scope_span_resume_dropped receiver=%s "
                    "restored_span=%s live=%r",
                    receiver,
                    restored_span,
                    live,
                )
                return
        logger.info(
            "event=scope_span_resumed receiver=%s span_preset_hz=%s", receiver, span_hz
        )

    async def set_center(self, center_hz: float, span_hz: float, receiver: int) -> None:
        """Center-mode viewport write.

        ``span_hz`` is the profile preset value (``spans``), not the view
        width: on Icom CI-V it is the ±half-width whose index the radio
        selects (MOR-4385).
        """
        await self.configure(
            receiver=receiver,
            mode=0,
            span=self._spans.index(int(span_hz)),
            **({"dual": True} if receiver else {}),
        )

    async def set_fixed(self, edges: ScopeFixedEdge, receiver: int) -> None:
        await self.configure(
            receiver=receiver,
            fixed_edge=edges,
            edge=edges.edge,
            mode=1,
            **({"dual": True} if receiver else {}),
        )

    async def set_dual(self, enabled: bool, receiver: int) -> None:
        """Dual-scope output acquisition for a SUB subscription.

        The fixed-mode follow suppression acquires the same dual output
        set_center/set_fixed would (single-scope output streams only the
        selected receiver), through the same configure/reconcile
        mechanism — captured and restored like every other setting.
        Dual is radio-global: the session keys it once, at receiver 0,
        whichever receiver the caller passed.
        """
        await self.configure(receiver=receiver, dual=enabled)

    def suspend(self) -> None:
        self._ready = False

    async def set_ready(self, ready: bool) -> None:
        async with self._lock:
            self._ready = ready
            await self._reconcile()

    async def set_tx(self, active: bool) -> None:
        async with self._lock:
            self._tx = active
            await self._reconcile()

    def invalidate_now(self, *, connection_epoch: int | None = None) -> None:
        if connection_epoch is not None and connection_epoch == self._connection_epoch:
            return
        logger.debug(
            "event=scope_flags_invalidated at=%.6f connection_epoch=%s menu_guard=%s",
            self._clock(),
            connection_epoch,
            self.menu_guard_active(),
        )
        self._connection_epoch = connection_epoch
        self.generation += 1
        if not self.menu_guard_active():
            if not self._scope_paused_on_radio():
                self._reset_hidden_flag_reads()
            self.observed = None
            self._reread_pending = True
            self._proven = None
            self._unverified_writes = 0
            if self._applied:
                # A silent second loss must not wipe the last acknowledged
                # values while no observation repopulated _applied.
                self._acked = dict(self._applied)
            self._applied.clear()
        self._ready = False

    async def invalidate(self, *, connection_epoch: int | None = None) -> None:
        async with self._lock:
            self.invalidate_now(connection_epoch=connection_epoch)

    def _adopt_external(self, key: tuple[int, ScopeSetting], value: ScopeValue) -> None:
        """Take a radio-reported setting as the desired one (MOR-4385).

        The radio is the authority for its scope settings: when an
        observation differs from what Core last applied and no user
        intent is pending (desired already equals applied), the
        observation is an external change — front panel, another
        controller, another Core on the same radio — so it becomes the
        new desired state and reconcile never writes Core's stale
        intent back (no write loop). While a write is in flight
        (uncertain) a frame may still echo pre-write state, so the
        observation is recorded but never adopted. Keys Core never
        desired are only recorded: with nothing desired there is
        nothing to re-assert.
        """
        if key in self._uncertain:
            return
        # _acked survives invalidate_now (which clears _applied): after a
        # reconnect an unchanged report still equals the last acknowledged
        # value, so it keeps restore ownership; a genuinely superseding
        # observation differs from it and still releases the snapshot.
        # _desired is intent, not acknowledgement — a pending or refused
        # write must never count as acknowledged.
        applied = self._applied.get(key, self._acked.get(key))
        if value != applied:
            # MOR-4385 gate rounds 1-2 (owner rule «следовать за рацией»):
            # an externally superseded setting leaves the restore set —
            # the last unsubscribe must not write Core's stale snapshot
            # over the radio's own value. This holds whether or not the
            # key is still desired: configure() retires desired keys (a
            # FIX subscription pops span, a CENTER subscription pops
            # fixed_edge/edge, a same-slot subscription under another
            # receiver deletes that desired key) and _put() failure paths
            # pop desired keys while the snapshot stays behind. An unread
            # (None) marker stays: a key captured as unread was never
            # owned. An ambiguous write stays protected via _uncertain
            # above: an observation during or right after it must not
            # release ownership as "external".
            if self._previous.get(key) is not None:
                self._previous.pop(key)
            if key[1] == "fixed_edge" and isinstance(value, ScopeFixedEdge):
                self._fixed.pop((value.range_index, value.edge), None)
        if (
            key in self._desired
            and self._desired[key] == applied
            and self._desired[key] != value
        ):
            self._desired[key] = value

    def observe(self, name: ScopeSetting, value: ScopeValue, receiver: int = 0) -> None:
        # The CI-V dispatcher also delivers the probe's replies here.
        if self._reading_hidden_flags and name in ("scope_on", "output_on"):
            return
        if name == "dual":
            # Radio-global setting: the same single key configure() builds.
            receiver = 0
        if name == "fixed_edge" and isinstance(value, ScopeFixedEdge):
            matching = [
                key
                for key, prior in self._applied.items()
                if key[1] == name
                and isinstance(prior, ScopeFixedEdge)
                and (prior.range_index, prior.edge) == (value.range_index, value.edge)
            ]
            if matching:
                for key in matching:
                    self._adopt_external(key, value)
                    self._applied[key] = value
                return
        key = (receiver, name)
        cached = self._applied.get(key)
        if self._adopt_flags or name not in ("scope_on", "output_on"):
            self._adopt_external(key, value)
        if (
            key in self._uncertain
            and key not in self._writing
            and cached is not None
            and value != cached
        ):
            # #4565 pre-review: the cache is current only while no later
            # event invalidates it. A report that DIFFERS from the cached
            # value cannot be a pre-write echo of the state an ambiguous
            # write was about to leave — the write landed (or the radio
            # moved on by itself) — so it renews the cache's currency and
            # the same-value skip may trust it again. A report EQUAL to the
            # cache proves nothing (it may predate the write), so the key
            # stays uncertain and the skip stays suppressed. Adoption and
            # restore protection above already ran under the uncertain
            # guard for THIS report; the next one adopts normally. This
            # applies only after the write ended without an answer: while
            # it still awaits one, a later-assembled older frame could
            # follow (MOR-4507), so the key stays protected.
            self._uncertain.discard(key)
        self._applied[key] = value
        if name == "scope_on":
            self._scope_on_readback = bool(value)
        elif name == "output_on":
            self._output_on_readback = bool(value)
        # Keep the captured per-receiver radio state truthful: later
        # restore captures and follow-mode decisions read ``_views``.
        view = self._views.get(receiver)
        if view is not None and name in ("mode", "span", "edge"):
            self._views[receiver] = replace(view, **{name: cast(int, value)})
        if name == "dual":
            if self.observed is not None:
                self.observed = replace(self.observed, dual=bool(value))
            return
        if name != "fixed_edge" and receiver == 0:
            base = self.observed or self._original
            if base is not None:
                if name == "scope_on":
                    self.observed = replace(base, scope_on=bool(value))
                elif name == "output_on":
                    self.observed = replace(base, output_on=bool(value))
                elif name == "mode":
                    self.observed = replace(base, mode=cast(int, value))
                elif name == "span":
                    self.observed = replace(base, span=cast(int, value))
                else:
                    self.observed = replace(base, edge=cast(int, value))

    def notify_tx(self, tx: bool) -> None:
        previous, self._tx = self._tx, tx
        if previous and not tx:
            task = asyncio.create_task(self.reconcile())
            self._event_tasks.add(task)

            def finished(done: asyncio.Task[None]) -> None:
                self._event_tasks.discard(done)
                if not done.cancelled() and done.exception() is not None:
                    logger.warning(
                        "scope event reconciliation remains pending: %s",
                        done.exception(),
                    )

            task.add_done_callback(finished)

    def menu_guard_active(self) -> bool:
        return (
            self._hidden_at is not None
            and self._clock() - self._hidden_at <= self.hidden_grace_seconds
        )

    async def set_inputs(self, *, ready: bool, tx: bool) -> None:
        async with self._lock:
            self._ready, self._tx = ready, tx
            await self._reconcile()

    async def set_demand(self, demand: ScopeDemand, *, owner: str = "web") -> None:
        async with self._lock:
            if owner == "sdk" and not demand.subscribers:
                # An explicit SDK release drops any remembered span resume.
                self._restored_spans.clear()
            previous = self._demands.get(owner, ScopeDemand(0, 0))
            self._demands[owner] = demand
            if demand != previous:
                self.generation += 1
            self._paused = not any(d.active for d in self._demands.values())
            if self._paused:
                self._scope_on_with_frame = False
                self._reset_hidden_flag_reads()
            if any(d.subscribers for d in self._demands.values()):
                self._restore_pending = False
                self._release_at = None
                if self._release_task is not None:
                    self._release_task.cancel()
                    self._release_task = None
            elif self._original is not None and (
                not self._restore_pending or owner == "sdk"
            ):
                # A returning viewer cancels the wait above with no
                # write. An explicit SDK release is deliberate: it
                # restores at once, even while a web grace is pending.
                if self._release_task is not None:
                    self._release_task.cancel()
                    self._release_task = None
                grace = 0.0 if owner == "sdk" else self._grace
                self._restore_pending = True
                self._restore_remembers_span = owner != "sdk"
                self._release_at = self._clock() + grace
                if grace:
                    self._release_task = asyncio.create_task(
                        self._release_after_grace()
                    )
            elif self._original is None:
                self._desired.clear()
            await self._reconcile(automatic=False)

    async def flush_pending_restore(self) -> None:
        """Run a pending grace restore at once.

        Server shutdown calls this before the radio link goes away: a
        restore waiting out its grace delay is written now instead.
        When the link is down it stays pending for a later reconcile.
        """
        async with self._lock:
            if not self._restore_pending:
                return
            if self._release_task is not None:
                self._release_task.cancel()
                self._release_task = None
            self._release_at = None
            await self._reconcile()

    async def _release_after_grace(self) -> None:
        await asyncio.sleep(self._grace)
        try:
            await self.reconcile()
        except asyncio.CancelledError:
            raise
        except Exception:
            # The link may be down for this attempt (a disconnect gap):
            # the snapshot and the pending flag stay intact, so a later
            # reconcile retries instead of losing the restore.
            logger.warning(
                "scope: grace restore failed; restoration remains pending",
                exc_info=True,
            )

    async def reconcile(self) -> None:
        async with self._lock:
            await self._reconcile()

    def on_frame(self, frame: ScopeFrame) -> None:
        # The first frame after a span write's answer window closed is the
        # observation that settles the request (MOR-4532, Change C).
        self._settling.discard((frame.receiver, "span"))
        self._last_frame_at = self._clock()
        if self._scope_paused_on_radio():
            self._hidden_at = None
        self._scope_on_with_frame |= self._scope_on_readback is True
        self._reset_hidden_flag_reads()
        if self._recovery_at is not None and self._last_frame_at > self._recovery_at:
            self._recovery_at = self._recovery_deadline = None
        self._out_of_range = frame.out_of_range
        if frame.pixels:
            # MOR-5640: retain the newest pixel-bearing frame's diagnostics.
            self._last_frames_all_zero = not any(frame.pixels)

    def on_civ_activity(self, previous: float | None, now: float) -> None:
        if (
            previous is None
            or now - previous <= SCOPE_RECOVERY_SILENCE_SECONDS
            or self._reading_hidden_flags
            or self.menu_guard_active()
            or self._scope_paused_on_radio()
            or not any(d.active for d in self._demands.values())
            or not self._target_flags()[0]
        ):
            return
        self._recovery_at = now
        self._recovery_deadline = None
        self._hidden_at = None
        self._reset_hidden_flag_reads()
        self._reread_pending = True
        self._proven = None
        self._unverified_writes = 0
        logger.info(
            "event=scope_recovery_started at=%.6f civ_gap_seconds=%.3f",
            now,
            now - previous,
        )

    def span_settled(self, receiver: int) -> bool:
        """See ``RadioScopeWriter.span_settled``: no new clock, only the
        write's own answer window (``_writing``), its outcome, a deferred
        intent (desired but not applied) and the next frame."""
        key: tuple[int, ScopeSetting] = (receiver, "span")
        applied = self._applied.get(key)
        return (
            key not in self._writing
            and key not in self._settling
            and self._desired.get(key, applied) == applied
        )

    def _reset_hidden_flag_reads(self) -> None:
        self._hidden_flags = None
        self._hidden_flag_reads = 0
        self._next_hidden_flag_read = 0.0
        self._silent_guard_deferred = False

    def _scope_paused_on_radio(self) -> bool:
        return (
            self._scope_on_with_frame
            and self._hidden_flags is not None
            and not self._hidden_flags[0]
        )

    async def refresh_hidden_flags(
        self,
        *,
        link_flowing: Callable[[], bool],
        silence_seconds: float,
        backoff_seconds: float | None = None,
    ) -> bool:
        """Probe if due and report whether a fresh readback was accepted."""
        async with self._lock:
            now = self._clock()
            last = max(
                (t for t in (self._last_frame_at, self._enabled_at) if t is not None),
                default=now,
            )
            if (
                not self._ready
                or self._tx
                or (self.tx_probe is not None and self.tx_probe())
                or self._reread_pending
                or (
                    self._recovery_at is not None
                    and (
                        self._recovery_deadline is None or now < self._recovery_deadline
                    )
                )
                or not any(d.active for d in self._demands.values())
                or now - last <= silence_seconds
                or self._hidden_flag_reads >= _HIDDEN_FLAG_READ_LIMIT
                or now < self._next_hidden_flag_read
                or not link_flowing()
            ):
                return False
            backoff = silence_seconds if backoff_seconds is None else backoff_seconds
            self._next_hidden_flag_read = now + max(1.0, backoff) * (
                2**self._hidden_flag_reads
            )
            self._hidden_flag_reads += 1
            generation = self.generation
            self._reading_hidden_flags = True
            try:
                state = await self._read()
            except (
                CommandError,
                ConnectionError,
                TimeoutError,
                asyncio.TimeoutError,
                ValueError,
            ):
                logger.debug("scope health flag read failed", exc_info=True)
            else:
                if (
                    self._hidden_flag_reads  # zero if a frame arrived during the read
                    and self._ready
                    and self.generation == generation
                    and not self._tx
                    and not (self.tx_probe is not None and self.tx_probe())
                ):
                    self._hidden_flags = (state.scope_on, state.output_on)
                    return True
            finally:
                self._reading_hidden_flags = False
            return False

    def paused_fact(self, *, civ_flowing: bool) -> ScopeSessionHealth | None:
        """Return the live pause verdict and arm its menu guard while CI-V flows."""
        if not self._scope_paused_on_radio():
            return None
        if civ_flowing:
            self._hidden_at = self._clock()
        return ScopeSessionHealth(
            True,
            self._last_frame_at,
            self._out_of_range,
            "scope_paused",
            self._hidden_flags,
        )

    def health(
        self,
        *,
        civ_flowing: bool,
        silence_seconds: float | None = None,
        link_ready: bool = True,
        defer_silent_guard: bool = False,
        after_reconcile: bool = False,
    ) -> ScopeSessionHealth:
        now = self._clock()
        silence = self._silence if silence_seconds is None else silence_seconds
        if (
            not self._ready
            or not link_ready
            or self._tx
            or (self.tx_probe is not None and self.tx_probe())
        ):
            self._enabled_at = now
            self._silent_guard_deferred = False
            return ScopeSessionHealth(None, self._last_frame_at, self._out_of_range)
        demanded = any(d.active for d in self._demands.values())
        if (
            demanded
            and self._recovery_at is not None
            and (self._recovery_deadline is None or now < self._recovery_deadline)
        ):
            return ScopeSessionHealth(None, self._last_frame_at, self._out_of_range)
        if self._unverified_writes == 1:
            return ScopeSessionHealth(None, self._last_frame_at, self._out_of_range)
        if demanded:
            # A live pause readback can precede the full silence window.
            paused = self.paused_fact(civ_flowing=civ_flowing)
            if paused is not None:
                self._silent_guard_deferred = False
                return paused
        recovery_expired = self._recovery_deadline is not None
        fresh = (
            self._last_frame_at is not None
            and now - self._last_frame_at <= silence
            and not recovery_expired
        )
        if demanded and fresh and not self._reread_pending:
            self._hidden_at = None
            self._silent_guard_deferred = False
            return ScopeSessionHealth(False, self._last_frame_at, self._out_of_range)
        known_flags = self._health_flags()
        scope_on, output_on = self._hidden_flags or known_flags
        if demanded:
            if scope_on is False or output_on is False:
                self._silent_guard_deferred = False
                # An OFF reply during live CI-V silence can be the menu
                # itself. Keep the guard when the session was enabled or
                # already guarded, independently of the published cause.
                if (
                    self._hidden_flags is not None
                    and civ_flowing
                    and (known_flags == (True, True) or self.menu_guard_active())
                ):
                    self._hidden_at = now
                return ScopeSessionHealth(
                    True,
                    self._last_frame_at,
                    self._out_of_range,
                    "scope_off" if scope_on is False else "output_off",
                    self._hidden_flags,
                )
        if not demanded or (self._hidden_flags is None and not self.enabled):
            self._silent_guard_deferred = False
            return ScopeSessionHealth(None, self._last_frame_at, self._out_of_range)
        if fresh:
            self._hidden_at = None
            self._silent_guard_deferred = False
            return ScopeSessionHealth(False, self._last_frame_at, self._out_of_range)
        last = max(
            (t for t in (self._last_frame_at, self._enabled_at) if t is not None),
            default=now,
        )
        if not civ_flowing:
            return ScopeSessionHealth(None, self._last_frame_at, self._out_of_range)
        hidden = recovery_expired or now - last > silence
        # Both health checks on the first silent tick leave the guard and
        # verdict pending. The next tick arms the guard before reconciling.
        if (
            hidden
            and self._hidden_at is None
            and self._hidden_flags == (True, True)
            and (
                (defer_silent_guard and not self._silent_guard_deferred)
                or (after_reconcile and self._silent_guard_deferred)
            )
        ):
            self._silent_guard_deferred = True
            return ScopeSessionHealth(None, self._last_frame_at, self._out_of_range)
        if hidden and not self.menu_guard_active():
            scope_on, output_on = self._diagnostic_flags()
            panel, output = self._target_flags()
            logger.info(
                "event=scope_guard_refused at=%.6f cause=silent "
                "scope_on=%s output_on=%s desired_scope_on=%s "
                "desired_output_on=%s all_zero=%s recovery_deadline=%s",
                now,
                scope_on,
                output_on,
                panel,
                output,
                self._last_frames_all_zero,
                self._recovery_deadline,
            )
        self._silent_guard_deferred = False
        self._hidden_at = now if hidden else None
        return ScopeSessionHealth(
            hidden,
            self._last_frame_at,
            self._out_of_range,
            "silent" if hidden else None,
            self._hidden_flags if hidden else None,
        )

    def _health_flags(self) -> tuple[bool | None, bool | None]:
        if self._reread_pending:
            return self._proven if self._proven is not None else (None, None)
        return self._scope_on_readback, self._output_on_readback

    def _diagnostic_flags(self) -> tuple[bool | None, bool | None]:
        if self._hidden_flag_reads:
            return self._hidden_flags or (None, None)
        return self._health_flags()

    def hidden_diagnostics(self, *, now: float | None = None) -> ScopeHiddenDiagnostics:
        """The MOR-5640 evidence bundle for a hidden flip."""
        if now is None:
            now = self._clock()
        elapsed = (
            None if self._last_frame_at is None else max(0.0, now - self._last_frame_at)
        )
        scope_on, output_on = self._diagnostic_flags()
        return ScopeHiddenDiagnostics(
            scope_on,
            output_on,
            elapsed,
            self._last_frames_all_zero,
        )

    async def _read_flags(self, *, adopt: bool = True) -> ScopeState:
        self._adopt_flags = adopt
        try:
            panel, output = self._target_flags()
            logger.debug(
                "event=scope_flags_read_started at=%.6f "
                "desired_scope_on=%s desired_output_on=%s",
                self._clock(),
                panel,
                output,
            )
            state = await self._read()
            logger.debug(
                "event=scope_flags_read at=%.6f scope_on=%s output_on=%s "
                "desired_scope_on=%s desired_output_on=%s",
                self._clock(),
                state.scope_on,
                state.output_on,
                panel,
                output,
            )
            self._proven = (state.scope_on, state.output_on)
            self.observe("scope_on", state.scope_on)
            self.observe("output_on", state.output_on)
            return state
        except BaseException as exc:
            logger.debug(
                "event=scope_flags_read_failed at=%.6f error_type=%s",
                self._clock(),
                type(exc).__name__,
            )
            raise
        finally:
            self._adopt_flags = True

    async def user_enable(self) -> ScopeState:
        """The operator's explicit "turn the panorama on" (MOR-5640).

        Reads 0x27 0x10 (panel scope) and 0x27 0x11 (waveform output) and
        re-sends the enable ONLY for the settings that read OFF — a radio
        already showing the panorama gets no write at all. Being the
        operator's deliberate action, it MAY write ``scope_on`` even though
        the radio-is-authority adoption (MOR-4385) governs automatic
        writes; the automatic menu guard is untouched by it.

        Returns the readback the decision was made from.
        """
        async with self._lock:
            state = await self._read_flags()
            self._set_desired(scope_on=True)
            if not state.scope_on:
                await self._put("scope_on", True)
            if not state.output_on:
                await self._put("output_on", True)
            return state

    def _settle_choices(self) -> None:
        """Take applied user choices out of the restore set (MOR-6156)."""
        for key, value in tuple(self._chosen.items()):
            if self._applied.get(key) == value and key not in self._uncertain:
                self._previous.pop(key, None)
                if isinstance(value, ScopeFixedEdge):
                    self._fixed.pop((value.range_index, value.edge), None)
            elif self._desired.get(key) == value:
                continue
            del self._chosen[key]

    def _set_desired(
        self, *, receiver: int = 0, user_choice: bool = False, **settings: ScopeValue
    ) -> None:
        if settings.get("mode") == 1 and "fixed_edge" in settings:
            self._desired.pop((receiver, "span"), None)
        elif settings.get("mode") == 0 and "span" in settings:
            self._desired.pop((receiver, "fixed_edge"), None)
            self._desired.pop((receiver, "edge"), None)
        for name, value in settings.items():
            if name == "fixed_edge" and isinstance(value, ScopeFixedEdge):
                for key, prior in tuple(self._desired.items()):
                    if (
                        key[1] == "fixed_edge"
                        and isinstance(prior, ScopeFixedEdge)
                        and (prior.range_index, prior.edge)
                        == (value.range_index, value.edge)
                    ):
                        del self._desired[key]
            # dual is radio-global (0x27 0x13 carries no receiver), so
            # desired/applied/previous/uncertain key it once, at receiver
            # 0 — however the caller addressed it (set_dual/set_center/
            # set_fixed pass the SUB receiver for a SUB subscription).
            # observe() keys a radio-reported dual the same way.
            target = (0 if name == "dual" else receiver, cast(ScopeSetting, name))
            self._desired[target] = value
            if user_choice:
                self._chosen[target] = value
            elif self._chosen.get(target) != value:
                self._chosen.pop(target, None)

    def _target_flags(self) -> tuple[bool, bool]:
        state = self.observed or self._original
        panel = state.scope_on if self._paused and state is not None else True
        return bool(self._desired.get((0, "scope_on"), panel)), not self._paused

    async def configure(
        self, *, receiver: int = 0, user_choice: bool = False, **settings: ScopeValue
    ) -> None:
        """Apply scope settings.

        The last release writes back what the display changed; with
        ``user_choice`` the applied values stay on the radio (MOR-6156).
        """
        async with self._lock:
            await self._configure_locked(
                receiver=receiver, user_choice=user_choice, **settings
            )

    async def _configure_locked(
        self, *, receiver: int = 0, user_choice: bool = False, **settings: ScopeValue
    ) -> None:
        """configure()'s body for a caller already holding ``self._lock``.

        ``resume_span`` runs it so its last checks and the write share
        one hold of the lock.
        """
        if not self._has_dual:
            settings.pop("dual", None)
        for name, value in settings.items():
            if name not in (
                "scope_on",
                "output_on",
                "mode",
                "span",
                "edge",
                "fixed_edge",
                "dual",
            ):
                raise ValueError(f"unknown scope setting {name}")
            if self._validate is not None:
                self._validate(cast(ScopeSetting, name), value, receiver)
        if "span" in settings:
            # An explicit span request drops a remembered span resume.
            self._restored_spans.pop(receiver, None)
        previous_desired = dict(self._desired)
        self._set_desired(receiver=receiver, user_choice=user_choice, **settings)
        try:
            await self._reconcile(automatic=False)
        except ValueError:
            self._desired = previous_desired
            raise

    async def _put(
        self, name: ScopeSetting, value: ScopeValue, receiver: int = 0
    ) -> None:
        if not self._ready:
            raise RuntimeError("scope control is deferred until radio readiness")
        if self._tx or (self.tx_probe is not None and self.tx_probe()):
            raise RuntimeError("scope control is deferred during transmit")
        if (
            name == "span"
            and self._applied.get((receiver, "span")) == value
            and (receiver, "span") not in self._uncertain
        ):
            # #4565: the radio already reports the chosen preset — a
            # front-panel (or other-controller) change adopted via
            # observe(), or our own write echoed back. Re-asserting it
            # would emit a same-value 0x15 SET, so the span part is a
            # no-op; set_center's mode write is a separate _put and keeps
            # its own logic. The skip consults only the currency rule:
            # the cache suppresses the SET while no later event
            # invalidated it — an ambiguous write (lost ACK) leaves the
            # key uncertain with a cache that predates it, so the SET
            # goes out and re-establishes certainty (the radio may sit on
            # the unacknowledged value). A differing report has already
            # renewed the cache in observe(); an equal one has not. An
            # unknown span (never read) still writes below, as today —
            # and the restore loop inherits the same rule through here.
            return
        applied = self._applied.get((receiver, name))
        self._uncertain.add((receiver, name))
        self._writing.add((receiver, name))
        refused = False
        try:
            if name in ("scope_on", "output_on"):
                panel, output = self._target_flags()
                logger.debug(
                    "event=scope_flag_write at=%.6f flag=%s value=%s "
                    "desired_scope_on=%s desired_output_on=%s",
                    self._clock(),
                    name,
                    value,
                    panel,
                    output,
                )
            await self._write(name, value, receiver)
        except CommandRejectedError:
            refused = True
            self._uncertain.discard((receiver, name))
            if applied is not None:
                observed = self._applied.get((receiver, name), applied)
                self._applied[receiver, name] = applied
                self._desired[receiver, name] = applied
                self.observe(name, observed, receiver)
            else:
                self._desired.pop((receiver, name), None)
            raise
        except (CommandError, TimeoutError, asyncio.TimeoutError):
            self._desired.pop((receiver, name), None)
            raise
        finally:
            self._writing.discard((receiver, name))
            if name == "span":
                # MOR-4532: a refusal settles at once (the width is what the
                # radio reports); an ACK or a lost answer waits for a frame.
                if refused:
                    self._settling.discard((receiver, name))
                else:
                    self._settling.add((receiver, name))
        self._uncertain.discard((receiver, name))
        if name in ("scope_on", "output_on"):
            logger.debug(
                "event=scope_flag_write_acked at=%.6f flag=%s value=%s",
                self._clock(),
                name,
                value,
            )
        if name == "fixed_edge" and isinstance(value, ScopeFixedEdge):
            for key, prior in tuple(self._applied.items()):
                if (
                    key[1] == "fixed_edge"
                    and isinstance(prior, ScopeFixedEdge)
                    and (prior.range_index, prior.edge)
                    == (value.range_index, value.edge)
                ):
                    del self._applied[key]
        self._applied[receiver, name] = value
        if name == "scope_on" and not value:
            self._scope_on_with_frame = False
            self._reset_hidden_flag_reads()
        if name == "output_on" and value:
            self._enabled_at = self._clock()
            self._silent_guard_deferred = False
            self._last_frame_at = None
            self._out_of_range = False
        self.observe(name, value, receiver)

    async def _reconcile(self, *, automatic: bool = True) -> None:
        if (
            not self._ready
            or self._tx
            or (self.tx_probe is not None and self.tx_probe())
        ):
            return
        self._settle_choices()
        if not any(d.active for d in self._demands.values()):
            self._recovery_at = self._recovery_deadline = None
        if self._restore_pending:
            if self._release_at is not None and self._clock() < self._release_at:
                return
            if self._original is None:
                self._restore_pending = False
                self._reread_pending = False
                self._unverified_writes = 0
                self._desired.clear()
                return
            failures: list[BaseException] = []
            for (receiver, name), value in tuple(self._previous.items()):
                if value is None:
                    continue
                # An external change adopted during an earlier restore
                # write already left the restore set — never write the
                # stale snapshot the copy above still carries.
                if self._previous.get((receiver, name)) != value:
                    continue
                applied_before = self._applied.get((receiver, name))
                try:
                    await self._put(name, value, receiver)
                except BaseException as exc:
                    failures.append(exc)
                else:
                    # The grace restore put the radio's own span back:
                    # remember the pair for resume_span — only a successful
                    # write that moved the span records one.
                    if (
                        name == "span"
                        and self._restore_remembers_span
                        and isinstance(applied_before, int)
                        and applied_before != value
                    ):
                        self._restored_spans[receiver] = (applied_before, value)
            for slot, value in tuple(self._fixed.items()):
                # Same adoption race for shared fixed-edge slots (the
                # snapshot also keeps the iteration safe when an
                # adoption pops a slot mid-loop).
                if self._fixed.get(slot) != value:
                    continue
                try:
                    await self._put("fixed_edge", value)
                except BaseException as exc:
                    failures.append(exc)
            for name in ("scope_on", "output_on"):
                try:
                    value = getattr(self._original, name)
                    if (
                        (0, name) in self._uncertain
                        or self.observed is None
                        or getattr(self.observed, name) != value
                    ):
                        await self._put(name, value)
                except BaseException as exc:
                    failures.append(exc)
            if failures:
                raise failures[0]
            self.observed = self.observed or self._original
            self._original = None
            self._reread_pending = False
            self._unverified_writes = 0
            self._previous.clear()
            self._chosen.clear()
            self._fixed.clear()
            self._views.clear()
            self._desired.clear()
            self._uncertain.clear()
            self._settling.clear()
            self._restore_pending = self._paused = False
            self._connection_epoch = None
            return
        # Restoration and explicit demand changes still use their own
        # write paths. A readiness transition must not replay active scope.
        if automatic and not self._paused and self.menu_guard_active():
            return
        if self._scope_paused_on_radio() and self._target_flags()[0]:
            return
        state: ScopeState | None = None
        if (
            any(d.subscribers for d in self._demands.values())
            and self._original is None
        ):
            self._applied.clear()
            self._acked.clear()
            state = await self._read_flags(adopt=not self._reread_pending)
            self._original = state
            self.observed = self._original
            if self._original.output_on:
                self._enabled_at = self._clock()
            self._scope_on_readback = self._original.scope_on
            self._output_on_readback = self._original.output_on
            for setting in ("scope_on", "output_on"):
                self._applied[0, setting] = getattr(self._original, setting)
        if any(d.subscribers for d in self._demands.values()):
            assert self._original is not None
            if self._reread_pending and state is None:
                try:
                    state = await self._read_flags(adopt=False)
                except (CommandError, TimeoutError, asyncio.TimeoutError):
                    return
            panel, output = self._target_flags()
            if self._reread_pending:
                assert state is not None
                self._reread_pending = state.scope_on != panel or state.output_on != (
                    not self._paused
                )
                if self._reread_pending:
                    self._unverified_writes += 1
                else:
                    self._unverified_writes = 0
            force_enable = (
                self._recovery_at is not None
                and self._recovery_deadline is None
                and panel
                and output
                and self._clock() - self._recovery_at >= SCOPE_RECOVERY_SILENCE_SECONDS
            )
            if (
                self._recovery_at is not None
                and self._recovery_deadline is None
                and (force_enable or self._reread_pending)
            ):
                self._recovery_deadline = (
                    self._clock() + SCOPE_RECOVERY_FRAME_WAIT_SECONDS
                )
            for name, value in (("scope_on", panel), ("output_on", output)):
                if (
                    force_enable
                    or self._applied.get((0, name)) != value
                    or (0, name) in self._uncertain
                ):
                    await self._put(name, value)
        for (receiver, name), value in sorted(
            self._desired.items(),
            key=lambda item: (
                "dual",
                "fixed_edge",
                "edge",
                "mode",
                "span",
                "scope_on",
                "output_on",
            ).index(item[0][1]),
        ):
            if name in ("scope_on", "output_on") and any(
                d.subscribers for d in self._demands.values()
            ):
                continue
            if (
                self._applied.get((receiver, name)) == value
                and (receiver, name) not in self._uncertain
            ):
                continue
            if name == "fixed_edge":
                assert isinstance(value, ScopeFixedEdge)
                slot = (value.range_index, value.edge)
                if self._original is not None and slot not in self._fixed:
                    if self._read_fixed is None:
                        raise RuntimeError("scope fixed edge cannot be captured")
                    captured_fixed = await self._read_fixed(*slot)
                    if (
                        captured_fixed == value
                        and (receiver, name) not in self._uncertain
                    ):
                        self._applied[receiver, name] = value
                        continue
                    self._fixed[slot] = captured_fixed
            elif name == "dual" and self._original is not None:
                if (receiver, name) not in self._previous:
                    self._previous[receiver, name] = (
                        await self._read_dual()
                        if self._read_dual is not None
                        else self._original.dual
                    )
            elif self._original is not None:
                key = (receiver, name)
                if key not in self._previous:
                    captured = await self._receiver_view(receiver)
                    if self._applied.get(key) == value and key not in self._uncertain:
                        self._applied[key] = value
                        continue
                    previous = getattr(captured, name)
                    if previous is not None:
                        self._previous[key] = previous
            if self._desired.get((receiver, name)) != value:
                # An external change adopted during a capture await above
                # superseded this intent — never write the stale value
                # the sorted copy still carries.
                continue
            if (
                self._applied.get((receiver, name)) != value
                or (receiver, name) in self._uncertain
            ):
                await self._put(name, value, receiver)

        self._settle_choices()
        if not any(d.subscribers for d in self._demands.values()):
            self._desired = {
                key: value
                for key, value in self._desired.items()
                if key in self._uncertain or self._applied.get(key) != value
            }


class ScopeSessionProvider(Protocol):
    def scope_session(self) -> ScopeSession: ...
