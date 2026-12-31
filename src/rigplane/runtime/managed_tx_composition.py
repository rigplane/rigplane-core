"""Single production composition root for managed transmit."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from rigplane.core.radio_protocol import (
    ManagedTxSupervisor,
    ReceiveOnlyCapable,
    TransmitStateReadable,
)
from rigplane.core.state_pipeline_contracts import FieldPath, Observation
from rigplane.core.state_store import StateStore
from rigplane.core.tx_observation import RADIO_READBACK_SOURCES
from rigplane.core.tx_safety import (
    RadioTx,
    TxOutcome,
    TxOwner,
    TxPhase,
    TxReleaseReason,
    TxSafetySnapshot,
    TxTransition,
)
from rigplane.runtime.local_tx_work import LocalTxWorkRunner
from rigplane.runtime.managed_tx_authority import (
    ManagedTxAuthority,
    ManagedTxSubmission,
    ShutdownResult,
)
from rigplane.runtime.managed_tx_config import ManagedTxTotConfigStore
from rigplane.runtime.managed_tx_effect_lane import (
    ManagedTxActuator,
    ManagedTxEffectLane,
    ReleaseLinkReopenable,
)
from rigplane.runtime.managed_tx_fence import TxAbortFence
from rigplane.runtime.managed_tx_state import ManagedTxIntentKind
from rigplane.runtime.tx_interlock import RfState, resolve_rf_state

logger = logging.getLogger(__name__)

_PTT_PATH = FieldPath.global_("tx_state", "ptt")


@dataclass(frozen=True, slots=True)
class _ProviderEvent:
    provider_generation: int
    observation_generation: int
    transport_identity: object


@dataclass(frozen=True, slots=True)
class _StartupRelease:
    """A startup release debt recorded before its provider is published."""

    backend_label: str
    model_label: str


_ProviderHook = Callable[[_ProviderEvent], Awaitable[None]]


async def _no_provider_hook(_event: _ProviderEvent) -> None:
    return None


@runtime_checkable
class ManagedTxCompositionPort(Protocol):
    @property
    def release_required(self) -> bool: ...

    @property
    def authority(self) -> ManagedTxAuthority: ...

    @property
    def local_tx_work_runner(self) -> LocalTxWorkRunner: ...

    @property
    def legacy_supervisor(self) -> ManagedTxSupervisor: ...

    async def bind_state_store(self, store: StateStore) -> None: ...

    async def transport_ready(self, identity: object) -> None: ...

    async def transport_unavailable(self, identity: object) -> None: ...

    async def command_path_open(self, identity: object) -> None: ...

    async def release_command_path(
        self, identity: object, timeout: float, *, eligible: bool
    ) -> None: ...

    async def retry_release_link_now(self) -> None: ...

    @property
    def command_path_identity(self) -> object | None: ...

    @property
    def retiring_command_path(self) -> object | None: ...

    @property
    def release_draining(self) -> bool: ...

    def validate_state_store(
        self, store: StateStore, *, transport_pending: bool = False
    ) -> None: ...

    async def shutdown(self, termination: asyncio.Event) -> ShutdownResult: ...


@runtime_checkable
class ManagedTxPublicationObservable(Protocol):
    """Provider publication lifecycle for public readiness reporting."""

    @property
    def provider_publication_pending(self) -> bool: ...

    def subscribe_provider_publication(
        self, listener: Callable[[], None]
    ) -> Callable[[], None]: ...


class _LegacyManagedTxCutoverGate:
    def __init__(self, authority: ManagedTxAuthority) -> None:
        self._authority = authority

    async def request_on(self, _owner: TxOwner) -> TxTransition:
        raise RuntimeError("legacy PTT ON is blocked by production composition")

    async def release_owner(
        self, _owner: TxOwner, *, reason: TxReleaseReason
    ) -> TxTransition:
        del reason
        submission = await self._authority.submit_force_off()
        await submission.wait_settlement()
        projection = await self._authority.snapshot()
        active = projection.state.intent.kind is not ManagedTxIntentKind.RX
        snapshot = TxSafetySnapshot(
            phase=TxPhase.RELEASE_REQUIRED if active else TxPhase.IDLE,
            radio_tx=RadioTx.UNKNOWN,
            provider_generation=projection.provider_generation,
            provider_ready=projection.provider_generation is not None,
            lease_id=None,
            owner=None,
            release_reason=None,
            terminal_release_reason=None,
            release_attempt_count=0,
            release_last_error=projection.state.last_error,
            active_attempt=None,
            watchdog_deadline_monotonic=None,
            watchdog_enabled=False,
            external_conflict=False,
        )
        return TxTransition(TxOutcome.IDEMPOTENT, snapshot)


class ManagedTxComposition:
    """Own the one authority graph and every production provider transition."""

    def __init__(
        self,
        actuator: ManagedTxActuator,
        *,
        config_path: Path,
        prepare_provider: _ProviderHook = _no_provider_hook,
        retire_provider: _ProviderHook = _no_provider_hook,
        tx_readback_supported: bool | None = None,
        previous_exit_clean: bool = False,
    ) -> None:
        if not isinstance(actuator, ManagedTxActuator):
            raise TypeError("production managed TX requires a normalized actuator")
        if tx_readback_supported is None:
            # From the radio's own profile-derived capabilities, when the
            # actuator carries them; a bare actuator reads as supported.
            caps = getattr(actuator, "capabilities", None)
            tx_readback_supported = "tx_readback" in caps if caps else True
        self._tx_readback_supported = bool(tx_readback_supported)
        self._actuator = actuator
        self._prepare_provider = prepare_provider
        self._retire_provider = retire_provider
        self._abort_fence = TxAbortFence()
        self._tot_config_store = ManagedTxTotConfigStore(config_path)
        self._effect_lane = ManagedTxEffectLane(
            actuator, poison_generation=self._poison_tx_generation
        )
        # A receive-only actuator refuses every transmit start at admission
        # (MOR-7010): the radio's own typed fact, read once here where the
        # authority is built, never the profile from another layer.
        receive_only = isinstance(actuator, ReceiveOnlyCapable) and bool(
            actuator.is_receive_only
        )
        self._authority = ManagedTxAuthority(
            self._effect_lane,
            self._tot_config_store,
            self._abort_fence,
            provider_generation=None,
            radio_tx=self,
            release_readback_is_current=self._release_readback_is_current,
            control_rf_state_since=self._control_rf_state_since,
            is_receive_only=receive_only,
        )
        self._local_tx_work_runner = LocalTxWorkRunner(
            self._abort_fence, on_key_start=self._authority.note_local_tx_start
        )
        self._legacy_supervisor = _LegacyManagedTxCutoverGate(self._authority)
        self._state_store: StateStore | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self._unsubscribe_readings: Callable[[], None] | None = None
        self._observation_generation: int | None = None
        self._live_transport_identity: object | None = None
        self._retirement_deadline: tuple[object, float] | None = None
        self._stale_transport_identities: list[object] = []
        self._active_provider: _ProviderEvent | None = None
        self._publishing_provider: _ProviderEvent | None = None
        self._publication_listeners: set[Callable[[], None]] = set()
        self._events: dict[int, _ProviderEvent] = {}
        self._retired_generations: set[int] = set()
        self._next_provider_generation = 0
        #: Whether a key left by a previous process is ruled out or released.
        #: Answered once per process: a later one is not ours (MOR-6200). A
        #: previous process that ended cleanly left none.
        self.startup_settled = previous_exit_clean
        self._transition_lock = asyncio.Lock()
        self._transition_task: asyncio.Task[None] | None = None
        self._recovery_task: asyncio.Task[None] | None = None
        self._shutdown_task: asyncio.Task[ShutdownResult] | None = None
        self._link_restore_task: asyncio.Task[None] | None = None

    @property
    def authority(self) -> ManagedTxAuthority:
        return self._authority

    @property
    def release_required(self) -> bool:
        return self._authority.snapshot_nowait().state.release_required

    @property
    def local_tx_work_runner(self) -> LocalTxWorkRunner:
        return self._local_tx_work_runner

    @property
    def command_path_identity(self) -> object | None:
        return self._live_transport_identity

    @property
    def retiring_command_path(self) -> object | None:
        identity = self._live_transport_identity
        if identity is None:
            return None
        # A shutdown drain retires the provider too: the owed release goes
        # out on the live path while a backend's identity gate still holds
        # the link (Icom lets a de-key frame onto a retiring path only).
        if self._authority.provider_retiring or self.release_draining:
            return identity
        return None

    @property
    def release_draining(self) -> bool:
        """The shutdown drain runs and still owes a release of ours."""
        task = self._shutdown_task
        return task is not None and not task.done() and self.release_required

    @property
    def legacy_supervisor(self) -> ManagedTxSupervisor:
        return self._legacy_supervisor

    @property
    def provider_publication_pending(self) -> bool:
        event = self._publishing_provider
        return event is not None and self._candidate_is_current(event)

    def subscribe_provider_publication(
        self, listener: Callable[[], None]
    ) -> Callable[[], None]:
        """Schedule a readiness refresh on the event loop at each edge."""
        self._publication_listeners.add(listener)

        def unsubscribe() -> None:
            self._publication_listeners.discard(listener)

        return unsubscribe

    def _set_publishing_provider(self, event: _ProviderEvent | None) -> None:
        if self._publishing_provider is event:
            return
        self._publishing_provider = event
        for listener in self._publication_listeners:
            asyncio.get_running_loop().call_soon(listener)

    async def bind_state_store(self, store: StateStore) -> None:
        if not isinstance(store, StateStore):
            raise TypeError("managed TX requires the exact Web StateStore")
        async with self._transition_lock:
            if self._state_store is not None:
                raise RuntimeError("managed TX StateStore is already bound")
            self._state_store = store
            self._observation_generation = int(store.provider_generation)
            self._unsubscribe = store.subscribe_provider_generation(
                self._provider_generation_changed
            )
            self._unsubscribe_readings = store.subscribe_observations(
                self._on_observation
            )
            await self._ensure_current_locked()

    def _on_observation(self, observation: Observation) -> None:
        if (
            observation.path == _PTT_PATH
            and observation.source.source in RADIO_READBACK_SOURCES
        ):
            self._authority.note_radio_reading()

    def radio_tx_since(self, since: float) -> bool:
        """Whether the radio reported TX in an observation newer than ``since``."""
        return self._rf_state_since(since, readback_only=True) is RfState.TX

    def tx_readback_supported(self) -> bool:
        """Whether the profile declares a TX-state readback (MOR-5433).

        From the profile capability (``tx_readback``, derived in
        ``rig_loader``), decided once at composition — never a model name.
        """
        return self._tx_readback_supported

    def radio_rx_since(self, since: float) -> bool:
        """Whether the radio reported RX in an observation newer than ``since``."""
        return self._rf_state_since(since, readback_only=True) is RfState.RX

    def _control_rf_state_since(self, since: float) -> RfState:
        return self._rf_state_since(since, readback_only=False)

    def _rf_state_since(self, since: float, *, readback_only: bool) -> RfState:
        store = self._state_store
        if store is None:
            return RfState.UNKNOWN
        return resolve_rf_state(
            store.snapshot(), readback_only=readback_only, observed_after=since
        )

    def _release_readback_is_current(self, generation: int) -> bool:
        event = self._events.get(generation)
        return event is not None and self._candidate_is_current(event)

    def _provider_generation_changed(self, generation: int) -> None:
        self._observation_generation = int(generation)
        identity = self._live_transport_identity
        if identity is not None:
            self._stale_transport_identities.append(identity)
        self._live_transport_identity = None
        self._poison_active()

    async def transport_ready(self, identity: object) -> None:
        async with self._transition_lock:
            if self._shutdown_task is not None and (
                self._shutdown_task.done() or not self.release_required
            ):
                return
            await self._publish_transport_locked(identity)

    async def command_path_open(self, identity: object) -> None:
        """An opened command path, handed over before any read on it.

        While the shutdown drain owes a release of ours, the path is
        published at once and the authority writes the release on it: no
        read, reply, identity answer or poll pass of the backend stands
        before that write. At any other time the backend's own readiness
        gates decide when the path is published, as before.
        """
        async with self._transition_lock:
            if not self.release_draining:
                return
            try:
                await self._publish_transport_locked(identity)
            except Exception:
                # Fail-soft: the backend calls this inside its own reconnect,
                # and the authority's shutdown still owes the release.
                logger.warning(
                    "managed TX: an opened command path could not carry the "
                    "owed release",
                    exc_info=True,
                )

    async def _publish_transport_locked(self, identity: object) -> None:
        if any(identity is stale for stale in self._stale_transport_identities):
            return
        if self._state_store is None and self._live_transport_identity is not None:
            return
        active = self._active_provider
        if active is not None and active.transport_identity is not identity:
            self._stale_transport_identities.append(active.transport_identity)
            self._poison_active()
        self._live_transport_identity = identity
        await self._join_transition_locked()
        await self._ensure_current_locked()

    async def transport_unavailable(self, identity: object) -> None:
        async with self._transition_lock:
            if self._shutdown_task is not None:
                return
            await self._release_transport_locked(identity)

    async def _release_transport_locked(self, identity: object) -> None:
        if self._live_transport_identity is not identity:
            return
        if self._active_provider is not None:
            # A key still in flight is lost with the link, not superseded.
            self._effect_lane.note_link_gone(self._active_provider.provider_generation)
            submission = await self._submit_automatic_release()
            await submission.wait_settlement()
        self._stale_transport_identities.append(identity)
        self._live_transport_identity = None
        self._poison_active()
        await self._join_transition_locked()

    async def _submit_automatic_release(self) -> ManagedTxSubmission:
        """Release our own transmission; any one until the start is settled."""
        if self.startup_settled:
            return await self._authority.submit_release_ours()
        return await self._authority.submit_force_off()

    async def release_command_path(
        self, identity: object, timeout: float, *, eligible: bool
    ) -> None:
        if identity is None or self._live_transport_identity is not identity:
            if (
                self._live_transport_identity is None
                and self._authority.snapshot_nowait().state.release_required
            ):
                self._authority.note_unconfirmed_retirement()
            return
        self._authority.fence_provider_retirement()
        loop = asyncio.get_running_loop()
        retirement = self._retirement_deadline
        if retirement is None or retirement[0] is not identity:
            retirement = (identity, loop.time() + timeout)
            self._retirement_deadline = retirement

        async def release() -> None:
            async with self._transition_lock:
                shutdown = self._shutdown_task
                if shutdown is None:
                    await self._release_transport_locked(identity)
                    return
            await asyncio.shield(shutdown)

        try:
            remaining = retirement[1] - loop.time()
            if eligible and remaining > 0:
                await asyncio.wait_for(release(), remaining)
        except Exception:
            logger.warning("managed TX command-path retirement failed", exc_info=True)
        finally:
            if (
                self._shutdown_task is None
                and self._live_transport_identity is identity
            ):
                self._stale_transport_identities.append(identity)
                self._live_transport_identity = None
                try:
                    self._poison_active()
                except Exception:
                    logger.warning(
                        "managed TX provider retirement failed", exc_info=True
                    )
            if self._authority.snapshot_nowait().state.release_required:
                self._authority.note_unconfirmed_retirement()
                logger.warning("unkey unconfirmed; the radio may still be transmitting")

    def validate_state_store(
        self, store: StateStore, *, transport_pending: bool = False
    ) -> None:
        if self._state_store is not store:
            raise RuntimeError("managed TX StateStore identity mismatch")
        generation = int(store.provider_generation)
        active = self._active_provider
        if self._observation_generation != generation:
            raise RuntimeError("managed TX observation generation mismatch")
        if transport_pending and self._live_transport_identity is None:
            # MOR-2876: the caller reports that the radio's port is not open,
            # so there is no transport for a provider to stand on yet.
            return
        if active is None or active.observation_generation != generation:
            raise RuntimeError("managed TX provider is not current")

    async def _ensure_current_locked(self) -> None:
        store = self._state_store
        identity = self._live_transport_identity
        if store is None or identity is None or self._active_provider is not None:
            return
        observation_generation = int(store.provider_generation)
        if observation_generation != self._observation_generation:
            return
        self._next_provider_generation += 1
        event = _ProviderEvent(
            self._next_provider_generation, observation_generation, identity
        )
        try:
            self._set_publishing_provider(event)
            await self._prepare_provider(event)
            if not self._candidate_is_current(event):
                await self._retire_once(event)
                return
            self._events[event.provider_generation] = event
            await self._publish_prepared_provider(event)
        finally:
            self._set_publishing_provider(None)

    async def _publish_prepared_provider(self, event: _ProviderEvent) -> None:
        """Publish a prepared provider as one cancellation-joined unit.

        The bounded sequence — startup PTT read, release-debt recording,
        provider availability, currency re-check, activation — runs as
        its own task, and a cancellation of the activating caller joins
        it to completion instead of bisecting it (round-2 review P1):
        the read still reaches its answer, any debt is still recorded,
        and the provider is still published so its retry force-offs a
        rig the read found keyed. Shutdown can therefore never drain a
        half-activated provider as clean while the radio stays keyed.

        A shutdown-time blanket cancellation may also cancel the
        publication task itself — before its first instruction, so none
        of its own bookkeeping ran (round-3 review P1). The owning
        wrapper therefore performs the fail-closed abort bookkeeping
        for every publication that did not complete, and the
        ``done()``-guarded join exits without spinning (the shield of a
        cancelled task re-raises without yielding).
        """
        publication = asyncio.create_task(
            self._publish_provider_once(event),
            name="managed-tx-provider-publication",
        )
        publication.add_done_callback(self._harvest)
        cancelled = False
        while not publication.done():
            try:
                await asyncio.shield(publication)
            except asyncio.CancelledError:
                cancelled = True
        if publication.cancelled():
            await self._abort_prepared_publication(event)
            raise asyncio.CancelledError
        if cancelled:
            raise asyncio.CancelledError
        await publication

    async def _abort_prepared_publication(self, event: _ProviderEvent) -> None:
        """Fail-closed bookkeeping for a publication that did not complete.

        An aborted publication leaves an unresolved PTT read behind, so
        the release is owed, never assumed clean: the debt keeps every
        shutdown path from draining the provider as clean while the rig
        may still be keyed. Idempotent — a publication whose own error
        path already recorded the debt or retired the event no-ops
        here.
        """
        try:
            # Admitted after ``close_ingress_for_shutdown`` too: a closed
            # ingress refuses keying, never a release (Codex gate P0).
            await self._submit_automatic_release()
        except Exception:
            # Only a closed, terminated or already shutting-down
            # authority refuses; its own shutdown path then owes and
            # drives the release.
            logger.info(
                "managed_tx.startup_unkey: recording the release debt of "
                "an aborted publication failed; the authority's own "
                "shutdown path owes the release",
                exc_info=True,
            )
        await self._retire_once(event)

    async def _publish_provider_once(self, event: _ProviderEvent) -> None:
        # MOR-4186 review P1-1: PTT is read and any release debt is
        # recorded BEFORE the provider is published. While the read is
        # in flight the authority holds no provider, so no managed
        # ingress can be admitted and this release can never hit a TX
        # this process owns; provider_available() then issues the
        # force_receive under its own lock, before any ingress can key.
        try:
            startup_release = await self._record_startup_release()
            await self._authority.provider_available(event.provider_generation)
        except BaseException:
            # Any abort — a failed publication or a cancellation of the
            # publication task itself — retires the prepared provider;
            # the owning wrapper records the fail-closed release debt.
            await self._retire_once(event)
            raise
        if not self._candidate_is_current(event):
            cleanup = self._authority.start_provider_unavailable()
            await asyncio.shield(cleanup)
            await self._retire_once(event)
            return
        self._active_provider = event
        if startup_release is not None:
            await self._log_startup_release(startup_release)

    async def _record_startup_release(self) -> _StartupRelease | None:
        """MOR-4186: record a release debt for a rig still keyed at the edge.

        Runs once at every provider activation — process start and every
        radio (re)connect, the one edge every backend already reports
        through :meth:`transport_ready` — while the authority still holds
        no provider: no managed ingress can be admitted yet, so a TX
        this process owns can never be caught by this release (the
        review's P1-1 race). The read itself is needed every time: on a
        link that does not answer it, the time-out and the reopened
        transport must come before the provider is published, not under
        the first key. It leads to a release only until the start is
        settled (MOR-6200): a key found at a later reconnect is the
        operator's, one of ours is already owed. PTT is read through the
        backend's normal read path
        (:class:`~rigplane.core.radio_protocol.TransmitStateReadable`);
        only a reading that positively says transmitting with a verified
        readback (the protocol's freshness proof — a bare value is not)
        while this process owes no release (the state a SIGKILLed Core
        leaves behind on a USB-serial rig with no link watchdog)
        records exactly one release debt:
        :meth:`ManagedTxAuthority.submit_force_off` with no provider,
        i.e. ``ManagedTxSubmission.pending_release``.
        :meth:`ManagedTxAuthority.provider_available` then issues the
        ``RetryForceReceive`` under its own lock before any ingress can
        key, and every TX ON is refused while the debt stays owed. An
        unconfirmed release keeps the authority's fail-closed retry
        policy and its visible release debt, surfaced by
        :meth:`_log_startup_release` as "may still be transmitting";
        nothing here reports the rig as receiving. A PTT read that
        fails or is unreadable does nothing (no blind writes) and logs
        at INFO; an unverified "transmitting" reading also leaves the
        rig untouched and logs at WARNING. Never raises: this is part
        of the connect path.
        """
        actuator = self._actuator
        if not isinstance(actuator, TransmitStateReadable):
            self.startup_settled = True
            return None
        backend = getattr(actuator, "backend_id", None)
        backend_label = (
            backend
            if isinstance(backend, str) and backend
            else (type(actuator).__name__)
        )
        model = getattr(actuator, "model", None)
        model_label = model if isinstance(model, str) and model else "unknown"
        try:
            projection = await self._authority.snapshot()
            state = projection.state
            if (
                state.intent.kind is not ManagedTxIntentKind.RX
                or state.release_required
                or state.pending_effect is not None
            ):
                # A managed-TX owner or a release this process already
                # owes covers the rig; the startup release is only for
                # a key nothing in this process made.
                self.startup_settled = True
                return None
            reading = await actuator.read_transmit_state()
        except Exception:
            # Not an error: a radio whose PTT cannot be established is
            # left untouched (no blind writes).
            logger.info(
                "managed_tx.startup_unkey: PTT read at connect failed; "
                "leaving the rig untouched",
                exc_info=True,
            )
            return None
        if self.startup_settled:
            return None
        if reading.value is not True:
            if reading.value is False:
                self.startup_settled = True
            if reading.value is None:
                logger.info(
                    "managed_tx.startup_unkey: PTT unreadable at connect "
                    "(%s); leaving the rig untouched",
                    reading.failure or "no value",
                )
            return None
        if reading.failure is not None or not reading.verified_readback:
            # The read contract: a returned value does not by itself prove
            # a fresh physical-radio read, so an unverified "transmitting"
            # is not the positive answer rule 4 requires.
            logger.warning(
                "managed_tx.startup_unkey: backend=%s model=%s PTT "
                "reading at connect says transmitting without a "
                "verified readback (failure=%s verified=%s); leaving "
                "the rig untouched",
                backend_label,
                model_label,
                reading.failure,
                reading.verified_readback,
            )
            return None
        try:
            await self._authority.submit_force_off()
        except Exception:
            logger.warning(
                "managed_tx.startup_unkey: backend=%s model=%s was "
                "transmitting at connect with no managed-TX owner; "
                "force_receive could not be submitted",
                backend_label,
                model_label,
                exc_info=True,
            )
            return None
        self.startup_settled = True
        return _StartupRelease(backend_label, model_label)

    async def _log_startup_release(self, release: _StartupRelease) -> None:
        """Log the startup release outcome from the post-availability state.

        The outcome is read from the authority snapshot after
        :meth:`ManagedTxAuthority.provider_available` issued the
        force_receive: ``release_required`` is cleared only by an
        accepted readback, so a debt still visible here means the rig
        may still be transmitting.
        """
        projection = await self._authority.snapshot()
        if projection.state.release_required:
            logger.warning(
                "managed_tx.startup_unkey: backend=%s model=%s was "
                "transmitting at connect with no managed-TX owner; the "
                "release stays owed and the rig may still be transmitting",
                release.backend_label,
                release.model_label,
            )
        else:
            logger.warning(
                "managed_tx.startup_unkey: backend=%s model=%s was "
                "transmitting at connect with no managed-TX owner; "
                "force_receive confirmed",
                release.backend_label,
                release.model_label,
            )

    def _candidate_is_current(self, event: _ProviderEvent) -> bool:
        store = self._state_store
        return (
            (self._shutdown_task is None or not self._shutdown_task.done())
            and store is not None
            and self._live_transport_identity is event.transport_identity
            and self._observation_generation == event.observation_generation
            and int(store.provider_generation) == event.observation_generation
        )

    def _poison_active(self) -> None:
        # A superseded publication no longer owns the readiness hold, even
        # while its task is still winding down.
        if not self.provider_publication_pending:
            self._set_publishing_provider(None)
        event = self._active_provider
        if event is None:
            return
        cleanup = self._authority.start_provider_unavailable()
        self._active_provider = None
        previous = self._transition_task

        async def finish() -> None:
            if previous is not None:
                await asyncio.shield(previous)
            await asyncio.shield(cleanup)
            await self._retire_once(event)

        task = asyncio.create_task(finish())
        task.add_done_callback(self._harvest)
        self._transition_task = task

    async def _poison_tx_generation(self, generation: int) -> None:
        async with self._transition_lock:
            active = self._active_provider
            if active is None or active.provider_generation != generation:
                return
            self._poison_active()
            await self._join_transition_locked()

            async def recover() -> None:
                async with self._transition_lock:
                    if self._shutdown_task is None or not self._shutdown_task.done():
                        await self._ensure_current_locked()

            self._recovery_task = asyncio.create_task(recover())
            self._recovery_task.add_done_callback(self._harvest)

    async def _retire_once(self, event: _ProviderEvent) -> None:
        if event.provider_generation in self._retired_generations:
            return
        await self._retire_provider(event)
        self._retired_generations.add(event.provider_generation)

    async def _join_transition_locked(self) -> None:
        task = self._transition_task
        if task is not None:
            await asyncio.shield(task)
            if self._transition_task is task:
                self._transition_task = None

    @staticmethod
    def _harvest(task: asyncio.Task[None]) -> None:
        if not task.cancelled():
            task.exception()

    async def shutdown(self, termination: asyncio.Event) -> ShutdownResult:
        async with self._transition_lock:
            task = self._shutdown_task
            if task is None:
                self._authority.close_ingress_for_shutdown()
                task = asyncio.create_task(self._complete_shutdown(termination))
                self._shutdown_task = task
        return await asyncio.shield(task)

    async def retry_release_link_now(self) -> None:
        """Restart the shutdown link-restore loop so a fresh try starts at once.

        Only while a shutdown is running, the actuator can reopen its release
        link, our release is still owed and the link is down: the running
        link-restore task is replaced with a new one. A try already in flight
        is cancelled and joined before the new try opens the link. Otherwise
        this does nothing. The normal path then writes and confirms PTT-off;
        no write path, no second ownership judgement and no new retry live
        here.

        A link that is back before the drain deadline is released, unless the
        backend's own open try is still stuck at that moment (a serial port
        open has its own 5 s limit and is not interrupted); one that returns
        later, inside the window, is best effort. The whole drain stays
        within 4.0 s.
        """
        async with self._transition_lock:
            if self._shutdown_task is None or self._shutdown_task.done():
                return
            actuator = self._actuator
            if not isinstance(actuator, ReleaseLinkReopenable):
                return
            if not self.release_required or actuator.release_link_up:
                return
            old = self._link_restore_task
            if old is None or old.done():
                return
            old.cancel()
        await asyncio.gather(old, return_exceptions=True)
        async with self._transition_lock:
            if self._shutdown_task is None or self._shutdown_task.done():
                return
            if not self.release_required or actuator.release_link_up:
                return
            if self._link_restore_task is not old:
                return
            task = asyncio.create_task(self._restore_release_link())
            task.add_done_callback(self._harvest)
            self._link_restore_task = task

    async def _restore_release_link(self) -> None:
        """Bring a lost link back while the shutdown still owes a release.

        MOR-6465: a backend's own reconnect can wait longer than the drain. It
        only restores the link; the authority alone owns the release.
        """
        actuator = self._actuator
        if not isinstance(actuator, ReleaseLinkReopenable):
            return
        timing = actuator.release_link_timing
        while True:
            if self.release_required and not actuator.release_link_up:
                try:
                    async with asyncio.timeout(timing.attempt_s):
                        await actuator.reopen_release_link()
                except Exception:
                    logger.debug("managed TX release link still down", exc_info=True)
                # MOR-6600: a connect can answer a cancel with its own error
                # (Python 3.11's ``wait_for``), which the clause above catches.
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise asyncio.CancelledError
            await asyncio.sleep(timing.retry_s)

    async def _complete_shutdown(self, termination: asyncio.Event) -> ShutdownResult:
        try:
            task = self._transition_task
            if task is not None:
                await asyncio.shield(task)
            if self._active_provider is None:
                # The clean-close shortcut never discards a release: close()
                # refuses an authority that still owes one, and the owed
                # release then goes through the authority's shutdown, which
                # reports DRAINED only after a confirmed release.
                try:
                    await self._authority.close()
                except RuntimeError:
                    pass
                else:
                    return ShutdownResult.DRAINED

            async def retire(generation: int) -> None:
                event = self._events.get(generation)
                if event is None:
                    raise RuntimeError("managed TX retirement lost provider event")
                await self._retire_once(event)

            if not self.startup_settled:
                # Unknown counts as ours: the shutdown below then releases, once.
                self._abort_fence.unrecorded_tx = True
            link = asyncio.create_task(self._restore_release_link())
            link.add_done_callback(self._harvest)
            self._link_restore_task = link
            try:
                result = await self._authority.shutdown(
                    retire_provider=retire, termination=termination
                )
            finally:
                current = self._link_restore_task
                self._link_restore_task = None
                if current is not None:
                    current.cancel()
            terminal = self._active_provider
            self._active_provider = None
            self._live_transport_identity = None
            if result is ShutdownResult.TERMINATED and terminal is not None:
                await self._retire_once(terminal)
            return result
        finally:
            recovery = self._recovery_task
            if recovery is not None:
                recovery.cancel()
                await asyncio.gather(recovery, return_exceptions=True)
            for unsubscribe in (self._unsubscribe, self._unsubscribe_readings):
                if unsubscribe is not None:
                    unsubscribe()
            self._unsubscribe = self._unsubscribe_readings = None


@asynccontextmanager
async def release_managed_tx_before_retirement(
    radio: object, identity: object = None, *, eligible: bool
) -> AsyncIterator[None]:
    composition = getattr(radio, "_managed_tx_composition", None)
    if identity is None:
        identity = getattr(composition, "command_path_identity", None)
    release_command_path = getattr(composition, "release_command_path", None)
    from rigplane.runtime.radio import _MANAGED_TX_TEARDOWN_TIMEOUT_S

    cancelled = None
    try:
        if callable(release_command_path):
            await release_command_path(
                identity, _MANAGED_TX_TEARDOWN_TIMEOUT_S, eligible=eligible
            )
    except asyncio.CancelledError as exc:
        cancelled = exc
    try:
        yield
    finally:
        if cancelled is not None:
            raise cancelled


def install_managed_tx_composition(
    radio: object, composition: ManagedTxCompositionPort
) -> None:
    if getattr(radio, "_managed_tx_composition", None) is not None:
        raise RuntimeError("managed TX composition is already installed")
    try:
        radio_namespace = vars(radio)
    except TypeError:
        radio_namespace = {}
    has_local_tx_work = "_local_tx_work" in radio_namespace
    prior_local_tx_work = radio_namespace.get("_local_tx_work")
    if has_local_tx_work and prior_local_tx_work is not None:
        raise RuntimeError("radio local TX work runner is already installed")
    installer = getattr(radio, "install_managed_tx_composition", None)
    raw_set_ptt = getattr(radio, "set_ptt", None)
    if not callable(raw_set_ptt):
        raise RuntimeError("radio cannot block raw PTT fallback")

    async def guarded_set_ptt(on: bool) -> None:
        if type(on) is not bool:
            raise TypeError("PTT requires a bool")
        if on:
            raise RuntimeError("raw PTT ON is blocked by production composition")
        submission = await composition.authority.submit_force_off()
        await submission.wait_settlement()

    try:
        if has_local_tx_work:
            setattr(radio, "_local_tx_work", composition.local_tx_work_runner)
        setattr(radio, "set_ptt", guarded_set_ptt)
        if callable(installer):
            installer(composition)
        else:
            setattr(radio, "_managed_tx_composition", composition)
            setattr(radio, "managed_tx", composition.legacy_supervisor)
        if getattr(radio, "_managed_tx_composition", None) is not composition:
            raise RuntimeError("radio did not retain the managed TX composition")
    except BaseException:
        setattr(radio, "set_ptt", raw_set_ptt)
        if has_local_tx_work:
            setattr(radio, "_local_tx_work", prior_local_tx_work)
        if getattr(radio, "_managed_tx_composition", None) is composition:
            setattr(radio, "_managed_tx_composition", None)
        raise
