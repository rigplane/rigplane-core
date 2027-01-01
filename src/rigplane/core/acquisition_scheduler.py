"""Backend-neutral acquisition scheduling for state freshness repair."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final, Literal, Protocol, TypedDict

from rigplane.core.exceptions import BackgroundSendDropped, CommandError
from rigplane.core.state_acquisition_policy import (
    ACQUISITION_BUDGET_MARGIN,
    SLOW_RECEIVER_DEMOTION_PATH,
    AcquisitionPolicy,
    AvailabilityClause,
    AvailabilityOperator,
    BudgetFit,
    ExternalCatPauseBehavior,
    FieldAvailability,
    FieldCapability,
    MeterCoalescingPolicy,
    RadioAcquisitionProfile,
    ReconciliationPriority,
    UnavailableReason,
    acquisition_policy_for_class,
    fit_to_budget,
)
from rigplane.core.state_pipeline_contracts import (
    AcquisitionClass,
    ChangeSet,
    FieldChange,
    FieldFamily,
    FieldPath,
    Observation,
    SourceMetadata,
    VfoSlot,
    acquisition_class_for_path,
    demoted_acquisition_class,
    startup_critical_path,
)
from rigplane.core.state_store import (
    FieldSnapshot,
    FreshnessClock,
    FreshnessState,
    ReconciliationRequest,
    SnapshotDelta,
    StateSnapshot,
    StateStore,
)
from rigplane.core.tx_target import KnownTxTarget, tx_target_from_dict
from rigplane.startup_abort import StartupAbortReason, StartupCriticalReadFailure

__all__ = [
    "AcquisitionMethod",
    "AcquisitionQuery",
    "AcquisitionExecutionResult",
    "AcquisitionExecutor",
    "AcquisitionPriority",
    "AcquisitionQueryResolver",
    "AcquisitionRequest",
    "AcquisitionScheduler",
    "AcquisitionStatus",
    "DeclaredCommandDefect",
    "EnsureFreshResult",
    "IcomCivAcquisitionExecutor",
    "MeterObservationCoalescer",
    "RadioStateModelService",
    "StateFreshnessService",
    "FRESHNESS_DECAY_LIMIT_RATIO",
    "adaptive_cadence_limit",
    "availability_clause_holds",
    "civ_acquisition_executor_for_provider",
    "civ_route_for_query",
    "civ_transport_budget_hz",
    "derive_active_receiver_value",
    "derive_tx_active",
    "provider_uses_civ_acquisition",
    "resolve_available_when",
    "tx_active",
]


logger = logging.getLogger(__name__)


class DeclaredCommandDefect(RuntimeError):
    """A declared read the radio refused, or answered in another shape.

    A product defect — profile, parser or firmware mismatch — as opposed to
    link quality, which reaches a backend as a transport error and never
    builds one of these.

    ``str()`` is the detail clause the startup gate puts between ``aborted:``
    and ``Refusing to start a half-working server.``; it names the declared
    paths and, for a refusal or a parse failure, the command or parse template
    and the frame received verbatim.

    ``reason_code`` is the typed start-up abort cause (MOR-4972); the gate
    renders it as the ``[reason=<code>]`` token its abort message carries.
    """

    def __init__(
        self,
        *,
        label: str,
        paths: tuple[FieldPath, ...],
        command: str,
        frame: str,
        detail: str,
        reason_code: StartupAbortReason | None = None,
        fallback_command: str = "",
        critical_read: StartupCriticalReadFailure | None = None,
    ) -> None:
        self.label = label
        self.paths = paths
        self.command = command
        #: MOR-5004: the plain read also tried for this path (``"03"``), or
        #: empty when only ``command`` was sent.
        self.fallback_command = fallback_command
        self.frame = frame
        self.detail = detail
        #: Typed start-up abort cause (MOR-4972), set by the producer
        #: that builds the defect — never sniffed out of the text.
        self.reason_code = reason_code
        self.critical_read = critical_read
        parts = [f"declared read {label!r} ({', '.join(str(p) for p in paths)})"]
        if command:
            fallback = f" (fallback {fallback_command!r})" if fallback_command else ""
            parts.append(f"command {command!r}{fallback}")
        if frame:
            parts.append(f"frame {frame!r}")
        super().__init__(f"{'; '.join(parts)}: {detail}")


DeclaredReadFailure = Literal["refused", "malformed", "timeout"]

#: Closed map from a declared-read failure to its start-up abort code
#: (MOR-4972) — the only place this mapping lives.
_DECLARED_FAILURE_REASON_CODES: dict[DeclaredReadFailure, StartupAbortReason] = {
    "refused": StartupAbortReason.DECLARED_READ_REFUSED,
    "malformed": StartupAbortReason.DECLARED_READ_MALFORMED,
    "timeout": StartupAbortReason.DECLARED_READ_TIMEOUT,
}


AcquisitionMethod = Literal["poll", "command_response", "wait_for_unsolicited"]

#: Default for :meth:`AcquisitionScheduler.unobserved_startup_paths`'s
#: ``availability`` keyword: no field's declared conditions were resolved,
#: so every path keeps the membership it had before ``available_when``.
_NO_RESOLVED_AVAILABILITY: Mapping[FieldPath, bool | None] = MappingProxyType({})


def _availability_counters(snapshot: StateSnapshot) -> tuple[int, int, int, int]:
    """The store counters a snapshot's content and path presence depend on.

    Every value write, observation, discard, freshness transition or
    provider epoch bump moves at least one of these four counters, so
    within one store's lineage an unchanged tuple means the stored
    content is unchanged (MOR-4227). The tuple is NOT unique across
    stores: two fresh stores with the same write pattern collide, which
    is why only a consumer pinned to one store (the freshness service's
    discard scan) may skip work off it.
    """

    return (
        snapshot.state_revision,
        snapshot.freshness_revision,
        snapshot.observation_seq,
        snapshot.provider_generation,
    )


@dataclass(frozen=True, slots=True)
class AcquisitionQuery:
    """Lossless semantic envelope for one CI-V acquisition query."""

    command: int
    sub: int | None = None
    data: bytes = b""
    receiver: int | None = None


#: ``(query, request priority, acquisition class of the field being read)``.
#: The class lets a sender put KEYING reads (the PTT read-back) on a lane that
#: queued background reads cannot delay (MOR-3863).
AcquisitionQuerySender = Callable[
    [AcquisitionQuery, "AcquisitionPriority", AcquisitionClass],
    Awaitable[None],
]
AcquisitionQueryResolver = Callable[[FieldPath], AcquisitionQuery | None]
CivCmd29Support = Callable[[int, int | None], bool]


class AcquisitionPriority(StrEnum):
    """Scheduler priority classes for backend acquisition requests."""

    BACKGROUND = "background"
    RECONCILIATION = "reconciliation"
    NORMAL = "normal"
    COMMAND = "command"
    USER = "user"


#: Priorities of requests the scheduler raises itself (cadence and priming
#: reads, reconciliation hints), the only ones the conditional-availability
#: gate withholds at dispatch (MOR-3630).
_AUTOMATIC_PRIORITIES = frozenset(
    {AcquisitionPriority.BACKGROUND, AcquisitionPriority.RECONCILIATION}
)


class AcquisitionStatus(StrEnum):
    """Result of an ensure-fresh request."""

    FRESH = "fresh"
    QUEUED = "queued"
    DEFERRED = "deferred"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class AcquisitionExecutionResult:
    """Backend executor result for one scheduler request attempt."""

    sent_paths: tuple[FieldPath, ...] = ()
    failed_paths: tuple[FieldPath, ...] = ()
    failure_reason: str = ""


class AcquisitionExecutor(Protocol):
    """Backend-owned executor for scheduler acquisition requests."""

    async def execute(
        self,
        request: AcquisitionRequest,
        *,
        already_sent_paths: frozenset[FieldPath],
    ) -> AcquisitionExecutionResult:
        """Send backend reads for paths not already in flight."""


@dataclass(frozen=True, slots=True)
class AcquisitionRequest:
    """One backend-neutral acquisition request emitted by the scheduler."""

    id: str
    paths: tuple[FieldPath, ...]
    priority: AcquisitionPriority
    reason: str
    reasons: tuple[str, ...]
    requested_at_monotonic: float
    deadline_monotonic: float
    max_age: float
    timeout: float | None
    provider: str
    acquisition_method: AcquisitionMethod
    policy: AcquisitionPolicy
    capability_ids: tuple[str, ...]
    external_cat_paused: bool = False
    external_cat_owner: str | None = None
    source_metadata: dict[str, str | None] | None = None

    def to_dict(self) -> dict[str, object]:
        """Return a stable serializable projection for diagnostics/executors."""

        return {
            "id": self.id,
            "paths": [str(path) for path in self.paths],
            "priority": self.priority.value,
            "reason": self.reason,
            "reasons": list(self.reasons),
            "requestedAtMonotonic": self.requested_at_monotonic,
            "deadlineMonotonic": self.deadline_monotonic,
            "maxAge": self.max_age,
            "timeout": self.timeout,
            "provider": self.provider,
            "acquisitionMethod": self.acquisition_method,
            "policy": self.policy.to_dict(),
            "capabilityIds": list(self.capability_ids),
            "externalCatPaused": self.external_cat_paused,
            "externalCatOwner": self.external_cat_owner,
            "sourceMetadata": self.source_metadata,
        }


@dataclass(frozen=True, slots=True)
class EnsureFreshResult:
    """Model-service result for a synchronous (fire-and-queue) freshness request.

    Returned by :meth:`StateModelService.ensure_fresh`. The call never awaits
    a backend read, so this result describes only the *state at request time*:

    - ``FRESH`` — the requested fields were already fresh and are returned
      inline in :attr:`fields`; no acquisition was scheduled.
    - ``QUEUED`` — acquisition was enqueued; :attr:`request` carries the
      :class:`AcquisitionRequest` (including its ``timeout``, which bounds the
      *backend executor's* in-flight read, not any caller await). The fields
      are NOT yet fresh; the caller must re-project later or read back.
    - ``DEFERRED`` — acquisition was held off (e.g. external CAT ownership);
      :attr:`message` explains why. Also not yet fresh.
    - ``UNAVAILABLE`` — the path cannot be acquired (unsupported / no hook);
      :attr:`message` carries the diagnostic. The caller must use its own
      fallback or surface unavailability.

    In every non-``FRESH`` case the requested data has not been delivered yet:
    a separate async poller drives the executor afterwards. Callers must not
    treat this result as a completed read.
    """

    status: AcquisitionStatus
    fields: tuple[FieldSnapshot, ...] = ()
    request: AcquisitionRequest | None = None
    message: str = ""


@dataclass(frozen=True, slots=True)
class _PendingEnsureFresh:
    paths: tuple[FieldPath, ...]
    max_age: float
    priority: AcquisitionPriority
    reason: str
    reasons: tuple[str, ...]
    timeout: float | None
    requested_at_monotonic: float
    deadline_monotonic: float
    external_cat_owner: str | None


@dataclass(frozen=True, slots=True)
class _AcquisitionRequestKey:
    scope: str
    family: str
    receiver_id: str | None
    slot: str | None
    acquisition_method: AcquisitionMethod
    policy: AcquisitionPolicy


@dataclass(frozen=True, slots=True)
class _CadenceState:
    current_cadence_seconds: float
    next_due_monotonic: float


@dataclass(frozen=True, slots=True)
class _AcquisitionClaim:
    claimant: object
    provider_generation: int


@dataclass(frozen=True, slots=True)
class _PendingCadenceUpdate:
    request_id: str
    semantic_changed: bool
    completed_paths: frozenset[FieldPath]


@dataclass(frozen=True, slots=True)
class _PendingMeterSample:
    observation: Observation
    policy: MeterCoalescingPolicy


_CIV_ACQUISITION_PROVIDERS = frozenset(("icom_civ", "xiegu_civ"))


def civ_route_for_query(
    query: AcquisitionQuery,
    supports_cmd29: CivCmd29Support | None,
) -> AcquisitionQuery | None:
    """The query as it goes out on the wire, or ``None`` if it cannot.

    A receiver-routed query keeps its cmd29 route where the profile has one
    for the command. Without one, MAIN's read goes out plain (the radio
    answers it for the selected receiver) and SUB's cannot be sent. One
    decision for the acquisition executor and for naming the declared path
    a refused read belongs to (MOR-4058).
    """

    if (
        query.receiver is None
        or supports_cmd29 is None
        or supports_cmd29(query.command, query.sub)
    ):
        return query
    if query.receiver != 0:
        return None
    return replace(query, receiver=None)


class IcomCivAcquisitionExecutor:
    """CI-V path-to-query executor for compatible CI-V acquisition profiles."""

    __slots__ = ("_resolve_query", "_send_query", "_supports_cmd29")

    def __init__(
        self,
        send_query: AcquisitionQuerySender,
        *,
        resolve_query: AcquisitionQueryResolver,
        supports_cmd29: CivCmd29Support | None = None,
    ) -> None:
        self._resolve_query = resolve_query
        self._send_query = send_query
        self._supports_cmd29 = supports_cmd29

    async def execute(
        self,
        request: AcquisitionRequest,
        *,
        already_sent_paths: frozenset[FieldPath],
    ) -> AcquisitionExecutionResult:
        sent: list[FieldPath] = []
        failed: list[FieldPath] = []
        failure_reason = ""
        sent_queries: set[AcquisitionQuery] = set()
        for path in request.paths:
            if path in already_sent_paths:
                continue
            query = self.query_for_path(path)
            if query is None:
                failed.append(path)
                failure_reason = failure_reason or "no_civ_query_mapping"
                continue
            routed = civ_route_for_query(query, self._supports_cmd29)
            if routed is None:
                failed.append(path)
                failure_reason = failure_reason or "no_civ_receiver_route"
                continue
            query = routed
            if query in sent_queries:
                sent.append(path)
                continue
            try:
                await self._send_query(
                    query, request.priority, acquisition_class_for_path(path)
                )
            except BackgroundSendDropped:
                if sent:
                    return AcquisitionExecutionResult(sent_paths=tuple(sent))
                raise
            except CommandError as exc:
                # The send seats check the receive-only list against the
                # body that really goes out (a 0x27 scope read with the live
                # scope receiver substituted in). A read the substituted
                # body forbids ends only itself here, never its poll group.
                if getattr(exc, "reason_code", None) != "receive_only":
                    raise
                failed.append(path)
                failure_reason = failure_reason or "receive_only_refused"
                continue
            sent_queries.add(query)
            sent.append(path)
        return AcquisitionExecutionResult(
            sent_paths=tuple(sent),
            failed_paths=tuple(failed),
            failure_reason=failure_reason,
        )

    def query_for_path(
        self,
        path: FieldPath,
    ) -> AcquisitionQuery | None:
        return self._resolve_query(path)


def provider_uses_civ_acquisition(provider: str) -> bool:
    """Return whether *provider* uses the shared CI-V query envelope."""

    return provider in _CIV_ACQUISITION_PROVIDERS


def civ_acquisition_executor_for_provider(
    provider: str,
    send_query: AcquisitionQuerySender,
    *,
    resolve_query: AcquisitionQueryResolver,
    supports_cmd29: CivCmd29Support | None = None,
) -> AcquisitionExecutor | None:
    """Return the shared CI-V executor for providers using this query envelope."""

    if not provider_uses_civ_acquisition(provider):
        return None
    return IcomCivAcquisitionExecutor(
        send_query,
        resolve_query=resolve_query,
        supports_cmd29=supports_cmd29,
    )


_PRIORITY_RANK: dict[AcquisitionPriority, int] = {
    AcquisitionPriority.BACKGROUND: 0,
    AcquisitionPriority.RECONCILIATION: 1,
    AcquisitionPriority.NORMAL: 2,
    AcquisitionPriority.COMMAND: 3,
    AcquisitionPriority.USER: 4,
}
#: MOR-2586: 0 for the highest-ranked acquisition class; ``AcquisitionClass``
#: declares its members in rank order.
_CLASS_RANK: dict[AcquisitionClass, int] = {
    klass: rank for rank, klass in enumerate(AcquisitionClass)
}
_MIN_RECONCILIATION_MAX_AGE = 1e-9
#: MOR-4058: the failure reason of a read the radio refused (CI-V ``FA``).
_REFUSED: Final[str] = "acquisition_request_refused"
#: MOR-3856: the failure reason of a read that got no answer within its
#: declared window — recorded when an unanswered path completes a
#: still-pending request itself (the Yaesu lane shape; a drain seat's
#: terminal timeout is counted under ``acquisition_request_timeout``
#: before the marking runs and finds the request already dropped).
_UNANSWERED: Final[str] = "acquisition_request_unanswered"
STARTUP_CRITICAL_READ_EXTRA_ATTEMPTS: Final[int] = 2
STARTUP_CRITICAL_READ_EXTRA_SECONDS: Final[float] = 10.0
#: MOR-1898: liveness budget for a request whose ``max_age`` is the
#: freshness epsilon (``_MIN_RECONCILIATION_MAX_AGE`` or below) and that
#: carries no explicit ``timeout``. Such a
#: ``max_age`` only says "no prior observation may satisfy this" — it is
#: a freshness threshold, not a deadline. Deriving the liveness deadline
#: from it made the request born expired: the first drain sent it, the
#: next tick reported a terminal ``acquisition_request_timeout`` for an
#: answer that was merely one drain tick away (MOR-1898). One answer
#: window, matching the web poller's
#: ``_ACQUISITION_ANSWER_WINDOW_SECONDS``.
_EPSILON_MAX_AGE_LIVENESS_SECONDS: Final[float] = 0.5
# MOR-1490 review R2 (Finding 4): cap the number of never-before-queued paths
# a single prime_unobserved() call will enqueue. Uncapped, a profile carrying
# ~20 non-polling field_policies overrides would emit ~20 CI-V frames in one
# drain cycle (~1s of serial time), starving BACKGROUND-priority meter/PTT
# traffic that shares the same lane. StateFreshnessService's bounded,
# adaptive re-derivation (see
# StateFreshnessService.PRIME_ADAPTIVE_INTERVAL_SECONDS /
# .PRIME_REDERIVE_INTERVAL_SECONDS) picks up whatever this call didn't
# reach.
_PRIME_UNOBSERVED_BURST_LIMIT = 5

#: MOR-2540: adaptive decay must never slow a field's polling past what keeps
#: it fresh. A field polled at least every ``TTL / FRESHNESS_DECAY_LIMIT_RATIO``
#: stays FRESH for its whole window; this is the same "TTL >= 2 * cadence"
#: ratio the IC-7300 profile carries by hand (MOR-1484). The scheduler bounds
#: every field's decay ceiling by this ratio of its own TTL, so all profiles
#: get the rule with no per-profile edits.
FRESHNESS_DECAY_LIMIT_RATIO = 2.0


def adaptive_cadence_limit(policy: AcquisitionPolicy) -> float | None:
    """Return the TTL-bounded ceiling for ``policy``'s adaptive decay cadence.

    The ceiling is the policy's ``adaptive_decay.max_cadence_seconds``, never
    higher than ``freshness_ttl_seconds / FRESHNESS_DECAY_LIMIT_RATIO``: an
    idle field whose polling widens no further than half its TTL still
    re-reads inside its freshness window. A field with no TTL keeps the
    declared ceiling unchanged (there is no freshness window to honour); a
    field with a TTL but no declared ceiling gets the TTL-derived ceiling; a
    field with neither returns ``None`` (unbounded, unchanged).
    """

    limit = policy.adaptive_decay.max_cadence_seconds
    ttl = policy.freshness_ttl_seconds
    if ttl is None:
        return None if limit is None else float(limit)
    freshness_limit = float(ttl) / FRESHNESS_DECAY_LIMIT_RATIO
    if limit is None:
        return freshness_limit
    return min(float(limit), freshness_limit)


def civ_transport_budget_hz(radio: object) -> float | None:
    """Return ``1 / max(gap, round-trip estimate)``, the CI-V query budget.

    A query costs the larger of the send-to-send gap and the round trip,
    because the pacing clock is stamped at send (MOR-2595). The round-trip
    estimate is ``radio._civ_rtt_estimate``: 9 ms on LAN (IC-7610 p95,
    2026-09-25) and the gap itself on serial, which is unmeasured.
    ``None`` when the radio carries no positive ``_civ_min_interval``.
    """

    interval = getattr(radio, "_civ_min_interval", None)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        return None
    if interval <= 0:
        return None
    rtt = getattr(radio, "_civ_rtt_estimate", 0.0)
    if isinstance(rtt, bool) or not isinstance(rtt, (int, float)) or rtt < 0:
        rtt = 0.0
    return 1.0 / max(interval, rtt)


@dataclass(slots=True)
class _ReadRefusal:
    """A path whose read cannot answer now, and when to ask again.

    MOR-4058: the radio refused it (a NAK — a terminal answer). MOR-3856:
    it got no answer within its declared window. Both marks keep the same
    ledger shape — how many times in a row, and the monotonic time before
    which an automatic ask is withheld.
    """

    count: int
    retry_at: float
    failure: DeclaredCommandDefect | None = None
    malformed: bool = False

    def message(self, path: FieldPath) -> str:
        name = path.name.replace("_", " ")
        if self.malformed:
            cause = f"The radio returned an invalid reply for {name}."
        else:
            cause = f"The radio refused to report {name}."
        return (
            f"{cause} The control is unavailable until the radio answers. "
            "The app is still connected."
        )

    def diagnostic(self, path: FieldPath) -> ReadRefusalDiagnostic:
        failure = self.failure
        return {
            "status": "unavailable",
            "message": self.message(path),
            "command": "" if failure is None else failure.command,
            "frame": "" if failure is None else failure.frame,
            "detail": "" if failure is None else failure.detail,
        }


class ReadRefusalDiagnostic(TypedDict):
    """Wire evidence for an unavailable field in the runtime diagnostics."""

    status: Literal["unavailable"]
    message: str
    command: str
    frame: str
    detail: str


class AcquisitionScheduler:
    """Minimal priority/dedupe queue for backend-neutral acquisition reads."""

    __slots__ = (
        "_availability",
        "_budget_fit",
        "_clock",
        "_cadence_by_key",
        "_claims_by_request_id",
        "_class_derived_group_receivers",
        "_consecutive_timeout_by_key",
        "_deferred",
        "_dispatch_by_request_id",
        "_execute_started_at",
        "_executing_request_ids",
        "_external_cat_owner",
        "_external_cat_paused",
        "_external_cat_reason",
        "_failed_request_count",
        "_failure_count_by_reason",
        "_fitted_class_by_key",
        "_fits_without_demote",
        "_next_id",
        "_demoted_queue_envelope",
        "_pending_cadence_by_key",
        "_prime_cursor",
        "_profile",
        "_refused_paths",
        "_reported_read_failures",
        "_unanswered_paths",
        "_requests_by_key",
        "_startup_defect",
        "_startup_read_retry",
        "_startup_read_retry_deadline",
        "_startup_read_budget",
        "_startup_read_sends",
        "_startup_read_timeouts",
        "_startup_read_failures",
        "_tx_active",
    )

    def __init__(
        self,
        *,
        profile: RadioAcquisitionProfile,
        clock: FreshnessClock | None = None,
        transport_budget_hz: float | None = None,
    ) -> None:
        self._profile = profile
        self._clock = clock or FreshnessClock()
        self._requests_by_key: dict[_AcquisitionRequestKey, AcquisitionRequest] = {}
        self._deferred: dict[_AcquisitionRequestKey, _PendingEnsureFresh] = {}
        self._cadence_by_key: dict[_AcquisitionRequestKey, _CadenceState] = {}
        # MOR-2614: consecutive terminal ``acquisition_request_timeout``
        # reports per cadence key. Only the FIRST such timeout of a key keeps
        # the interrupted cadence clock (the lost answer's expedited retry);
        # any other failure reason, any success, and every later consecutive
        # timeout re-arm ``next_due`` one cadence out, so a deterministically
        # failing query can never be re-dispatched on every drain pass.
        self._consecutive_timeout_by_key: dict[_AcquisitionRequestKey, int] = {}
        self._startup_read_retry: dict[FieldPath, float] | None = None
        self._startup_read_retry_deadline: float | None = None
        self._startup_read_budget = (3, 0)
        self._startup_read_sends: dict[FieldPath, int] = {}
        self._startup_read_timeouts: dict[FieldPath, int] = {}
        self._startup_read_failures: dict[FieldPath, DeclaredCommandDefect] = {}
        # MOR-4058: paths whose read the radio refused (NAK); any answer for
        # the path drops it.
        self._refused_paths: dict[FieldPath, _ReadRefusal] = {}
        self._reported_read_failures: set[FieldPath] = set()
        # MOR-3856: paths whose read got no answer within its declared
        # window; any answer for the path drops it the same way.
        self._unanswered_paths: dict[FieldPath, _ReadRefusal] = {}
        self._claims_by_request_id: dict[str, _AcquisitionClaim] = {}
        # request id -> per-path timestamp of the drain pass that sent it,
        # dropped where the request is removed from ``_requests_by_key``.
        self._dispatch_by_request_id: dict[str, dict[FieldPath, float]] = {}
        # Request ids whose executor is inside ``execute`` right now: the
        # frame may already be on the wire while ``record_dispatch`` has not
        # run yet (it only runs after ``execute`` returns). A write
        # confirmation arriving in that window must still get its own
        # dispatch (MOR-2594).
        self._executing_request_ids: set[str] = set()
        # request id -> drain pass clock at which execute began, so an
        # answer that arrives before record_dispatch can still be credited
        # (MOR-2617). Dropped with the execute marker.
        self._execute_started_at: dict[str, float] = {}
        self._pending_cadence_by_key: dict[
            _AcquisitionRequestKey,
            _PendingCadenceUpdate,
        ] = {}
        self._failed_request_count = 0
        self._failure_count_by_reason: dict[str, int] = {}
        self._startup_defect: DeclaredCommandDefect | None = None
        self._next_id = 1
        # Round-robin starting offset into field_policies for
        # prime_unobserved (MOR-1501, A1 from #2415 review): see that
        # method's docstring for why a fixed scan-from-zero starves any
        # reachable field sitting behind >= `limit` permanently-unanswerable
        # leaders in declaration order.
        self._prime_cursor = 0
        self._external_cat_paused = False
        self._external_cat_owner: str | None = None
        self._external_cat_reason = ""
        # MOR-1531: last ``tx_active`` reported by ``due_requests`` or
        # ``note_tx_active``. ``dispatchable_requests()`` reads this cached
        # value to gate RECONCILIATION-priority requests for
        # ``tx_only``-policy fields -- see that method's docstring;
        # ``pending_requests()`` (unfiltered, MOR-1533) never reads it.
        # Defaults to True (no gating) so a scheduler whose caller never
        # calls either update method keeps its pre-existing, unfiltered
        # reconciliation behavior.
        self._tx_active = True
        # MOR-3630: the conditional-availability resolution last reported to
        # ``due_requests`` or ``note_availability``. ``dispatchable_requests``
        # reads it to withhold automatic requests whose every path the
        # current state contradicts -- see that method's docstring. Defaults
        # to nothing resolved (no gating), like ``_tx_active`` defaulting to
        # True.
        self._availability: Mapping[FieldPath, bool | None] = _NO_RESOLVED_AVAILABILITY
        # MOR-2599: the demotation map from the last ``due_requests``
        # computation (key -> (cadence, TTL)); empty otherwise — the demoted
        # cadence clock and queue TTL read it.
        self._demoted_queue_envelope: dict[
            _AcquisitionRequestKey, tuple[float, float]
        ] = {}
        # MOR-2586: empty unless a transport budget was given; see
        # _fit_transport_budget.
        self._fitted_class_by_key: dict[_AcquisitionRequestKey, AcquisitionClass] = {}
        self._budget_fit: dict[bool, BudgetFit] = {}
        # MOR-2599: every class-derived cadence group, keyed by receiver_id
        # ('' when the group's paths are not receiver-scoped); see
        # _poll_cadence_groups. Read at due_requests time by
        # _demote_queue_envelopes.
        self._class_derived_group_receivers: dict[_AcquisitionRequestKey, str] = {}
        self._fits_without_demote: dict[bool, BudgetFit] | None = None
        if transport_budget_hz is not None:
            self._fit_transport_budget(transport_budget_hz)

    def _fit_transport_budget(self, budget_hz: float) -> None:
        """Fit the class-derived poll groups to ``budget_hz`` (MOR-2586).

        A poll group is class-derived when none of its paths has a
        ``field_policies`` entry. Every other group keeps its declared
        cadence and is passed to :func:`fit_to_budget` as reserved demand:
        excluding policies reserved for the other window. Each
        polled path counts as one query per cadence. Receive and transmit
        are fitted separately; the windows that do not fit are logged here,
        in one warning, with their numbers.

        The fit counts the UNDEMOTED demand as the upper bound (MOR-2599):
        the non-selected receiver's demotion only lowers the demand the
        scheduler actually pays, so it never re-fits when ``active`` flips.
        A snapshot of the undemoted fits lets a demoted group's first-tick
        cadence read the demoted class under the SAME fit.
        """

        _validate_positive(budget_hz, label="transport_budget_hz")
        counts: Counter[AcquisitionClass] = Counter()
        reserved = {False: 0.0, True: 0.0}
        for key, paths in self._poll_cadence_groups().items():
            if any(path in self._profile.field_policies for path in paths):
                assert key.policy.cadence_seconds is not None
                rate = len(paths) / key.policy.cadence_seconds
                if not key.policy.rx_only:
                    reserved[True] += rate
                if not key.policy.tx_only:
                    reserved[False] += rate
                continue
            klass = acquisition_class_for_path(paths[0])
            self._fitted_class_by_key[key] = klass
            counts[klass] += len(paths)
        for tx, window in ((False, "receive"), (True, "transmit")):
            fit = fit_to_budget(
                counts,
                budget_hz,
                ACQUISITION_BUDGET_MARGIN,
                tx,
                reserved_hz=reserved[tx],
            )
            self._budget_fit[tx] = fit
            if fit.fits:
                continue
            outcome = (
                "alone at or over the transport budget: class-derived "
                "poll groups not stretched"
                if fit.saturated
                else "class-derived poll groups at their ceiling cadences"
            )
            logger.warning(
                "acquisition budget: %s %s; over the %.2f q/s limit "
                "(%.2f x %.2f q/s transport budget)",
                window,
                f"{fit.demand_hz:.2f} q/s ({reserved[tx]:.2f} q/s "
                f"at explicit profile cadences, {outcome})",
                ACQUISITION_BUDGET_MARGIN * budget_hz,
                ACQUISITION_BUDGET_MARGIN,
                budget_hz,
            )
        self._fits_without_demote = dict(self._budget_fit)

    def _fitted_cadence_seconds(
        self,
        key: _AcquisitionRequestKey,
        declared: float,
    ) -> float:
        """Return the fitted cadence of a class-derived group, else ``declared``.

        Reads the fit for the cached ``tx_active`` (see
        :meth:`note_tx_active`); a class absent from that fit keeps
        ``declared``. MOR-2599: when the group's key has a demoted-queue
        envelope (the non-selected receiver, per the last
        ``due_requests`` computation), the demoted cadence — never faster
        than the undemoted one — wins.
        """

        demoted = self._demoted_queue_envelope.get(key)
        if demoted is not None:
            return demoted[0]
        klass = self._fitted_class_by_key.get(key)
        if klass is None:
            return declared
        fit = self._budget_fit[self._tx_active]
        cadence: float = fit.effective_cadence_seconds.get(klass, declared)
        return cadence

    @property
    def provider(self) -> str:
        """Return the backend/provider id declared by the acquisition profile."""

        provider: str = self._profile.provider
        return provider

    def try_claim(
        self,
        request: AcquisitionRequest,
        *,
        claimant: object,
        provider_generation: int,
    ) -> bool:
        """Atomically bind one pending request flight to its dispatch seat."""

        # Another seat may complete this envelope while a drain awaits an
        # earlier entry from the same per-pass snapshot. The lookup is by
        # request id, not by the key recomputed from ``paths[0]``: the
        # dispatch view may narrow a mixed automatic request to its askable
        # paths (MOR-4063), so the view's first path need not be the one
        # the queued entry is stored under.
        pending = next(
            (
                queued
                for queued in self._requests_by_key.values()
                if queued.id == request.id
            ),
            None,
        )
        if pending is None:
            return False

        existing = self._claims_by_request_id.get(request.id)
        if existing is None or provider_generation > existing.provider_generation:
            self._claims_by_request_id[request.id] = _AcquisitionClaim(
                claimant=claimant,
                provider_generation=provider_generation,
            )
            return True
        if provider_generation < existing.provider_generation:
            return False
        return existing.claimant is claimant

    def claim_is_current(
        self,
        request: AcquisitionRequest,
        *,
        claimant: object,
        provider_generation: int,
    ) -> bool:
        """Return whether this seat still owns the request flight."""

        existing = self._claims_by_request_id.get(request.id)
        return (
            existing is not None
            and existing.claimant is claimant
            and existing.provider_generation == provider_generation
        )

    def release_claim(
        self,
        request_id: str,
        *,
        claimant: object,
        provider_generation: int,
    ) -> None:
        """Release a request flight only when ``claimant`` still owns it."""

        existing = self._claims_by_request_id.get(request_id)
        if (
            existing is not None
            and existing.claimant is claimant
            and existing.provider_generation == provider_generation
        ):
            del self._claims_by_request_id[request_id]

    def note_execute_started(
        self, request_id: str, *, now: float | None = None
    ) -> None:
        """Mark ``request_id`` as inside its executor until it settles.

        The drain calls this before awaiting ``executor.execute`` and calls
        :meth:`note_execute_finished` once the result (or error) is in, so a
        write confirmation arriving while the frame may already be on the
        wire still gets its own dispatch (MOR-2594). ``now`` is that pass's
        clock, the same reading ``record_dispatch`` stores once execute
        returns; an answer timestamped at or after it may be credited while
        the send is still in progress (MOR-2617).
        """

        self._executing_request_ids.add(request_id)
        if now is not None:
            self._execute_started_at[request_id] = now

    def note_execute_finished(self, request_id: str) -> None:
        """Clear the marker set by :meth:`note_execute_started`."""

        self._executing_request_ids.discard(request_id)
        self._execute_started_at.pop(request_id, None)

    def record_dispatch(
        self,
        request_id: str,
        *,
        paths: Iterable[FieldPath],
        now: float,
    ) -> None:
        """Record that the drain pass timestamped ``now`` sent ``paths``.

        ``now`` is the pass's clock reading, taken before its sends. The
        drain calls this with the paths a send actually covered. Times are
        per path because a request's paths need not go out in one send.
        """

        dispatched = self._dispatch_by_request_id.setdefault(request_id, {})
        for path in paths:
            if self._startup_read_retry is not None and path not in dispatched:
                self._startup_read_sends[path] = (
                    self._startup_read_sends.get(path, 0) + 1
                )
            dispatched[path] = now

    def may_credit(
        self,
        request: AcquisitionRequest,
        *,
        observation_timestamp: float,
    ) -> bool:
        """Return whether this observation can answer ``request``'s paths.

        True when a recorded send covered one of ``request.paths`` at or
        before the observation. Also true, with no dispatch record yet, when
        execute for this request began at a pass clock at or before the
        observation. Otherwise false. ``request.paths`` is the caller's
        matched subset.
        """

        dispatched = self._dispatch_by_request_id.get(request.id)
        if dispatched is not None and any(
            path in dispatched and dispatched[path] <= observation_timestamp
            for path in request.paths
        ):
            return True
        started = self._execute_started_at.get(request.id)
        return started is not None and started <= observation_timestamp

    def _forget_dispatch(self, request_id: str) -> None:
        self._dispatch_by_request_id.pop(request_id, None)
        self._executing_request_ids.discard(request_id)
        self._execute_started_at.pop(request_id, None)

    def _in_execute(self, *, request_id: str) -> bool:
        return request_id in self._executing_request_ids

    def _dispatch_covers(
        self,
        request_id: str,
        paths: Iterable[FieldPath],
    ) -> bool:
        dispatched = self._dispatch_by_request_id.get(request_id)
        if dispatched is None:
            return False
        return any(path in dispatched for path in paths)

    def _reissue(
        self,
        request: AcquisitionRequest,
        *,
        key: _AcquisitionRequestKey,
        previous_id: str,
    ) -> AcquisitionRequest:
        """Return ``request`` under a new id.

        A drain keys its in-flight ledger by request id and skips a request
        whose paths it has already sent, so a new id is what makes the next
        pass send them again. The old id's dispatch record and claim are
        dropped with it; a pending cadence update naming it is re-pointed at
        the new id, which is what carries a part-completed group's
        ``semantic_changed`` to the completion that consumes it.
        """

        request_id = f"acq-{self._next_id}"
        self._next_id += 1
        self._forget_dispatch(previous_id)
        self._claims_by_request_id.pop(previous_id, None)
        pending_cadence = self._pending_cadence_by_key.get(key)
        if pending_cadence is not None and pending_cadence.request_id == previous_id:
            self._pending_cadence_by_key[key] = replace(
                pending_cadence,
                request_id=request_id,
            )
        return replace(request, id=request_id)

    def ensure_fresh(
        self,
        paths: FieldPath | str | Iterable[FieldPath | str],
        *,
        max_age: float,
        priority: AcquisitionPriority | str,
        reason: str,
        timeout: float | None = None,
        require_fresh_dispatch: bool = False,
    ) -> EnsureFreshResult:
        """Queue acquisition for one or more field paths if policy allows it.

        Synchronous and fire-and-queue: this only records the request (or
        defers it under external CAT ownership) and returns immediately. The
        enqueued :class:`AcquisitionRequest` carries ``timeout`` for the
        backend executor's later in-flight read; nothing here awaits it.

        ``require_fresh_dispatch`` is for a caller whose answer must come from
        a send made after this call. Without it these paths merge into the
        request already queued under their key and keep its id, which a drain
        that has already sent them skips. With it, such a merge is issued
        under a new id instead. It is not carried through the external-CAT
        deferral (:class:`_PendingEnsureFresh`).

        MOR-1898: ``max_age`` is a freshness threshold — how old a confirmed
        StateStore observation may be — never a liveness deadline on its own.
        This split applies only to the post-write confirmation shape: a
        ``max_age`` at the freshness epsilon (the "no prior observation may
        satisfy this" floor used by post-write confirmations, reconciliation
        fallbacks and the web poller's post-write readback) *without* an
        explicit ``timeout``. Only that request keeps a real liveness budget —
        one answer window — instead of expiring the instant it is queued. Every
        other request keeps the established deadline: ``requested_at +
        max_age``, with ``timeout`` still carried for the backend executor.
        """

        normalized_paths = _normalize_paths(paths)
        _validate_positive(max_age, label="max_age")
        normalized_priority = AcquisitionPriority(str(priority))
        now = self._clock.now()
        liveness_deadline = (
            now + _EPSILON_MAX_AGE_LIVENESS_SECONDS
            if timeout is None and max_age <= _MIN_RECONCILIATION_MAX_AGE
            else None
        )

        availability = self._availability_for(normalized_paths)
        if availability is not None:
            return availability

        if normalized_priority in _AUTOMATIC_PRIORITIES:
            # MOR-4058/MOR-3856: automatic work (priming, cadence,
            # reconciliation) waits out a refusal's or an unanswered
            # window's retry delay; a read asked for by name goes out
            # regardless.
            askable = tuple(
                path
                for path in normalized_paths
                if not self._unavailable_withheld(path, now)
            )
            if not askable:
                return EnsureFreshResult(
                    status=AcquisitionStatus.UNAVAILABLE,
                    message=(
                        f"{', '.join(str(path) for path in normalized_paths)}: "
                        "unavailable (refused, or no answer within its "
                        "window); asked again after its retry delay"
                    ),
                )
            normalized_paths = askable

        if self._external_cat_paused:
            queued: list[AcquisitionRequest] = []
            deferred = False
            for key, grouped_paths in self._request_groups(normalized_paths):
                if self._must_defer_for_external_cat(grouped_paths):
                    deferred = True
                    self._defer(
                        key,
                        _PendingEnsureFresh(
                            paths=grouped_paths,
                            max_age=max_age,
                            priority=normalized_priority,
                            reason=reason,
                            reasons=(reason,),
                            timeout=timeout,
                            requested_at_monotonic=now,
                            deadline_monotonic=(
                                now + max_age
                                if liveness_deadline is None
                                else liveness_deadline
                            ),
                            external_cat_owner=self._external_cat_owner,
                        ),
                    )
                    continue
                queued.extend(
                    self._queue(
                        paths=grouped_paths,
                        max_age=max_age,
                        priority=normalized_priority,
                        reason=reason,
                        timeout=timeout,
                        requested_at=now,
                        external_cat_owner=self._external_cat_owner,
                        deadline_monotonic=liveness_deadline,
                        require_fresh_dispatch=require_fresh_dispatch,
                    )
                )
            if queued:
                return EnsureFreshResult(
                    status=AcquisitionStatus.QUEUED,
                    request=queued[0],
                )
            if deferred:
                return EnsureFreshResult(
                    status=AcquisitionStatus.DEFERRED,
                    message=self._external_cat_reason
                    or "external CAT ownership active",
                )

        queued_requests = self._queue(
            paths=normalized_paths,
            max_age=max_age,
            priority=normalized_priority,
            reason=reason,
            timeout=timeout,
            requested_at=now,
            external_cat_owner=None,
            deadline_monotonic=liveness_deadline,
            require_fresh_dispatch=require_fresh_dispatch,
        )
        if not queued_requests:
            return EnsureFreshResult(
                status=AcquisitionStatus.DEFERRED,
                message=self._external_cat_reason or "external CAT ownership active",
            )
        return EnsureFreshResult(
            status=AcquisitionStatus.QUEUED,
            request=queued_requests[0],
        )

    def pending_requests(self) -> tuple[AcquisitionRequest, ...]:
        """Return ALL queued backend acquisition requests, unfiltered.

        MOR-1533: this is the *lookup* view -- every request currently
        queued in ``_requests_by_key``, regardless of the ``tx_active``
        dispatch gate (MOR-1531) applied by :meth:`dispatchable_requests`.
        Callers that credit an already-sent request against an incoming
        observation (e.g. ``runtime._civ_rx``) must use THIS method: a
        ``tx_only`` RECONCILIATION request dispatched during TX can have its
        answer land after de-key, once the cached ``tx_active`` has already
        flipped False. Before this split, dispatch and lookup shared one
        filtered method, so such an answer became invisible to the credit
        loop and the request lingered in ``_requests_by_key`` forever.

        Callers that DISPATCH (send a wire read) must use
        :meth:`dispatchable_requests` instead.
        """

        return tuple(
            sorted(
                self._requests_by_key.values(),
                key=lambda request: (
                    -_PRIORITY_RANK[request.priority],
                    request.deadline_monotonic,
                    request.requested_at_monotonic,
                    request.id,
                ),
            )
        )

    def dispatchable_requests(self) -> tuple[AcquisitionRequest, ...]:
        """Return queued requests eligible for dispatch, in execution order.

        MOR-1531: while the last ``tx_active`` reported to ``due_requests``
        or ``note_tx_active`` is False, ``RECONCILIATION``-priority requests
        for ``tx_only``-policy fields are withheld from the returned tuple
        (root cause of the live SWR-flap, MOR-1525). ``StateStore.
        mark_stale_due`` has no notion of ``tx_only`` and emits a "stale"
        hint for ANY field past its ``freshness_ttl_seconds``, regardless of
        TX state; filtering here -- at drain time, not enqueue time -- means
        a hint queued during TX but drained after de-key does not fire,
        while a de-key/re-key race can never permanently lose it: the
        request stays in ``_requests_by_key`` (withheld, not deleted) until
        a drain observes ``tx_active=True`` again. Decay is untouched --
        ``mark_stale_due`` has already transitioned the field to STALE
        before the scheduler is consulted; only the resulting re-poll is
        suppressed.

        Other priorities (e.g. an explicit USER-triggered read of a
        ``tx_only`` field) are never gated here -- see
        ``AcquisitionPolicy.tx_only``'s docstring.

        MOR-1533: this is the *dispatch* view -- backend executors/pollers
        must call this, not :meth:`pending_requests` (unfiltered lookup).

        MOR-2586: execution order is priority, then the highest-ranked
        acquisition class among the request's paths, then deadline.

        MOR-3630: an automatic request (``BACKGROUND`` cadence and priming,
        ``RECONCILIATION`` hints) whose every path the last reported
        availability resolution contradicts is withheld the same way: a
        read queued while the radio's mode allowed it and drained after the
        mode changed (the IC-705 PBT read once MAIN reads FM) is not sent
        into a NAK. It stays pending -- withheld, not deleted -- so it goes
        out the first drain that observes the clause set holding again.
        Requests a caller asked for by name (``NORMAL``/``COMMAND``/
        ``USER``) are never gated here. Requests re-queued by
        :meth:`resume_external_cat` pass through the same gate.

        MOR-4063: a MIXED automatic request -- one refused or contradicted
        path queued beside an eligible sibling -- is returned narrowed to
        the paths that may be asked now, so the refused path is not sent
        inside its retry delay while the sibling still goes out. The queued
        request itself keeps every path (withheld, not deleted): once the
        refusal's retry delay expires the path joins the dispatch again.
        """

        now = self._clock.now()
        eligible = (
            self._askable_view(request, now=now)
            for request in self._requests_by_key.values()
            if self.is_dispatchable(request)
        )
        return tuple(
            sorted(
                eligible,
                key=lambda request: (
                    -_PRIORITY_RANK[request.priority],
                    min(
                        _CLASS_RANK[acquisition_class_for_path(path)]
                        for path in request.paths
                    ),
                    request.deadline_monotonic,
                    request.requested_at_monotonic,
                    request.id,
                ),
            )
        )

    def is_dispatchable(self, request: AcquisitionRequest) -> bool:
        """Return whether ``request`` passes the dispatch gates right now.

        The per-request form of :meth:`dispatchable_requests`' filter (the
        phase and conditional-availability gates), for a drain that
        awaits between sends: the tuple it took at the start of the pass can
        go stale while an earlier read is in flight, so it asks again, after
        :meth:`note_availability`, before each send (MOR-3630).
        """

        if (
            self._tx_active
            and request.policy.rx_only
            and request.priority in _AUTOMATIC_PRIORITIES
        ):
            return False
        return (
            self._tx_active
            or request.priority is not AcquisitionPriority.RECONCILIATION
            or not request.policy.tx_only
        ) and not self._contradicted_automatic_request(request)

    def note_tx_active(self, tx_active: bool) -> None:
        """Update the cached ``tx_active`` gate without driving cadence polling.

        rigctld's acquisition drain calls this every cycle so its dispatch
        gate reads the transmit fact as of the drain rather than as of the
        last freshness tick. It and the tick's own cadence call both derive
        that fact with :func:`derive_tx_active` over the canonical
        ``global.tx_state.ptt``.
        """

        self._tx_active = tx_active

    def note_availability(
        self, snapshot: StateSnapshot
    ) -> Mapping[FieldPath, bool | None]:
        """Update the cached conditional availability from ``snapshot``.

        The dispatching seats' drains call this every pass, with the same
        canonical store snapshot the freshness tick resolves against, so
        :meth:`dispatchable_requests` gates on the state as of the drain
        rather than as of the last tick -- the availability twin of
        :meth:`note_tx_active`. :meth:`due_requests` records what its
        caller resolved the same way; the later writer wins.

        Returns the resolution it just recorded (MOR-4227): the freshness
        tick resolves once per tick through this one method and shares
        that map between its discard scan and ``due_requests`` --
        extending the existing mechanism instead of the service keeping
        a second map of its own (round-1 finding 2). The method itself
        re-resolves on every call: a store-counter skip would be sound
        only within one store's lineage, and hand-built snapshots (new
        stores, tests) collide on counters while differing in content.
        """

        self._availability = resolve_available_when(self._profile, snapshot)
        return self._availability

    def _contradicted_automatic_request(self, request: AcquisitionRequest) -> bool:
        """Whether ``request`` is automatic and no path may be asked now.

        A path may not be asked while its declared availability is
        contradicted (MOR-3630) or while a refusal's retry delay runs
        (MOR-4058, :meth:`record_read_refusal`).
        """

        now = self._clock.now()
        return request.priority in _AUTOMATIC_PRIORITIES and all(
            self._availability.get(path, True) is False
            or self._unavailable_withheld(path, now, request_id=request.id)
            for path in request.paths
        )

    def _askable_view(
        self, request: AcquisitionRequest, *, now: float
    ) -> AcquisitionRequest:
        """The dispatch view of ``request``: its askable paths only (MOR-4063).

        An automatic request queued with a sibling mix -- one path refused
        or contradicted, one eligible -- is narrowed to the eligible paths
        so the drain does not send the refused path inside its retry delay.
        Requests a caller asked for by name keep every path they asked for;
        the narrowing never applies to them. The id is kept, so the drain's
        in-flight ledger, claims and dispatch records stay coherent.
        """

        if request.priority not in _AUTOMATIC_PRIORITIES:
            return request
        askable = tuple(
            path
            for path in request.paths
            if self._availability.get(path, True) is not False
            and not self._unavailable_withheld(path, now, request_id=request.id)
        )
        if not askable or askable == request.paths:
            return request
        return self._replace_request_paths(request, paths=askable)

    def due_requests(
        self,
        *,
        now: float | None = None,
        tx_active: bool = False,
        observed_active: str | None = None,
        availability: Mapping[FieldPath, bool | None] = _NO_RESOLVED_AVAILABILITY,
    ) -> tuple[AcquisitionRequest, ...]:
        """Queue and return policy-cadence poll requests that are due.

        ``tx_active`` gates cadence groups whose policy carries ``tx_only``
        (MOR-1485): while False, those groups are skipped entirely (not just
        deduped) — no query is sent and their cadence clock is left
        untouched, so the moment a caller passes ``tx_active=True`` a group
        that has been due all along fires immediately rather than waiting a
        fresh cadence interval from the TX-start moment. Callers derive
        ``tx_active`` from their own observed PTT state; this method has no
        opinion on where that comes from.
        A group with ``rx_only`` follows the same rule for the receive window.

        ``availability`` carries what :func:`resolve_available_when` made of
        each conditional field's declared ``available_when`` clauses
        (MOR-2748): a cadence group whose paths all resolve ``False`` is
        skipped exactly like the ``tx_only`` gate above — no query is sent
        and the cadence clock is untouched, so the group is due the moment
        the clause set holds again. A ``None`` resolution (a clause source
        unobserved) and any path absent from the map keep their previous
        membership; a group with at least one available path still
        dispatches. :meth:`StateFreshnessService.tick` recomputes the map
        against the current snapshot on every pass.

        ``observed_active`` is the currently observed value of
        ``global.slow_state.active`` (MOR-2599): on a profile that polls
        that field, the non-selected receiver's class-derived cadence
        groups poll one class slower. The caller reads it from the same
        store the rest of the tick already reads (see
        :func:`derive_active_receiver_value`); a change takes effect on
        this next computation, with no reconnect. Unknown or unobserved
        demotes nothing. Demotion never re-keys a group — the cadence
        clock and the pending-request dedupe keep following the group's
        canonical key; only the WIRE cadence (the clock value, never
        faster than the undemoted one) and the queued request's TTL
        change (PR #3643 findings 1–2; see
        :meth:`_demote_queue_envelopes`).
        """

        # MOR-1531: remember the caller's tx_active so
        # dispatchable_requests() gates RECONCILIATION requests for tx_only
        # fields on the same value, without a second source of truth. The
        # assignment is unconditional and precedes the dedup below, so a
        # second writer with a different value wins -- see
        # note_tx_active()'s docstring.
        self._tx_active = tx_active
        # MOR-3630: and the availability, for the same reason.
        self._availability = availability
        # MOR-2599: the demotion map for THIS computation (and the
        # ``record_acquisition_result`` that answers its requests): demote
        # the CADENCE of the non-selected receiver's class-derived groups
        # and the TTL of the queued request, never the group's key. The
        # request key groups by (scope, family, receiver, slot, method,
        # policy); two classes sharing one (scope, family, receiver, slot)
        # can resolve to the same demoted policy — a re-keyed demoted
        # group would collide with a DIFFERENT class's group (measured on
        # PR #3643: CONTROL demoted to PANEL became key-identical with the
        # receiver's real PANEL group, so the demoted group was silently
        # never polled).
        self._demoted_queue_envelope = (
            self._demote_queue_envelopes(observed_active)
            if observed_active is not None
            else {}
        )
        # MOR-2599 flip hygiene: a group no longer demoted (the receiver
        # became selected, or active went unobserved) must not keep polling
        # on its old demoted clock — drop the clock entry whose cadence
        # exceeds the undemoted base, so due-ness re-computes at the class
        # cadence on this very computation.
        if observed_active is not None:
            for key, state in tuple(self._cadence_by_key.items()):
                if state is None:
                    continue
                base = self._fitted_cadence_seconds(
                    key, key.policy.cadence_seconds or 0.0
                )
                if (
                    key not in self._demoted_queue_envelope
                    and state.current_cadence_seconds > base + 1e-9
                ):
                    del self._cadence_by_key[key]
        timestamp = self._clock.now() if now is None else now
        due = self._due_poll_groups(
            timestamp, tx_active=tx_active, availability=availability
        )
        queued: list[AcquisitionRequest] = []
        for key, grouped_paths in due:
            policy = key.policy
            assert policy.cadence_seconds is not None
            demoted = self._demoted_queue_envelope.get(key)
            if demoted is not None:
                # Demoted path: the queue envelope carries the demoted
                # class's TTL; the poll gap comes from the demoted cadence
                # clock (see _fitted_cadence_seconds).
                max_age = demoted[1]
            else:
                max_age = (
                    policy.freshness_ttl_seconds
                    if policy.freshness_ttl_seconds is not None
                    else policy.cadence_seconds
                )
            if self._external_cat_paused and self._must_defer_for_external_cat(
                grouped_paths
            ):
                self._defer(
                    key,
                    _PendingEnsureFresh(
                        paths=grouped_paths,
                        max_age=max_age,
                        priority=AcquisitionPriority.BACKGROUND,
                        reason="policy-cadence",
                        reasons=("policy-cadence",),
                        timeout=None,
                        requested_at_monotonic=timestamp,
                        deadline_monotonic=timestamp + max_age,
                        external_cat_owner=self._external_cat_owner,
                    ),
                )
                continue
            queued.extend(
                self._queue_grouped(
                    groups=((key, grouped_paths),),
                    max_age=max_age,
                    priority=AcquisitionPriority.BACKGROUND,
                    reason="policy-cadence",
                    timeout=None,
                    requested_at=timestamp,
                    external_cat_owner=self._external_cat_owner,
                )
            )
        return tuple(queued)

    def prime_unobserved(
        self,
        observed_paths: Iterable[FieldPath],
        *,
        reason: str = "prime-unobserved",
        limit: int = _PRIME_UNOBSERVED_BURST_LIMIT,
        availability: Mapping[FieldPath, bool | None] = _NO_RESOLVED_AVAILABILITY,
    ) -> tuple[AcquisitionRequest, ...]:
        """Queue BACKGROUND reads for never-observed fields with a policy.

        ``StateStore.mark_stale_due`` only decays fields already present in
        the store (MOR-432 keeps decay externally driven, but it still can't
        decay what was never entered), and :meth:`due_requests` only cadence-
        polls capabilities flagged ``polling=True``. A field carrying an
        explicit :attr:`RadioAcquisitionProfile.field_policies` override that
        is neither polled nor ever observed would otherwise stay ``UNKNOWN``
        forever — no reconciliation hint is ever generated for it (MOR-1490).

        The caller (:class:`StateFreshnessService`) re-derives the never-
        observed set at a bounded, adaptive interval (see
        :data:`StateFreshnessService.PRIME_ADAPTIVE_INTERVAL_SECONDS` and
        :data:`StateFreshnessService.PRIME_REDERIVE_INTERVAL_SECONDS`)
        rather than once per connect epoch — a dropped/unanswered prime must
        not leave a field ``UNKNOWN`` for the life of the connection
        (MOR-1490 review R2, Finding 1). Every call runs at
        :data:`AcquisitionPriority.BACKGROUND` so priming never competes with
        fast meters/PTT. Unsupported/hookless paths fall out through the
        normal :meth:`ensure_fresh` availability gate, and an unanswered
        prime is dropped by the existing :meth:`record_acquisition_failure`
        accounting — no bespoke retry loop. In production the very first
        prime typically runs while the store is still near-empty (the
        backend's initial fetch is still in flight), so most policy fields
        prime on every start — that is expected and self-extinguishing: the
        moment a field lands its first observation it drops out of both the
        ``observed_paths`` gate here and the ``field_policies`` sweep never
        matters again for it.

        **Cadence-owned paths are skipped entirely**, not just deduped
        against an in-flight request (MOR-1490 review R3): a
        ``field_policies`` override doesn't imply the field is
        *unpolled*. Priming one that is polled anyway
        queues a request under the exact same
        ``_AcquisitionRequestKey`` that :meth:`due_requests`'s
        ``_due_poll_groups`` groups by, and that method skips a whole
        cadence *group* — not just the one path — the instant its key is
        already present in the pending-request table. Concretely: priming
        one of the four gain fields sharing one cadence key silently starved
        the group's ordinary t0 poll for the other three (measured live on
        IC-7300: ``anti_vox_gain``'s first observation moved from t=0 to
        t=+15s). A path whose capability is pollable and whose resolved
        policy carries a ``cadence_seconds`` is therefore left to
        :meth:`due_requests` entirely; this method never touches it,
        regardless of whether it happens to also carry a ``field_policies``
        entry. On the shipped IC-7300 profile ``prime_unobserved`` actively
        primes that profile's remaining non-polling ``command_response``
        field-policy membership — the menu settings (VOX/MON toggles and VOX
        delay, filter select/DATA mode/filter shape, AGC time constant,
        RIT/XIT enables, CW keyer setpoints, twin-peak filter, tone/TSQL
        frequency). The panel knobs that were also in this group until
        MOR-2425 are cadence-polled now, so this method skips them.

        **Conditionally absent paths are skipped while contradicted**
        (MOR-3630): ``availability`` carries what
        :func:`resolve_available_when` made of each conditional field's
        declared ``available_when`` clauses against the caller's current
        snapshot — the same map :meth:`due_requests` takes. A path it maps
        to ``False`` is not queued and consumes no burst budget, exactly
        like the cadence-owned skip above, so a prime re-derived after the
        freshness tick discarded the field (e.g. the IC-705 filter-shape
        read once MAIN leaves USB for FM) sends nothing while the clause
        set stays contradicted. A ``None`` resolution (a clause source
        nobody has observed) and any path absent from the map keep their
        previous membership — unknown counts as available, the MOR-2748
        rule. The skip is state-dependent, not a change of responsibility:
        the contradicted path stays unobserved, so the adaptive re-prime
        cadence keeps re-deriving and the read goes out again the first
        pass the clause set holds.

        Two further guards keep one call from flooding the transport:

        - **Already-pending skip**: a (non-cadence-owned) path with an
          outstanding, unanswered request from a previous prime call is
          skipped — re-submitting it would just coalesce into the same
          request without sending an additional frame, so it doesn't need to
          consume this call's budget. Because it doesn't consume budget,
          the very next call to this method reaches paths a prior call left
          short of the burst cap below — reaching them only requires this
          method to be invoked again, not for the earlier paths to have
          been *answered*. In production, "invoked again" is gated by
          :data:`StateFreshnessService.PRIME_ADAPTIVE_INTERVAL_SECONDS`
          (~5s, while any policy field remains unobserved) or, once the
          never-observed set has emptied,
          :data:`StateFreshnessService.PRIME_REDERIVE_INTERVAL_SECONDS`
          (~30s) — so that interval, not the leading paths' resolution, is
          the practical bound on how long a capped-out straggler waits.
        - **Burst cap** (``limit``, default
          :data:`_PRIME_UNOBSERVED_BURST_LIMIT`): at most ``limit`` *new*
          paths are queued per call, so a profile with many non-polling
          policy fields can't emit a burst of CI-V frames in one drain cycle
          (MOR-1490 review R2, Finding 4). Fields are visited starting from
          ``_prime_cursor`` — a round-robin offset into ``field_policies``
          (profile-declaration order) that this method advances past
          whatever it scanned, wrapping at the end of the mapping (MOR-1501,
          A1 from #2415 review) — rather than always restarting the scan at
          index 0. A fixed scan-from-zero would let five or more
          *permanently* unanswerable non-polling fields ahead of a reachable
          one in declaration order starve that reachable one indefinitely:
          each call would re-queue the same unanswerable leaders (freed back
          to "not observed, not pending" the moment their request fails —
          see :meth:`record_acquisition_failure`) and never reach past them.
          Rotating the start point instead guarantees every field gets
          scanned at least once every ``ceil(len(field_policies) / limit)``
          calls regardless of how many leaders ahead of it are stuck.

        The returned tuple has at most one entry per distinct
        :class:`AcquisitionRequest` id — multiple primed paths that coalesce
        into the same request (identical scope/family/receiver/slot/
        acquisition-method/policy) are represented once, carrying the
        merged ``paths`` (MOR-1490 review R2, Finding 3).
        """

        observed = frozenset(observed_paths)
        pending = frozenset(
            path for request in self._requests_by_key.values() for path in request.paths
        )
        items = tuple(self._profile.field_policies.items())
        total = len(items)
        queued_by_id: dict[str, AcquisitionRequest] = {}
        queued_path_count = 0
        cursor = self._prime_cursor % total if total else 0
        visited = 0
        for offset in range(total):
            if queued_path_count >= limit:
                break
            visited = offset + 1
            path, policy = items[(cursor + offset) % total]
            if path in observed or path in pending:
                continue
            if (
                self._profile.capability_for(path).can_poll
                and policy.cadence_seconds is not None
            ):
                # due_requests() already owns this path via its cadence
                # group; priming it here would collide with that group's
                # request key and starve due_requests()'s t0 poll for every
                # other path sharing the group (MOR-1490 review R3).
                continue
            if availability.get(path) is False:
                # MOR-3630: the caller's snapshot contradicts this path's
                # declared available_when clauses (e.g. an FM-NAKed read
                # while the mode reads FM). Queue nothing and consume no
                # burst budget; the path stays unobserved, so the next
                # re-derivation re-primes it the moment the clause set
                # holds again. None/absent keeps the path (MOR-2748).
                continue
            max_age = policy.freshness_ttl_seconds
            if max_age is None or max_age <= 0:
                max_age = policy.cadence_seconds
            if max_age is None or max_age <= 0:
                max_age = _MIN_RECONCILIATION_MAX_AGE
            result = self.ensure_fresh(
                (path,),
                max_age=max_age,
                priority=AcquisitionPriority.BACKGROUND,
                reason=reason,
            )
            if result.request is None:
                continue
            queued_path_count += 1
            queued_by_id[result.request.id] = result.request
        if total:
            self._prime_cursor = (cursor + visited) % total
        return tuple(queued_by_id.values())

    def has_unobserved_policy_fields(
        self,
        observed_paths: Iterable[FieldPath],
    ) -> bool:
        """Return True if any explicit ``field_policies`` path is unobserved.

        Shares :meth:`prime_unobserved`'s eligibility rules for *which*
        fields it is responsible for (excludes cadence/poll-owned paths,
        which are :meth:`due_requests`'s concern) but, unlike
        ``prime_unobserved``, does NOT exclude already-pending paths: a path
        with an outstanding, unanswered prime read is still unobserved, and
        :class:`StateFreshnessService` uses this to decide whether to keep
        re-deriving the prime sweep on its fast cadence or back off once the
        never-observed set has genuinely emptied (MOR-1501).
        """

        observed = frozenset(observed_paths)
        for path, policy in self._profile.field_policies.items():
            if path in observed:
                continue
            if (
                self._profile.capability_for(path).can_poll
                and policy.cadence_seconds is not None
            ):
                continue
            return True
        return False

    def record_declared_read_failure(
        self, defect: DeclaredCommandDefect, *, reason: DeclaredReadFailure, now: float
    ) -> None:
        """Retain critical failures for startup and back off optional reads."""

        # MOR-4972: the typed abort code comes from the producer's typed
        # ``reason``, never from the message text. Backfill it when the
        # producer did not stamp the defect itself.
        if defect.reason_code is None:
            defect.reason_code = _DECLARED_FAILURE_REASON_CODES[reason]
        critical = tuple(path for path in defect.paths if startup_critical_path(path))
        optional = tuple(path for path in defect.paths if path not in critical)
        if critical:
            if optional:
                self.record_startup_defect(
                    DeclaredCommandDefect(
                        label=defect.label,
                        paths=critical,
                        command=defect.command,
                        frame=defect.frame,
                        detail=defect.detail,
                        reason_code=defect.reason_code,
                        critical_read=defect.critical_read,
                    )
                )
            else:
                self.record_startup_defect(defect)
        if reason == "timeout":
            self.record_read_timeout(optional, now=now)
        else:
            self.record_read_refusal(
                optional, now=now, failure=defect, malformed=reason == "malformed"
            )

    def record_startup_defect(self, defect: DeclaredCommandDefect) -> None:
        """Keep the first declared-command defect a backend reports.

        The first is kept and logged at ERROR; later ones are dropped
        silently, because the read that produced this one repeats every poll
        cycle. Pinned by ``tests/test_acquisition_scheduler.py::
        test_record_startup_defect_keeps_and_logs_the_first_only``.
        """

        if (
            self._startup_read_retry is not None
            and defect.reason_code is StartupAbortReason.DECLARED_READ_TIMEOUT
            and defect.critical_read is None
            and bool(defect.paths)
            and all(startup_critical_path(path) for path in defect.paths)
        ):
            # Lane adapters report the third timeout and every timeout after it.
            # The shared readiness gate owns the extra budget, including its cap.
            for path in defect.paths:
                self._startup_read_failures[path] = defect
                self._startup_read_timeouts[path] = (
                    self._startup_read_timeouts.get(
                        path, self._startup_read_budget[0] - 1
                    )
                    + 1
                )
                self._startup_read_sends[path] = max(
                    self._startup_read_sends.get(path, 0),
                    self._startup_read_timeouts[path] - self._startup_read_budget[1],
                )
            return
        if self._startup_defect is not None:
            return
        self._startup_defect = defect
        logger.error("acquisition: declared read defect — %s", defect)

    def begin_startup_read_retry(self, *, initial_budget: int, initial: int) -> None:
        """Let the readiness gate extend unanswered reads at existing cadence."""
        self._startup_read_retry = {}
        self._startup_read_retry_deadline = None
        self._startup_read_budget = (initial_budget, initial)
        self._startup_read_sends.clear()
        self._startup_read_timeouts.clear()
        self._startup_read_failures.clear()
        defect = self._startup_defect
        if (
            defect is not None
            and defect.reason_code is StartupAbortReason.DECLARED_READ_TIMEOUT
        ):
            self._startup_defect = None
            self.record_startup_defect(defect)

    def end_startup_read_retry(self) -> None:
        self._startup_read_retry = None
        self._startup_read_retry_deadline = None
        self._startup_read_sends.clear()
        self._startup_read_timeouts.clear()
        self._startup_read_failures.clear()

    def startup_read_failure(self, path: FieldPath) -> DeclaredCommandDefect | None:
        return self._startup_read_failures.get(path)

    def record_declared_read_dispatch(self, paths: Iterable[FieldPath]) -> None:
        if self._startup_read_retry is not None:
            for path in paths:
                if startup_critical_path(path):
                    self._startup_read_sends[path] = (
                        self._startup_read_sends.get(path, 0) + 1
                    )

    def startup_read_total_attempts(self, path: FieldPath, *, failed: int) -> int:
        """Include a dispatched read still in flight when the time cap wins."""
        return max(
            failed, self._startup_read_sends.get(path, 0) + self._startup_read_budget[1]
        )

    def startup_read_failed_attempts(self, path: FieldPath, *, initial: int) -> int:
        return max(
            initial + self.consecutive_request_timeouts(path),
            self._startup_read_timeouts.get(path, 0),
        )

    def startup_read_retry_exhausted(
        self, path: FieldPath, *, attempts: int, initial_budget: int, now: float
    ) -> bool:
        """Bound existing re-primes by two extra reads and ten extra seconds."""
        retries = self._startup_read_retry
        assert retries is not None
        if path in retries and now >= retries[path]:
            return True
        if attempts < initial_budget:
            return False
        if self._startup_read_retry_deadline is None:
            self._startup_read_retry_deadline = (
                now + STARTUP_CRITICAL_READ_EXTRA_SECONDS
            )
        deadline = retries.setdefault(path, self._startup_read_retry_deadline)
        return (
            attempts >= initial_budget + STARTUP_CRITICAL_READ_EXTRA_ATTEMPTS
            or now >= deadline
        )

    def startup_read_retry_pending(self, path: FieldPath) -> bool:
        return self._startup_read_retry is not None and path in self._startup_read_retry

    def startup_read_answered(self, path: FieldPath, *, observed_at: float) -> bool:
        failure = self.startup_read_failure(path)
        if (
            failure is not None
            and failure.reason_code is StartupAbortReason.DECLARED_READ_REFUSED
        ):
            return False
        retries = self._startup_read_retry
        if retries is None or path not in retries:
            self._startup_read_timeouts.pop(path, None)
            return True
        # Use reception time, not the gate's wake time: a timely answer counts
        # even if the gate wakes late; an answer at/after the dispatch cutoff
        # remains observed state but cannot satisfy startup (boundary tests).
        if observed_at >= retries[path]:
            return False
        del retries[path]
        self._startup_read_timeouts.pop(path, None)
        self._startup_read_failures.pop(path, None)
        return True

    def startup_read_retry_wait(
        self,
        *,
        now: float,
        gap: float,
        outstanding: Iterable[FieldPath] | None = None,
    ) -> float:
        deadlines = self._startup_read_retry
        if deadlines and outstanding is not None:
            blocking = frozenset(outstanding)
            for path in tuple(deadlines):
                if path not in blocking:
                    del deadlines[path]
        return min(gap, max(0.0, min(deadlines.values()) - now)) if deadlines else gap

    def _startup_read_withheld(
        self, path: FieldPath, *, now: float | None, request_id: str | None = None
    ) -> bool:
        retries = self._startup_read_retry
        if retries is None or path not in retries:
            return False
        # Keep a sent request visible to the drain until its answer window
        # closes. Hiding it here would discard its ledger instead of expiring it.
        if request_id is not None and path in self._dispatch_by_request_id.get(
            request_id, {}
        ):
            return False
        budget, initial = self._startup_read_budget
        return (now is not None and now >= retries[path]) or max(
            self._startup_read_sends.get(path, 0) + initial,
            self._startup_read_timeouts.get(path, 0),
        ) >= budget + STARTUP_CRITICAL_READ_EXTRA_ATTEMPTS

    @property
    def startup_defect(self) -> DeclaredCommandDefect | None:
        """Return the first recorded defect, or ``None`` if there is none."""

        return self._startup_defect

    def consecutive_request_timeouts(self, path: FieldPath) -> int:
        """Return the real answer-window timeouts still standing for *path*.

        MOR-2749: the startup gate reads this as the count of failed
        re-read attempts for a path the radio never answers — the same
        MOR-2614 consecutive-timeout accounting
        :meth:`record_acquisition_failure` keeps per request key, reset by
        any answer. A key matches the path when its scope, family,
        receiver and slot do; the acquisition method and policy of the key
        are not part of the match, so a provider that re-reads a path
        through more than one of them reports the worst of them.
        """

        return max(
            (
                count
                for key, count in self._consecutive_timeout_by_key.items()
                if key.scope == path.scope.value
                and key.family == path.family.value
                and key.receiver_id == path.receiver_id
                and key.slot == (None if path.slot is None else path.slot.value)
            ),
            default=0,
        )

    def unobserved_startup_paths(
        self,
        observed_paths: Iterable[FieldPath],
        *,
        availability: Mapping[FieldPath, bool | None] = _NO_RESOLVED_AVAILABILITY,
    ) -> tuple[FieldPath, ...]:
        """Return the declared paths the store has never seen, sorted by path.

        The domain is every pollable capability plus every explicit
        ``field_policies`` key, minus paths not required at startup, paths
        whose resolved policy carries ``tx_only``, and paths
        ``availability`` maps to ``False``.

        MOR-4058: a path the radio refused (:meth:`record_read_refusal`) is
        answered — unavailable on this radio as it is set up now — and leaves
        the set, unless it is safety-critical (``startup_critical_path``);
        the gate counts a critical path's refusals as failed reads instead
        (:meth:`consecutive_refusals`). MOR-3856: a path whose read got no
        answer within its declared window (:meth:`record_read_timeout`)
        leaves the set the same way — an optional read must not hold the
        initial-state gate forever — while a critical one keeps blocking
        and counts its failed attempts through
        :meth:`consecutive_request_timeouts`.

        ``availability`` carries what :func:`resolve_available_when` made of
        each conditional field's declared clauses. A path it omits is
        unconditional and keeps its membership. MOR-2803: ``None`` (a clause
        source nobody has observed yet) keeps the path outstanding the same
        way ``_due_poll_groups`` never skips a ``None`` resolution (MOR-2748)
        — unknown counts as available, so an unread clause source cannot
        silently drop a declared field from the startup gate.

        Unlike :meth:`has_unobserved_policy_fields`, this does not exclude
        cadence-owned paths: a path :meth:`due_requests` will poll is still
        unobserved until its first answer arrives.
        """

        observed = frozenset(observed_paths)
        profile = self._profile
        domain = set(profile.pollable_paths()) | set(profile.field_policies)
        return tuple(
            sorted(
                (
                    path
                    for path in domain
                    if path not in observed
                    and profile.capability_for(path).startup_required
                    and not profile.policy_for(path).tx_only
                    and availability.get(path, True) is not False
                    and (
                        path not in self._refused_paths
                        and path not in self._unanswered_paths
                        or startup_critical_path(path)
                    )
                ),
                key=str,
            )
        )

    def initial_acquisition_complete(
        self,
        observed_paths: Iterable[FieldPath],
    ) -> bool:
        """Return True when :meth:`unobserved_startup_paths` is empty."""

        return not self.unobserved_startup_paths(observed_paths)

    def record_acquisition_result(
        self,
        request: AcquisitionRequest,
        change_set: ChangeSet,
    ) -> None:
        """Update adaptive cadence state after a backend acquisition completes."""

        key = _request_key(
            request.paths[0],
            acquisition_method=request.acquisition_method,
            policy=request.policy,
        )
        existing = self._requests_by_key.get(key)
        matched_pending_request = False
        remaining_paths: tuple[FieldPath, ...] = ()
        if existing is not None and existing.id == request.id:
            matched_pending_request = True
            completed_paths = frozenset(request.paths)
            remaining_paths = tuple(
                path for path in existing.paths if path not in completed_paths
            )
            if remaining_paths:
                if remaining_paths != existing.paths:
                    self._requests_by_key[key] = self._replace_request_paths(
                        existing,
                        paths=remaining_paths,
                    )
            else:
                del self._requests_by_key[key]
                self._claims_by_request_id.pop(request.id, None)
                self._forget_dispatch(request.id)
        # Any completed acquisition breaks the key's consecutive-timeout run:
        # the next terminal timeout of this key expedites its retry again.
        self._consecutive_timeout_by_key.pop(key, None)

        declared_cadence = request.policy.cadence_seconds
        if declared_cadence is None:
            if matched_pending_request and not remaining_paths:
                self._pending_cadence_by_key.pop(key, None)
            return
        base_cadence = self._fitted_cadence_seconds(key, declared_cadence)

        requested_paths = frozenset(request.paths)
        semantic_changed = any(
            change.path in requested_paths for change in change_set.changes
        )
        pending_cadence = self._pending_cadence_by_key.get(key)
        completed_paths = requested_paths
        if pending_cadence is not None and pending_cadence.request_id == request.id:
            semantic_changed = semantic_changed or pending_cadence.semantic_changed
            completed_paths |= pending_cadence.completed_paths
        if matched_pending_request and remaining_paths:
            self._pending_cadence_by_key[key] = _PendingCadenceUpdate(
                request_id=request.id,
                semantic_changed=semantic_changed,
                completed_paths=completed_paths,
            )
            return

        if pending_cadence is not None and pending_cadence.request_id == request.id:
            del self._pending_cadence_by_key[key]

        # A client may acquire only one leaf of a shared poll group. That
        # answer must not postpone unread siblings. Full-group replies settle
        # individually, so include successful paths from earlier replies.
        poll_paths = self._poll_cadence_groups().get(key, ())
        # MOR-4058: a refused sibling is answered for the group's clock.
        if not completed_paths.issuperset(
            path for path in poll_paths if path not in self._refused_paths
        ):
            return

        previous = self._cadence_state_for(
            key,
            request.policy,
            now=change_set.timestamp_monotonic,
        )
        if semantic_changed or not request.policy.adaptive_decay.enabled:
            current_cadence = base_cadence
        else:
            current_cadence = (
                previous.current_cadence_seconds
                * request.policy.adaptive_decay.idle_multiplier
            )
            max_cadence = adaptive_cadence_limit(request.policy)
            if max_cadence is not None:
                current_cadence = min(current_cadence, max_cadence)
            # A field whose declared base cadence already exceeds the
            # freshness limit is slow by declaration, not by decay. Never
            # "speed it up" silently: keep the base cadence and let the
            # all-profile invariant name it for a profile edit.
            if current_cadence < base_cadence:
                current_cadence = base_cadence
        self._cadence_by_key[key] = _CadenceState(
            current_cadence_seconds=current_cadence,
            next_due_monotonic=change_set.timestamp_monotonic + current_cadence,
        )

    def declared_paths(self) -> frozenset[FieldPath]:
        """Every path this profile acquires: pollable ones and policy fields."""

        return frozenset(self._profile.pollable_paths()) | frozenset(
            self._profile.field_policies
        )

    def refused_paths(self) -> frozenset[FieldPath]:
        """Return the paths whose last read the radio refused (MOR-4058)."""

        return frozenset(self._refused_paths)

    def declared_read_refusals(self) -> dict[FieldPath, str]:
        """Return the active declared-read failures for the public field status."""
        return {
            path: refusal.message(path)
            for path, refusal in self._refused_paths.items()
            if refusal.failure is not None
        }

    def unanswered_paths(self) -> frozenset[FieldPath]:
        """Return the paths whose last read got no answer (MOR-3856)."""

        return frozenset(self._unanswered_paths)

    def end_refusals(self, paths: Iterable[FieldPath]) -> None:
        """The radio answered *paths*: their unavailability is over.

        Called for every accepted observation, whether or not a request
        was waiting for it (a direct getter's answer counts too). Clears
        both marks — the refusal (MOR-4058) and the unanswered window
        (MOR-3856).
        """

        paths = tuple(paths)
        # The gate credits retry answers by their observation timestamp;
        # a terminal startup refusal stays latched until the gate closes.
        paths = tuple(
            path
            for path in paths
            if not (
                (failure := self.startup_read_failure(path)) is not None
                and failure.reason_code is StartupAbortReason.DECLARED_READ_REFUSED
            )
        )
        marked = sorted(
            (
                path
                for path in paths
                if path in self._refused_paths or path in self._unanswered_paths
            ),
            key=str,
        )
        for path in marked:
            self._refused_paths.pop(path, None)
            self._unanswered_paths.pop(path, None)
        if marked:
            logger.info(
                "acquisition: %s answered again after a refusal or an "
                "unanswered window",
                ", ".join(str(path) for path in marked),
            )

    def consecutive_refusals(self, path: FieldPath) -> int:
        """Return how many reads of *path* the radio refused in a row."""

        refusal = self._refused_paths.get(path)
        return 0 if refusal is None else refusal.count

    def record_read_refusal(
        self,
        paths: Iterable[FieldPath],
        *,
        now: float,
        failure: DeclaredCommandDefect | None = None,
        malformed: bool = False,
    ) -> None:
        """The radio answered a read of *paths* with a refusal (MOR-4058).

        A refusal (CI-V ``FA``) is a terminal answer: whether a radio refuses
        a read can depend on its setup (no tuner attached), so it is recorded
        at runtime, not declared. The paths stop holding the startup gate
        (:meth:`unobserved_startup_paths`), a request in flight for them
        completes as ``acquisition_request_refused`` — never as an
        ``acquisition_request_timeout`` — and the cadence poll asks for them
        again only once per :meth:`_refusal_retry_seconds` (their policy's
        idle ceiling), whatever the cadence of the siblings in their poll
        group. An answer ends the refusal (:meth:`end_refusals`).
        """

        refused = frozenset(paths)
        if not refused:
            return
        newly = sorted(
            (path for path in refused if path not in self._refused_paths), key=str
        )
        for path in refused:
            self._refused_paths[path] = _ReadRefusal(
                count=self.consecutive_refusals(path) + 1,
                retry_at=now + self._refusal_retry_seconds(path),
                failure=failure,
                malformed=malformed,
            )
            if failure is not None and path not in self._reported_read_failures:
                self._reported_read_failures.add(path)
                logger.warning(
                    "acquisition: %s (%s, command %r, frame %r)",
                    self._refused_paths[path].message(path),
                    path,
                    failure.command,
                    failure.frame,
                )
            if (
                self._startup_read_retry is not None
                and startup_critical_path(path)
                and (
                    self.startup_read_retry_pending(path)
                    or self.consecutive_refusals(path) >= self._startup_read_budget[0]
                    or self.startup_read_failed_attempts(
                        path, initial=self._startup_read_budget[1]
                    )
                    >= self._startup_read_budget[0]
                )
            ):
                self._startup_read_failures[path] = failure or DeclaredCommandDefect(
                    label="startup gate",
                    paths=(path,),
                    command="",
                    frame="",
                    detail="safety-critical read refused after unanswered reads",
                    reason_code=StartupAbortReason.DECLARED_READ_REFUSED,
                )
        if newly and failure is None:
            logger.info(
                "acquisition: the radio refused the read of %s; "
                "treating it as answered (unavailable) until it answers",
                ", ".join(str(path) for path in newly),
            )
        for request in self.pending_requests():
            matched = tuple(path for path in request.paths if path in refused)
            if not matched:
                continue
            subset = replace(request, paths=matched)
            if self.may_credit(subset, observation_timestamp=now):
                self.record_acquisition_failure(
                    subset,
                    reason=_REFUSED,
                    failed_paths=matched,
                    now=now,
                    link_healthy=False,
                )

    def record_read_timeout(
        self,
        paths: Iterable[FieldPath],
        *,
        now: float,
    ) -> None:
        """A read of *paths* got no answer within its window (MOR-3856).

        The unanswered twin of :meth:`record_read_refusal`. Whether a
        radio answers a declared read at all can depend on its mode or
        setup (FTX-1 ``NA;`` in C4FM), exactly like a refusal, so the
        lapse is recorded at runtime, not declared. The paths stop
        holding the startup gate (:meth:`unobserved_startup_paths`)
        unless they are safety-critical (``startup_critical_path`` —
        those keep blocking and count their failed attempts elsewhere),
        and an automatic ask waits out the same idle-ceiling retry a
        refusal gets; the cadence machinery keeps its MOR-2614 retry.
        An answer ends the mark (:meth:`end_refusals`).

        A drain seat whose request terminally timed out reaches this
        through :meth:`record_acquisition_failure` (which drops the
        request first); a lane-based backend without scheduler requests
        — the Yaesu CAT observation adapter — calls this directly.
        """

        unanswered = frozenset(paths)
        if not unanswered:
            return
        newly = sorted(
            (path for path in unanswered if path not in self._unanswered_paths),
            key=str,
        )
        for path in unanswered:
            self._unanswered_paths[path] = _ReadRefusal(
                count=self._consecutive_unanswered(path) + 1,
                retry_at=now + self._refusal_retry_seconds(path),
            )
        if newly:
            logger.info(
                "acquisition: the radio did not answer the read of %s "
                "within its window; treating it as unavailable until it "
                "answers",
                ", ".join(str(path) for path in newly),
            )
        for request in self.pending_requests():
            matched = tuple(path for path in request.paths if path in unanswered)
            if not matched:
                continue
            subset = replace(request, paths=matched)
            if self.may_credit(subset, observation_timestamp=now):
                self.record_acquisition_failure(
                    subset,
                    reason=_UNANSWERED,
                    failed_paths=matched,
                    now=now,
                    link_healthy=False,
                )

    def _consecutive_unanswered(self, path: FieldPath) -> int:
        unanswered = self._unanswered_paths.get(path)
        return 0 if unanswered is None else unanswered.count

    def _refusal_retry_seconds(self, path: FieldPath) -> float:
        """How long a refused path waits before its next read (MOR-4058).

        The policy's idle ceiling (:func:`adaptive_cadence_limit`): the
        slowest cadence the policy allows a field that never changes, which
        is what a refused field looks like. Its own cadence when it declares
        no ceiling.
        """

        policy = self._profile.policy_for(path)
        ceiling = adaptive_cadence_limit(policy)
        if ceiling is not None:
            return ceiling
        return policy.cadence_seconds or 0.0

    def _refusal_withheld(self, path: FieldPath, now: float) -> bool:
        refusal = self._refused_paths.get(path)
        return refusal is not None and refusal.retry_at > now

    def declared_read_deferred(
        self, paths: tuple[FieldPath, ...], *, now: float
    ) -> bool:
        """Defer a lane read if all its outputs are inside their retry window."""

        return bool(paths) and all(
            self._refusal_withheld(path, now)
            or self._startup_read_withheld(path, now=now)
            for path in paths
        )

    def _unavailable_withheld(
        self, path: FieldPath, now: float, *, request_id: str | None = None
    ) -> bool:
        """Whether an automatic ask of *path* waits (MOR-4058/MOR-3856).

        True while either unavailability mark — a refusal (NAK) or a read
        that got no answer within its declared window — has its retry
        delay still running. Cadence polling is NOT gated here: a
        terminal timeout keeps its MOR-2614 cadence retry.
        """

        return (
            self._refusal_withheld(path, now)
            or self._unanswered_withheld(path, now)
            or self._startup_read_withheld(
                path,
                now=now if request_id is not None else None,
                request_id=request_id,
            )
        )

    def _unanswered_withheld(self, path: FieldPath, now: float) -> bool:
        unanswered = self._unanswered_paths.get(path)
        return unanswered is not None and unanswered.retry_at > now

    def record_acquisition_failure(
        self,
        request: AcquisitionRequest,
        *,
        reason: str,
        failed_paths: Iterable[FieldPath] | None = None,
        now: float | None = None,
        link_healthy: bool = True,
    ) -> None:
        """Complete failed paths and advance cadence to avoid immediate resend.

        ``link_healthy`` gates the false-timeout path (MOR-874): an
        ``acquisition_request_timeout`` reported while the underlying transport
        is healthy (sub-second round-trips, no recovery in progress) is not a
        real backend failure — the radio answered, the deadline simply fired
        first under load. Such an event must NOT count as a failure, must NOT
        drop the request from the pending queue, and must NOT advance cadence
        (which is what later decays ``freq_mode``/``tx_state``/``slow_state`` to
        the TTL-bounded backoff ceiling). The caller leaves the request in flight so
        the returning observation can still credit it.

        MOR-2614: the FIRST consecutive terminal ``acquisition_request_timeout``
        of a key keeps the interrupted cadence clock, so the lost answer's
        retry goes out on the next drain pass instead of one cadence later
        (which would cost deadline + grace + cadence — longer than fast
        TTLs). Every other failure reason, and every later consecutive
        timeout of the same key, re-arm ``next_due`` one cadence out, so a
        deterministically failing query is never re-dispatched on every
        drain pass. Any success resets the key's consecutive count.
        """

        failure_reason = reason or "acquisition_failed"
        if failure_reason == "acquisition_request_timeout" and link_healthy:
            return

        requested_paths = frozenset(request.paths)
        failed = requested_paths if failed_paths is None else frozenset(failed_paths)
        failed = failed.intersection(requested_paths)
        if not failed:
            return

        if (
            self._startup_read_retry is not None
            and failure_reason == "acquisition_request_timeout"
        ):
            # A sibling's answer resets the request-group counter. Startup
            # retries must still count this path's real, terminal timeouts.
            for path in failed:
                if startup_critical_path(path):
                    self._startup_read_timeouts[path] = (
                        self._startup_read_timeouts.get(
                            path, self._startup_read_budget[1]
                        )
                        + 1
                    )

        self._failed_request_count += 1
        self._failure_count_by_reason[failure_reason] = (
            self._failure_count_by_reason.get(failure_reason, 0) + 1
        )

        key = _request_key(
            request.paths[0],
            acquisition_method=request.acquisition_method,
            policy=request.policy,
        )
        existing = self._requests_by_key.get(key)
        if existing is not None and existing.id == request.id:
            remaining_paths = tuple(
                path for path in existing.paths if path not in failed
            )
            if remaining_paths:
                self._requests_by_key[key] = self._replace_request_paths(
                    existing,
                    paths=remaining_paths,
                )
            else:
                del self._requests_by_key[key]
                self._claims_by_request_id.pop(request.id, None)
                self._forget_dispatch(request.id)
                self._pending_cadence_by_key.pop(key, None)

        # MOR-3856 is deliberately NOT wired here: a drain seat's terminal
        # timeout keeps its seat-specific gate behaviour (the web gate's
        # MOR-2749/MOR-4456 non-critical deadline serves the path unknown
        # after 10 s and leaves it in the startup set). The unanswered
        # window is recorded by the backend that owns the window — the
        # Yaesu CAT observation adapter, where no such deadline existed.

        if request.policy.cadence_seconds is None:
            return
        timestamp = self._clock.now() if now is None else now
        previous = self._cadence_state_for(key, request.policy, now=timestamp)
        if failure_reason == "acquisition_request_timeout":
            consecutive = self._consecutive_timeout_by_key.get(key, 0) + 1
            self._consecutive_timeout_by_key[key] = consecutive
        else:
            consecutive = 0
            self._consecutive_timeout_by_key.pop(key, None)
        if consecutive == 1:
            next_due = previous.next_due_monotonic
            if next_due < timestamp:
                next_due = timestamp
        else:
            next_due = timestamp + previous.current_cadence_seconds
        self._cadence_by_key[key] = _CadenceState(
            current_cadence_seconds=previous.current_cadence_seconds,
            next_due_monotonic=next_due,
        )

    def diagnostics(self) -> dict[str, Any]:
        """Return a JSON-safe scheduler projection for diagnostics surfaces."""

        dispatchable_count = len(self.dispatchable_requests())
        now = self._clock.now()
        cadence_by_path: dict[str, dict[str, Any]] = {}
        cadence_by_group: dict[str, dict[str, Any]] = {}
        for key, paths in self._poll_cadence_groups().items():
            policy = key.policy
            if policy.cadence_seconds is None:
                continue
            state = self._cadence_state_for(key, policy, now=now)
            group_key = _diagnostic_group_key(key)
            base_cadence = self._fitted_cadence_seconds(key, policy.cadence_seconds)
            payload = {
                "paths": [str(path) for path in paths],
                "baseCadenceSeconds": base_cadence,
                "currentCadenceSeconds": state.current_cadence_seconds,
                "nextDueMonotonic": state.next_due_monotonic,
            }
            cadence_by_group[group_key] = payload
            for path in paths:
                cadence_by_path[str(path)] = {
                    "group": group_key,
                    "baseCadenceSeconds": base_cadence,
                    "currentCadenceSeconds": state.current_cadence_seconds,
                    "nextDueMonotonic": state.next_due_monotonic,
                }

        return {
            "queuedRequestCount": len(self._requests_by_key),
            "claimedRequestCount": len(self._claims_by_request_id),
            # MOR-1533 (3): the subset of queuedRequestCount currently
            # withheld by the MOR-1531 tx_only/tx_active gate -- see
            # dispatchable_requests() -- distinguished from "backlog".
            "withheldRequestCount": len(self._requests_by_key) - dispatchable_count,
            "deferredRequestCount": len(self._deferred),
            "failedRequestCount": self._failed_request_count,
            "failureCountByReason": dict(self._failure_count_by_reason),
            "readRefusals": {
                str(path): mark.diagnostic(path)
                for path, mark in self._refused_paths.items()
            },
            "cadenceByPath": cadence_by_path,
            "cadenceByGroup": cadence_by_group,
            "requestPressureByPriorityFamily": self._request_pressure(),
        }

    def pause_external_cat(
        self,
        *,
        owner: str | None = None,
        reason: str = "",
    ) -> None:
        """Pause conflicting polling while an external CAT owner has control."""

        self._external_cat_paused = True
        self._external_cat_owner = owner
        self._external_cat_reason = reason
        for key, request in tuple(self._requests_by_key.items()):
            if not self._must_defer_for_external_cat(request.paths):
                continue
            del self._requests_by_key[key]
            self._claims_by_request_id.pop(request.id, None)
            self._forget_dispatch(request.id)
            self._defer(
                key,
                _PendingEnsureFresh(
                    paths=request.paths,
                    max_age=request.max_age,
                    priority=request.priority,
                    reason=request.reason,
                    reasons=request.reasons,
                    timeout=request.timeout,
                    requested_at_monotonic=request.requested_at_monotonic,
                    deadline_monotonic=request.deadline_monotonic,
                    external_cat_owner=owner,
                ),
            )

    def resume_external_cat(self) -> tuple[AcquisitionRequest, ...]:
        """Resume acquisition and queue any deferred freshness requests."""

        owner = self._external_cat_owner
        self._external_cat_paused = False
        self._external_cat_owner = None
        self._external_cat_reason = ""
        deferred = tuple(
            sorted(
                self._deferred.values(),
                key=lambda item: (
                    -_PRIORITY_RANK[item.priority],
                    item.requested_at_monotonic,
                    ",".join(str(path) for path in item.paths),
                ),
            )
        )
        self._deferred.clear()
        queued: list[AcquisitionRequest] = []
        for item in deferred:
            queued.extend(
                self._queue(
                    paths=item.paths,
                    max_age=item.max_age,
                    priority=item.priority,
                    reason=item.reason,
                    reasons=item.reasons,
                    timeout=item.timeout,
                    requested_at=item.requested_at_monotonic,
                    external_cat_owner=item.external_cat_owner or owner,
                    deadline_monotonic=item.deadline_monotonic,
                )
            )
        return tuple(queued)

    def _queue(
        self,
        *,
        paths: tuple[FieldPath, ...],
        max_age: float,
        priority: AcquisitionPriority,
        reason: str,
        timeout: float | None,
        requested_at: float,
        external_cat_owner: str | None,
        reasons: tuple[str, ...] | None = None,
        deadline_monotonic: float | None = None,
        require_fresh_dispatch: bool = False,
    ) -> tuple[AcquisitionRequest, ...]:
        request_reasons = (reason,) if reasons is None else reasons
        request_deadline = (
            requested_at + max_age if deadline_monotonic is None else deadline_monotonic
        )
        return self._queue_grouped(
            groups=self._request_groups(paths),
            max_age=max_age,
            priority=priority,
            reason=reason,
            timeout=timeout,
            requested_at=requested_at,
            external_cat_owner=external_cat_owner,
            reasons=request_reasons,
            deadline_monotonic=request_deadline,
            require_fresh_dispatch=require_fresh_dispatch,
        )

    def _queue_grouped(
        self,
        *,
        groups: tuple[tuple[_AcquisitionRequestKey, tuple[FieldPath, ...]], ...],
        max_age: float,
        priority: AcquisitionPriority,
        reason: str,
        timeout: float | None,
        requested_at: float,
        external_cat_owner: str | None,
        reasons: tuple[str, ...] | None = None,
        deadline_monotonic: float | None = None,
        require_fresh_dispatch: bool = False,
    ) -> tuple[AcquisitionRequest, ...]:
        request_reasons = (reason,) if reasons is None else reasons
        request_deadline = (
            requested_at + max_age if deadline_monotonic is None else deadline_monotonic
        )
        queued: list[AcquisitionRequest] = []
        for key, grouped_paths in groups:
            existing = self._requests_by_key.get(key)
            if existing is not None:
                request = self._coalesce(
                    existing,
                    paths=grouped_paths,
                    max_age=max_age,
                    priority=priority,
                    reason=reason,
                    reasons=request_reasons,
                    timeout=timeout,
                    requested_at=requested_at,
                    deadline_monotonic=request_deadline,
                )
                if require_fresh_dispatch and (
                    self._dispatch_covers(
                        existing.id,
                        grouped_paths,
                    )
                    or self._in_execute(request_id=existing.id)
                ):
                    request = self._reissue(
                        request,
                        key=key,
                        previous_id=existing.id,
                    )
                self._requests_by_key[key] = request
                queued.append(request)
                continue

            request = self._new_request(
                paths=grouped_paths,
                max_age=max_age,
                priority=priority,
                reason=reason,
                timeout=timeout,
                requested_at=requested_at,
                external_cat_owner=external_cat_owner,
                acquisition_method=key.acquisition_method,
                policy=key.policy,
                reasons=request_reasons,
                deadline_monotonic=request_deadline,
            )
            self._requests_by_key[key] = request
            queued.append(request)
        return tuple(queued)

    def _due_poll_groups(
        self,
        now: float,
        *,
        tx_active: bool = False,
        availability: Mapping[FieldPath, bool | None] = _NO_RESOLVED_AVAILABILITY,
    ) -> tuple[tuple[_AcquisitionRequestKey, tuple[FieldPath, ...]], ...]:
        due: list[tuple[_AcquisitionRequestKey, FieldPath]] = []
        for key, paths in self._poll_cadence_groups().items():
            if key in self._requests_by_key or key in self._deferred:
                continue
            policy = key.policy
            if policy.cadence_seconds is None:
                continue
            if policy.rx_only and tx_active:
                continue
            if policy.tx_only and not tx_active:
                # MOR-1485: skip entirely rather than dedupe/defer — no query
                # sent, no cadence clock touched, so a group due since before
                # TX started fires on the very next tx_active=True call.
                continue
            if all(availability.get(path, True) is False for path in paths):
                # MOR-2748: every path in this group resolves absent — its
                # declared ``available_when`` clause set is contradicted by
                # an observed value. Like the tx_only gate above: no query
                # sent, no cadence clock touched, so the group fires on the
                # first computation whose resolution holds again. A ``None``
                # resolution or a path absent from the map never skips.
                continue
            # MOR-4058: a refused path joins its group's poll once per retry
            # interval, not on every cadence of the siblings that answer.
            asked = tuple(p for p in paths if not self._refusal_withheld(p, now))
            if not asked:
                continue
            state = self._cadence_state_for(key, policy, now=now)
            if state.next_due_monotonic <= now:
                due.extend((key, path) for path in asked)

        grouped: dict[_AcquisitionRequestKey, list[FieldPath]] = {}
        for key, path in due:
            grouped.setdefault(key, []).append(path)
        return tuple(
            (key, tuple(sorted(paths, key=str))) for key, paths in grouped.items()
        )

    def _demote_queue_envelopes(
        self,
        observed_active: str,
    ) -> dict[_AcquisitionRequestKey, tuple[float, float]]:
        """``key -> (demoted cadence, demoted TTL)`` for today's demoted groups.

        Only groups ``_poll_cadence_groups`` recorded as class-derived AND
        receiver-scoped on the non-selected receiver demote; explicit
        ``field_policies`` groups are untouched, and a profile that does not
        poll ``global.slow_state.active`` records nothing, so every other
        radio is byte-identical. The demoted cadence is the demoted class's
        nominal (or its fitted cadence under the same budget fit), never
        faster than the undemoted one; the TTL is the demoted class's, so
        the path never ages to stale between demoted polls. Group keys are
        NOT re-keyed — identity stays with the original group, so the
        pending-request dedupe and the cadence clock stay coherent across
        ticks (PR #3643 finding 1's root fix).
        """

        demoted_receiver: str | None = None
        match observed_active.strip().lower():
            case "main":
                demoted_receiver = "sub"
            case "sub":
                demoted_receiver = "main"
        envelopes: dict[_AcquisitionRequestKey, tuple[float, float]] = {}
        for key, paths in self._poll_cadence_groups().items():
            if (
                demoted_receiver is None
                or self._class_derived_group_receivers.get(key) != demoted_receiver
            ):
                continue
            klass = self._fitted_class_by_key.get(key)
            if klass is None:
                # No transport budget was fitted (the common seat shape):
                # the group's declared cadence IS its class's nominal.
                klass = acquisition_class_for_path(paths[0])
            target = demoted_acquisition_class(klass)
            if target is klass:
                # Already the slowest demotable class (e.g. a menu-scope
                # path): demotion is a no-op.
                continue
            assert key.policy.cadence_seconds is not None
            cadence: float = float(
                acquisition_policy_for_class(target).cadence_seconds or 0.0
            )
            if self._fits_without_demote is not None:
                cadence = self._fits_without_demote[
                    self._tx_active
                ].effective_cadence_seconds.get(target, cadence)
            cadence = max(
                cadence, self._fitted_cadence_seconds(key, key.policy.cadence_seconds)
            )
            ttl = acquisition_policy_for_class(target).freshness_ttl_seconds
            if ttl is None:
                # MOR-2615: a demoted path whose target class does not
                # expire by time (SETTING demotes to MENU) stamps None —
                # the store never ages it; the request keeps a finite
                # deadline from its demoted cadence so the drain can
                # still time out a lost answer.
                envelopes[key] = (cadence, cadence)
            else:
                envelopes[key] = (cadence, max(ttl, key.policy.cadence_seconds))
        return envelopes

    def _poll_cadence_groups(
        self,
    ) -> dict[_AcquisitionRequestKey, tuple[FieldPath, ...]]:
        grouped: dict[_AcquisitionRequestKey, list[FieldPath]] = {}
        for capability in self._profile.capabilities:
            if not capability.can_poll:
                continue
            policy = self._profile.policy_for(capability.path)
            if policy.cadence_seconds is None:
                continue
            key = _request_key(
                capability.path,
                acquisition_method="poll",
                policy=policy,
            )
            grouped.setdefault(key, []).append(capability.path)
        groups = {key: tuple(sorted(paths, key=str)) for key, paths in grouped.items()}
        # MOR-2599: remember each class-derived group's receiver so
        # _demote_queue_envelopes can find the non-selected receiver's groups
        # without recomputing which groups are class-derived. A group whose
        # paths span receivers (none today: receiver-scoped paths key on
        # receiver_id) keeps '' and is never demoted.
        for key, paths in groups.items():
            if any(path in self._profile.field_policies for path in paths):
                continue
            receivers = {path.receiver_id for path in paths}
            receiver = receivers.pop() if len(receivers) == 1 else None
            self._class_derived_group_receivers[key] = receiver or ""
        return groups

    def _cadence_state_for(
        self,
        key: _AcquisitionRequestKey,
        policy: AcquisitionPolicy,
        *,
        now: float,
    ) -> _CadenceState:
        existing = self._cadence_by_key.get(key)
        if existing is not None:
            return existing
        assert policy.cadence_seconds is not None
        state = _CadenceState(
            current_cadence_seconds=self._fitted_cadence_seconds(
                key, policy.cadence_seconds
            ),
            next_due_monotonic=now,
        )
        self._cadence_by_key[key] = state
        return state

    def _request_pressure(self) -> dict[str, int]:
        pressure: dict[str, int] = {}
        for request in self._requests_by_key.values():
            _add_pressure(
                pressure,
                priority=request.priority,
                family=request.paths[0].family.value,
            )
        for item in self._deferred.values():
            _add_pressure(
                pressure,
                priority=item.priority,
                family=item.paths[0].family.value,
            )
        return pressure

    def _request_groups(
        self,
        paths: tuple[FieldPath, ...],
    ) -> tuple[tuple[_AcquisitionRequestKey, tuple[FieldPath, ...]], ...]:
        grouped: dict[_AcquisitionRequestKey, list[FieldPath]] = {}
        for path in paths:
            capability = self._profile.capability_for(path)
            policy = self._profile.policy_for(path)
            key = _request_key(
                path,
                acquisition_method=_capability_method(capability, policy),
                policy=policy,
            )
            grouped.setdefault(key, []).append(path)
        return tuple(
            (key, tuple(sorted(group_paths, key=str)))
            for key, group_paths in grouped.items()
        )

    def _new_request(
        self,
        *,
        paths: tuple[FieldPath, ...],
        max_age: float,
        priority: AcquisitionPriority,
        reason: str,
        timeout: float | None,
        requested_at: float,
        external_cat_owner: str | None,
        acquisition_method: AcquisitionMethod,
        policy: AcquisitionPolicy,
        reasons: tuple[str, ...],
        deadline_monotonic: float,
    ) -> AcquisitionRequest:
        request_id = f"acq-{self._next_id}"
        self._next_id += 1
        return AcquisitionRequest(
            id=request_id,
            paths=paths,
            priority=priority,
            reason=reason,
            reasons=reasons,
            requested_at_monotonic=requested_at,
            deadline_monotonic=deadline_monotonic,
            max_age=max_age,
            timeout=timeout,
            provider=self._profile.provider,
            acquisition_method=acquisition_method,
            policy=policy,
            capability_ids=tuple(str(path) for path in paths),
            external_cat_paused=self._external_cat_paused,
            external_cat_owner=external_cat_owner,
            source_metadata={
                "provider": self._profile.provider,
                "capabilityId": ",".join(str(path) for path in paths),
            },
        )

    def _coalesce(
        self,
        existing: AcquisitionRequest,
        *,
        paths: tuple[FieldPath, ...],
        max_age: float,
        priority: AcquisitionPriority,
        reason: str,
        reasons: tuple[str, ...],
        timeout: float | None,
        requested_at: float,
        deadline_monotonic: float,
    ) -> AcquisitionRequest:
        priority_to_keep = (
            priority
            if _PRIORITY_RANK[priority] > _PRIORITY_RANK[existing.priority]
            else existing.priority
        )
        merged_reasons = existing.reasons
        for candidate in reasons:
            if candidate not in merged_reasons:
                merged_reasons = (*merged_reasons, candidate)
        deadline = min(existing.deadline_monotonic, deadline_monotonic)
        merged_paths = _merge_paths(existing.paths, paths)
        return replace(
            existing,
            paths=merged_paths,
            priority=priority_to_keep,
            max_age=min(existing.max_age, max_age),
            timeout=_min_optional_timeout(existing.timeout, timeout),
            deadline_monotonic=deadline,
            reasons=merged_reasons,
            capability_ids=tuple(str(path) for path in merged_paths),
            source_metadata={
                "provider": self._profile.provider,
                "capabilityId": ",".join(str(path) for path in merged_paths),
            },
        )

    def _replace_request_paths(
        self,
        request: AcquisitionRequest,
        *,
        paths: tuple[FieldPath, ...],
    ) -> AcquisitionRequest:
        return replace(
            request,
            paths=paths,
            capability_ids=tuple(str(path) for path in paths),
            source_metadata={
                "provider": self._profile.provider,
                "capabilityId": ",".join(str(path) for path in paths),
            },
        )

    def _defer(
        self,
        key: _AcquisitionRequestKey,
        item: _PendingEnsureFresh,
    ) -> None:
        existing = self._deferred.get(key)
        if existing is None:
            self._deferred[key] = item
            return
        priority = (
            item.priority
            if _PRIORITY_RANK[item.priority] > _PRIORITY_RANK[existing.priority]
            else existing.priority
        )
        max_age = min(existing.max_age, item.max_age)
        timeout = _min_optional_timeout(existing.timeout, item.timeout)
        reason = existing.reason if existing.reason == item.reason else item.reason
        reasons = existing.reasons
        for candidate in item.reasons:
            if candidate not in reasons:
                reasons = (*reasons, candidate)
        self._deferred[key] = _PendingEnsureFresh(
            paths=_merge_paths(existing.paths, item.paths),
            max_age=max_age,
            priority=priority,
            reason=reason,
            reasons=reasons,
            timeout=timeout,
            requested_at_monotonic=min(
                existing.requested_at_monotonic,
                item.requested_at_monotonic,
            ),
            deadline_monotonic=min(
                existing.deadline_monotonic,
                item.deadline_monotonic,
            ),
            external_cat_owner=item.external_cat_owner or existing.external_cat_owner,
        )

    def _availability_for(
        self,
        paths: Sequence[FieldPath],
    ) -> EnsureFreshResult | None:
        for path in paths:
            capability = self._profile.capability_for(path)
            if capability.availability in (
                FieldAvailability.UNSUPPORTED,
                FieldAvailability.UNKNOWN,
            ):
                return EnsureFreshResult(
                    status=AcquisitionStatus.UNAVAILABLE,
                    message=capability.diagnostic
                    or f"{path}: acquisition capability unavailable",
                )
            if not _has_acquisition_hook(capability):
                return EnsureFreshResult(
                    status=AcquisitionStatus.UNAVAILABLE,
                    message=f"{path}: no acquisition hook is declared",
                )
        return None

    def _must_defer_for_external_cat(self, paths: Sequence[FieldPath]) -> bool:
        for path in paths:
            behavior = self._profile.policy_for(path).external_cat_pause
            if behavior is ExternalCatPauseBehavior.CONTINUE:
                continue
            if behavior is ExternalCatPauseBehavior.COALESCE_METERS_ONLY:
                if all(candidate.family.value == "meters" for candidate in paths):
                    continue
            return True
        return False


class MeterObservationCoalescer:
    """Coalesce short-window meter observations before StateStore apply."""

    __slots__ = ("_coalesced_sample_count", "_dropped_sample_count", "_pending")

    def __init__(self) -> None:
        self._pending: list[_PendingMeterSample] = []
        self._dropped_sample_count = 0
        self._coalesced_sample_count = 0

    def record(
        self,
        observation: Observation,
        policy: MeterCoalescingPolicy,
    ) -> None:
        """Record one meter observation under its coalescing policy."""

        if observation.path.family.value != "meters":
            raise ValueError(f"{observation.path}: meter coalescing requires meters")

        self._pending.append(
            _PendingMeterSample(observation=observation, policy=policy)
        )
        if policy.max_samples is None:
            return
        overflow = len(self._pending) - policy.max_samples
        if overflow <= 0:
            return
        del self._pending[:overflow]
        self._dropped_sample_count += overflow

    def flush(self, store: StateStore) -> ChangeSet | None:
        """Apply latest pending sample per path and return one coalesced ChangeSet."""

        if not self._pending:
            return None

        samples = self._pending
        self._pending = []
        return self._flush_samples(store, samples=samples)

    def flush_due(self, store: StateStore, *, now: float) -> ChangeSet | None:
        """Flush paths whose latest pending sample has aged past its window."""

        latest_by_path: dict[FieldPath, _PendingMeterSample] = {}
        for sample in self._pending:
            latest_by_path[sample.observation.path] = sample

        due_paths: set[FieldPath] = set()
        for path, sample in latest_by_path.items():
            flush_at = (
                sample.observation.timestamp_monotonic + sample.policy.window_seconds
            )
            if flush_at <= now:
                due_paths.add(path)

        if not due_paths:
            return None

        due: list[_PendingMeterSample] = []
        pending: list[_PendingMeterSample] = []
        for sample in self._pending:
            if sample.observation.path in due_paths:
                due.append(sample)
            else:
                pending.append(sample)

        self._pending = pending
        return self._flush_samples(store, samples=due)

    def _flush_samples(
        self,
        store: StateStore,
        *,
        samples: Sequence[_PendingMeterSample],
    ) -> ChangeSet:
        latest_by_path: dict[FieldPath, Observation] = {}
        for sample in samples:
            latest_by_path[sample.observation.path] = sample.observation
        self._coalesced_sample_count += len(samples) - len(latest_by_path)

        changes: list[FieldChange] = []
        sources: list[SourceMetadata] = []
        observed_paths: list[FieldPath] = []
        freshness_paths: list[FieldPath] = []
        result: ChangeSet | None = None
        timestamp_monotonic = max(
            observation.timestamp_monotonic for observation in latest_by_path.values()
        )
        for observation in sorted(
            latest_by_path.values(),
            key=lambda item: str(item.path),
        ):
            result = store.apply(observation)
            changes.extend(result.changes)
            sources.extend(result.sources)
            observed_paths.extend(result.observed_paths)
            freshness_paths.extend(result.freshness_paths)

        assert result is not None
        return ChangeSet(
            revision=result.revision,
            freshness_revision=result.freshness_revision,
            observation_seq=result.observation_seq,
            changes=tuple(changes),
            timestamp_monotonic=timestamp_monotonic,
            sources=tuple(sources),
            coalesced=True,
            observed_paths=tuple(observed_paths),
            freshness_paths=tuple(freshness_paths),
        )

    def next_flush_monotonic(self) -> float | None:
        """Return the earliest monotonic time at which pending samples should flush."""

        if not self._pending:
            return None
        latest_by_path: dict[FieldPath, _PendingMeterSample] = {}
        for sample in self._pending:
            latest_by_path[sample.observation.path] = sample
        return float(
            min(
                sample.observation.timestamp_monotonic + sample.policy.window_seconds
                for sample in latest_by_path.values()
            )
        )

    def diagnostics(self) -> dict[str, Any]:
        """Return JSON-safe coalescing counters."""

        return {
            "pendingSampleCount": len(self._pending),
            "pendingPaths": [str(sample.observation.path) for sample in self._pending],
            "droppedSampleCount": self._dropped_sample_count,
            "coalescedSampleCount": self._coalesced_sample_count,
            "nextFlushMonotonic": self.next_flush_monotonic(),
        }


def derive_active_receiver_value(store: StateStore) -> str | None:
    """Return the observed selected receiver the MOR-2599 demotion reads.

    ``global.slow_state.active`` (``"MAIN"``/``"SUB"`` on MAIN/SUB radios)
    in ``store``, FRESH-gated. Fails open: unobserved, stale or a non-string
    value yields None, so no receiver's cadence is demoted on a fact nobody
    has established.
    """

    try:
        field = store.field(SLOW_RECEIVER_DEMOTION_PATH)
    except KeyError:
        return None
    if field.freshness is not FreshnessState.FRESH or not isinstance(field.value, str):
        return None
    return field.value


def derive_tx_active(store: StateStore) -> bool:
    """Return the canonical transmit fact the scheduler's TX gates read.

    ``global.tx_state.ptt`` in ``store``, FRESH-gated. Fails closed:
    unobserved, stale or unknown ptt yields False, so ``tx_only`` cadence
    groups stay idle rather than poll on a fact nobody has established.
    """

    try:
        ptt_field = store.field(FieldPath.global_("tx_state", "ptt"))
    except KeyError:
        return False
    return ptt_field.freshness is FreshnessState.FRESH and bool(ptt_field.value)


def tx_active(
    store: StateStore | None,
    hint: Callable[[], bool] | None,
) -> bool:
    """Observed PTT, or a managed-key hint when the radio has not confirmed yet.

    MOR-2638: one body for the acquisition drain and
    :class:`StateFreshnessService`. ``store`` may be ``None`` on the drain
    path (no store yet); that reads as not transmitting. A failing hint is
    logged at debug and counts as False.
    """

    observed = False if store is None else derive_tx_active(store)
    if observed:
        return True
    if hint is None:
        return False
    try:
        return bool(hint())
    except Exception:
        logger.debug("tx_active_hint failed", exc_info=True)
        return False


def availability_clause_holds(clause: AvailabilityClause, value: Any) -> bool:
    """Return whether one ``available_when`` clause holds for ``value``.

    ``min``/``max`` compare numerically and read False against a value that
    is not a number. ``same_receiver_as`` compares two fields and is resolved
    by :func:`_clause_state`, not here.
    """

    operator = AvailabilityOperator(str(clause.operator))
    if operator is AvailabilityOperator.IN:
        return any(value == candidate for candidate in clause.value)
    if operator is AvailabilityOperator.NOT_IN:
        return all(value != candidate for candidate in clause.value)
    if operator is AvailabilityOperator.EQUALS:
        return bool(value == clause.value)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if operator is AvailabilityOperator.MIN:
        return float(value) >= float(clause.value)
    return float(value) <= float(clause.value)


def _clause_source(snapshot: StateSnapshot, path: FieldPath) -> FieldSnapshot | None:
    """The stored field a clause reads, under either spelling of its receiver.

    CI-V ingress stores MAIN as ``receiver.0`` while profiles spell clause
    sources ``receiver.main`` (:data:`RECEIVER_ID_ALIASES`); the spelling
    the clause names wins when both are stored.
    """

    for candidate in (path, path.receiver_alias()):
        if candidate is None:
            continue
        try:
            return snapshot.field(candidate)
        except KeyError:
            continue
    return None


def _named_receiver(source: FieldSnapshot | None) -> str | None:
    """The receiver a field's value names, ``None`` when it names none.

    Reads the transmit target (typed or as its wire mapping; an ``unknown``
    target names no receiver) and the plain ``"MAIN"``/``"SUB"`` selection.
    """

    if source is None:
        return None
    value = source.value
    if isinstance(value, Mapping):
        value = tx_target_from_dict(value)
    if isinstance(value, KnownTxTarget):
        return value.receiver
    return value if isinstance(value, str) else None


def _clause_state(clause: AvailabilityClause, snapshot: StateSnapshot) -> bool | None:
    """Whether ``clause`` holds in ``snapshot``; ``None`` while unobserved.

    A clause whose ``only_while`` field does not read true holds. A
    ``same_receiver_as`` clause is contradicted only by two known, different
    receivers: while either side is unknown it holds.
    """

    if clause.only_while is not None:
        guard = _clause_source(snapshot, clause.only_while)
        if guard is None or guard.value is not True:
            return True
    source = _clause_source(snapshot, clause.field)
    if clause.operator is AvailabilityOperator.SAME_RECEIVER_AS:
        left = _named_receiver(source)
        right = _named_receiver(_clause_source(snapshot, clause.value))
        return left is None or right is None or left == right
    if source is None:
        return None
    return availability_clause_holds(clause, source.value)


#: Operators whose failure a profile's ``unavailable_reason`` describes.
_REASONED_AVAILABILITY_OPERATORS = frozenset(
    {
        AvailabilityOperator.MIN,
        AvailabilityOperator.MAX,
        AvailabilityOperator.SAME_RECEIVER_AS,
    }
)


def resolve_available_when(
    profile: RadioAcquisitionProfile,
    snapshot: StateSnapshot,
    *,
    mode_blocked_fields: dict[FieldPath, str | None] | None = None,
    unavailable_reasons: dict[FieldPath, UnavailableReason] | None = None,
) -> dict[FieldPath, bool | None]:
    """Resolve each conditional field's declared availability in ``snapshot``.

    Keyed by the ``field_policies`` paths carrying a non-empty
    :attr:`AcquisitionPolicy.available_when`; unconditional fields are
    absent. ``True`` when every clause holds, ``False`` when one is
    contradicted, ``None`` while a clause's source field has not been
    observed and none of the others is contradicted.

    When supplied, ``mode_blocked_fields`` records the mode that excludes a field,
    or ``None`` for a reading older than the last mode change. This leaves
    acquisition free to refresh the latter as soon as the mode allows it.

    When supplied, ``unavailable_reasons`` records each excluded field's
    profile-declared :class:`UnavailableReason` — but only while the clauses
    that fail are exactly the ones the reason vocabulary describes: numeric
    bounds (``min``/``max``, MOR-5710) and ``same_receiver_as``. A field excluded by an identity clause
    (e.g. FTX-1 ATT's ``active == "MAIN"`` while SUB is active) carries no
    profile wording: the bound reason would misreport why.
    """

    resolved: dict[FieldPath, bool | None] = {}
    for path, policy in profile.field_policies.items():
        if not policy.available_when:
            continue
        state: bool | None = True
        mode_change: float | None = None
        for clause in policy.available_when:
            allowed = _clause_state(clause, snapshot)
            if allowed is None:
                state = None
                continue
            source = _clause_source(snapshot, clause.field)
            if (
                mode_blocked_fields is not None
                and source is not None
                and clause.field.family is FieldFamily.FREQ_MODE
                and clause.field.slot is VfoSlot.ACTIVE
                and clause.field.name == "mode"
                and isinstance(source.value, str)
            ):
                if not allowed:
                    mode_blocked_fields[path] = source.value
                elif source.last_changed_monotonic is not None and (
                    mode_change is None or source.last_changed_monotonic > mode_change
                ):
                    mode_change = source.last_changed_monotonic
            if not allowed:
                state = False
                break
        if (
            mode_blocked_fields is not None
            and mode_change is not None
            and state is True
        ):
            field = _clause_source(snapshot, path)
            if field is not None and field.last_observed_monotonic < mode_change:
                mode_blocked_fields[path] = None
        if (
            unavailable_reasons is not None
            and policy.unavailable_reason is not None
            and state is False
        ):
            failing = [
                clause
                for clause in policy.available_when
                if _clause_state(clause, snapshot) is False
            ]
            if failing and all(
                clause.operator in _REASONED_AVAILABILITY_OPERATORS
                for clause in failing
            ):
                unavailable_reasons[path] = policy.unavailable_reason
        resolved[path] = state
    return resolved


class StateFreshnessService:
    """Advance StateStore freshness and enqueue reconciliation requests.

    This service supplies the freshness decay that :class:`StateStore` does
    NOT perform on its own (MOR-432). Decay only happens while this service is
    driven: either by awaiting :meth:`run` (the production path — the web and
    rigctld servers create a background task for it over the canonical store)
    or by calling :meth:`tick` directly (tests). A store with no wired+running
    ``StateFreshnessService`` never ages its fields to ``STALE``; bare
    ``StateStore()`` fallback sites are non-decaying by design and are not the
    production delivery store.
    """

    #: Fast re-derivation spacing used WHILE at least one explicit
    #: ``field_policies`` field remains unobserved (MOR-1501, verifier-
    #: prescribed on #2421's review). :meth:`prime_unobserved` queues at
    #: most ``_PRIME_UNOBSERVED_BURST_LIMIT`` (5) new paths per call. The burst cap
    #: (unchanged, still the lane-protection knob) is what still bounds each
    #: wave's size, this constant only bounds how long a capped-out
    #: straggler waits between waves. See
    #: :meth:`_reprime_unobserved_if_due` for the dead-link write-rate
    #: consequence of shortening this interval.
    PRIME_ADAPTIVE_INTERVAL_SECONDS: float = 5.0

    #: Re-derivation spacing once the never-observed ``field_policies`` set
    #: has genuinely emptied (MOR-1490 review R2, Finding 1; backoff target
    #: added MOR-1501). A one-shot "prime once per connect epoch" flag means
    #: a single dropped/unanswered prime read leaves the field ``UNKNOWN``
    #: until the process restarts — reconnects don't rebuild this service,
    #: so nothing ever re-arms the flag. Re-deriving on a bounded interval
    #: instead is self-extinguishing: once every policy field is observed,
    #: :meth:`AcquisitionScheduler.has_unobserved_policy_fields` goes False
    #: and :meth:`_reprime_unobserved_if_due` backs off to this slower
    #: interval so a fully-populated store isn't paying the fast (5s) check
    #: forever.
    PRIME_REDERIVE_INTERVAL_SECONDS: float = 30.0

    __slots__ = (
        "_driver_lock",
        "_interval_seconds",
        "_next_prime_monotonic",
        "_on_delta",
        "_radio",
        "_scan_counters",
        "_scheduler",
        "_store",
        "_tx_active_hint",
    )

    def __init__(
        self,
        *,
        store: StateStore,
        scheduler: AcquisitionScheduler | None = None,
        interval_seconds: float = 0.05,
        on_delta: Callable[[SnapshotDelta], None] | None = None,
        radio: object | None = None,
        tx_active_hint: Callable[[], bool] | None = None,
    ) -> None:
        _validate_positive(interval_seconds, label="interval_seconds")
        self._store = store
        self._scheduler = scheduler
        self._radio = radio
        self._interval_seconds = interval_seconds
        self._on_delta = on_delta
        self._tx_active_hint = tx_active_hint
        # -inf so the first tick always primes immediately, regardless of
        # what monotonic clock value the caller starts at.
        self._next_prime_monotonic = float("-inf")
        self._driver_lock: asyncio.Lock = asyncio.Lock()
        # MOR-4227: the store counters this service's own discard scan
        # last ran against (None = never). The resolved map itself always
        # comes from ``AcquisitionScheduler.note_availability`` — the one
        # existing mechanism, extended (round-1 finding 2); this service
        # keeps only this scan marker over its own store's lineage, not a
        # second map cache.
        self._scan_counters: tuple[int, int, int, int] | None = None

    def tick(self, *, now: float | None = None) -> SnapshotDelta:
        """Advance freshness once and drive the profile's acquisition cadence.

        One tick releases due meter samples, re-primes never-observed
        fields, discards the fields the profile declares absent in the
        current state (:meth:`_discard_declared_absent`), ages the store,
        queues the reconciliations that ageing produced, and calls
        :meth:`AcquisitionScheduler.due_requests` (when a scheduler was
        wired) with the transmit fact :func:`derive_tx_active` reads from
        the same store plus the :func:`resolve_available_when` resolution
        against the same snapshot (MOR-2748).

        Invariant: ``now`` (explicit or defaulted) must come from the same
        monotonic domain as ``self._next_prime_monotonic`` — callers that
        pass a manually-seeded :class:`FreshnessClock` value must do so on
        every call, since the default fallback is real ``time.monotonic()``
        and mixing the two domains within one service instance would make
        the bounded re-derivation interval comparison meaningless.
        """

        timestamp = time.monotonic() if now is None else now
        self.flush_due_meter_samples(now=timestamp)
        self._reprime_unobserved_if_due(now=timestamp)
        availability = self._availability_for_tick()
        delta = self._store.mark_stale_due(now=now)
        for request in delta.reconciliation_requests:
            self._queue_reconciliation(request)
        scheduler = self._scheduler
        if scheduler is not None:
            scheduler.due_requests(
                now=timestamp,
                tx_active=tx_active(self._store, self._tx_active_hint),
                observed_active=derive_active_receiver_value(self._store),
                # MOR-4227: resolved once per tick through
                # note_availability (shared with the discard scan, whose
                # own O(N) snapshot scan is skipped while the store
                # counters stand still); a group whose paths all resolve
                # False is skipped, and fires again the first pass the
                # declaration holds.
                availability=availability,
            )
        if (delta.freshness or delta.reconciliation_requests) and self._on_delta:
            self._on_delta(delta)
        return delta

    def _availability_for_tick(self) -> Mapping[FieldPath, bool | None]:
        """Resolve conditional availability once per tick, through the
        scheduler's own mechanism.

        Before MOR-4227 every tick paid TWO independent resolutions: one
        inside :meth:`_discard_declared_absent` (plus a set build over
        every stored path) and one for
        :meth:`AcquisitionScheduler.due_requests`. The tick now resolves
        ONCE per tick through :meth:`AcquisitionScheduler.note_availability`
        and shares that map between the discard scan and ``due_requests``
        — the one existing map, no service-level second cache (round-1
        finding 2).

        The discard scan itself is skipped while the store counters this
        service's own scan last recorded stand still: the scan reads
        only stored values and path presence, every one of which a store
        write, observation, discard, freshness transition or provider
        epoch bump moves a counter for, so an unchanged 4-tuple over the
        same store means re-running it would remove nothing (its own
        discards move counters). This marker is sound only over one
        store's lineage, which is why it lives here and not on the
        scheduler (hand-built snapshots collide on counters).

        Availability resolution itself ignores freshness state, so
        resolving before :meth:`StateStore.mark_stale_due` runs (which
        only flips freshness) yields the same map the previous
        post-ageing recompute produced.
        """
        scheduler = self._scheduler
        if scheduler is None:
            return _NO_RESOLVED_AVAILABILITY
        snapshot = self._store.snapshot()
        counters = _availability_counters(snapshot)
        if self._scan_counters == counters:
            return scheduler.note_availability(snapshot)
        availability = scheduler.note_availability(snapshot)
        self._discard_declared_absent(snapshot, availability)
        refreshed = self._store.snapshot()
        self._scan_counters = _availability_counters(refreshed)
        if self._scan_counters != counters:
            # The scan itself changed the store (a discard): re-resolve so
            # due_requests sees the post-discard presence, exactly like the
            # previous per-tick recompute did.
            availability = scheduler.note_availability(refreshed)
        return availability

    def _discard_declared_absent(
        self,
        snapshot: StateSnapshot,
        availability: Mapping[FieldPath, bool | None],
    ) -> None:
        """Remove stored fields the profile declares absent in this state.

        :func:`resolve_available_when` reports ``False`` only where an
        observed value contradicts a clause; ``None`` — a clause source
        nobody has observed — is left alone, since nothing has established
        the field is absent. Removal goes through
        :meth:`StateStore.discard`, which invents no value, so the field is
        published as unobserved again — ``unavailable`` where the web
        projection is given the profile (``tests/test_web_runtime_helpers.py::
        test_field_status_reports_unavailable_after_the_freshness_tick_discards``).

        The caller supplies the snapshot and its availability resolution
        (computed once per changed-store tick through
        :meth:`AcquisitionScheduler.note_availability`, MOR-4227).
        """

        stored = {field.path for field in snapshot.fields}
        # The profile spells a receiver ``main``/``sub``, CI-V ingress stores
        # it ``0``/``1``: discard whichever spelling holds the value.
        absent = tuple(
            candidate
            for path, available in availability.items()
            if available is False
            for candidate in (path, path.receiver_alias())
            if candidate is not None and candidate in stored
        )
        if absent:
            self._store.discard(absent)

    def flush_due_meter_samples(self, *, now: float | None = None) -> None:
        """Release meter samples whose coalescing window has elapsed.

        :class:`MeterObservationCoalescer` holds a burst's samples until one
        ages past the window, and the flush that runs on arrival uses that
        sample's own timestamp — so the newest sample of a burst is never due
        on arrival and needs a clock-driven release. Reached through the
        radio the service was constructed with; a service built without one
        (or over a radio with no coalescer) does nothing here.
        """

        # ``web/server.py: WebServer.__init__`` builds a service with no radio
        # and ``web/web_startup.py: start_web_server`` ticks it whether or not
        # the bootstrap replaced it, so None reaches here in a radio-less web
        # process. ``getattr`` below would tolerate None too; this returns on
        # the documented case rather than falling through it.
        radio = self._radio
        if radio is None:
            return
        coalescer = getattr(radio, "_meter_observation_coalescer", None)
        if not isinstance(coalescer, MeterObservationCoalescer):
            return
        runtime = getattr(radio, "_civ_runtime", None)
        flush_due = getattr(runtime, "flush_due_meter_observations", None)
        if not callable(flush_due):
            return
        try:
            flush_due(now=time.monotonic() if now is None else now)
        except Exception:
            # The freshness loop must survive a failing flush: run() only
            # catches CancelledError, so an exception here would stop the
            # decay of every field.
            logger.debug("state freshness: meter flush failed", exc_info=True)

    def _reprime_unobserved_if_due(self, *, now: float) -> None:
        """Re-derive the never-observed-field prime at an adaptive interval.

        Replaces the earlier "once per connect epoch" latch (MOR-1490 review
        R2, Finding 1): that guard never reset on reconnect and permanently
        stranded a field at ``UNKNOWN`` if its one prime read was dropped.
        The re-derivation spacing is itself adaptive (MOR-1501): it runs
        every :data:`PRIME_ADAPTIVE_INTERVAL_SECONDS` while
        :meth:`AcquisitionScheduler.has_unobserved_policy_fields` reports at
        least one explicit ``field_policies`` path still unobserved, and
        backs off to the slower :data:`PRIME_REDERIVE_INTERVAL_SECONDS` the
        moment that set empties — cheap either way (one ``store.snapshot()``
        plus a loop over ``field_policies``), so paying it more often while
        fields are still missing is a fine trade against the populate tail
        the flat 30s interval produced (see
        :data:`PRIME_ADAPTIVE_INTERVAL_SECONDS` for that arithmetic).

        Dead-link write-rate honesty (R3 lesson from MOR-1490's own review,
        applies again here): a capped-out straggler left short of the burst
        cap costs nothing extra — it was skipped without being queued, so no
        frame was sent for it. But a *leader* that WAS queued and then fails
        (:meth:`AcquisitionScheduler.record_acquisition_failure`, e.g. an
        unanswered field on a genuinely dead link) is freed back to "not
        observed, not pending" and becomes eligible to be re-queued on the
        very next re-derivation. Re-queueing is not free: every request
        :meth:`AcquisitionScheduler.pending_requests` yields is later drained
        by a real backend executor (e.g. ``IcomCivAcquisitionExecutor``)
        that performs an actual ``send_query`` write to the wire — nothing
        here is a no-op retry. Shortening the interval from 30s to 5s
        therefore genuinely raises the worst-case re-attempt rate on a fully
        dead link by ~6x: at most ``limit`` (the burst cap, unchanged)
        frames per adaptive-interval window, i.e. <= 5 frames / 5s = 1
        frame/s worst case, versus <= 5 frames / 30s ~= 0.167 frames/s
        before. The count per window still cannot exceed the burst cap
        (bounded, not growing) — the wire load stays a small, constant
        fraction of the serial CI-V ceiling; it does not accumulate
        across windows because record_acquisition_failure clears the
        request rather than leaving it queued twice.
        """

        scheduler = self._scheduler
        if scheduler is None:
            return
        if now < self._next_prime_monotonic:
            return
        snapshot = self._store.snapshot()
        observed = tuple(field.path for field in snapshot.fields)
        # MOR-3630: resolve the conditional availability against the same
        # snapshot the never-observed set is derived from, so the prime
        # skips contradicted fields (no FM-NAKed re-reads) while still
        # re-deriving — and re-acquiring — once the clause set holds again.
        scheduler.prime_unobserved(
            observed,
            availability=resolve_available_when(scheduler._profile, snapshot),
        )
        still_unobserved = scheduler.has_unobserved_policy_fields(observed)
        interval = (
            self.PRIME_ADAPTIVE_INTERVAL_SECONDS
            if still_unobserved
            else self.PRIME_REDERIVE_INTERVAL_SECONDS
        )
        self._next_prime_monotonic = now + interval

    async def run(self) -> None:
        """Run the periodic freshness loop until cancelled by the host.

        At most one loop ticks per instance. In combined mode
        (``rigplane web --rigctld``) both seats are built over one radio and
        share this service through it, then each starts its own driver task
        over it (``web/web_startup.py: start_web_server`` and
        ``rigctld/server.py: RigctldServer._start_state_freshness_task``,
        whose guard sees only its own server instance). A concurrent second
        call waits on the driver lock instead of ticking, and takes the loop
        over if the driving call ends first, so cancelling one seat's task
        does not stop the surviving seat's decay. Pinned by
        ``test_second_run_does_not_add_a_second_ticking_loop`` and
        ``test_freshness_driving_survives_the_first_seat_stopping``.
        """

        try:
            async with self._driver_lock:
                while True:
                    await asyncio.sleep(self._interval_seconds)
                    self.tick()
        except asyncio.CancelledError:
            pass

    def _queue_reconciliation(self, request: ReconciliationRequest) -> None:
        scheduler = self._scheduler
        if scheduler is None:
            return
        max_age = request.max_age
        if max_age is None or max_age <= 0:
            max_age = _MIN_RECONCILIATION_MAX_AGE
        scheduler.ensure_fresh(
            (request.path,),
            max_age=max_age,
            priority=AcquisitionPriority.RECONCILIATION,
            reason=request.reason,
        )


class RadioStateModelService:
    """Small service API joining StateStore freshness and scheduler requests."""

    __slots__ = ("_clock", "_scheduler", "_store")

    def __init__(
        self,
        *,
        store: StateStore,
        scheduler: AcquisitionScheduler,
        clock: FreshnessClock | None = None,
    ) -> None:
        self._store = store
        self._scheduler = scheduler
        self._clock = clock or FreshnessClock()

    def ensure_fresh(
        self,
        paths: FieldPath | str | Iterable[FieldPath | str],
        *,
        max_age: float,
        priority: AcquisitionPriority | str,
        reason: str,
        timeout: float | None = None,
        require_fresh_dispatch: bool = False,
    ) -> EnsureFreshResult:
        """Return fresh snapshots or queue acquisition through the scheduler.

        Synchronous and non-blocking (see :class:`StateModelService`). Fresh
        fields are returned inline; otherwise the request is delegated to
        :meth:`AcquisitionScheduler.ensure_fresh`, which only *enqueues* the
        backend request and returns at once. ``timeout`` is forwarded onto the
        enqueued ``AcquisitionRequest`` for the backend executor; this method
        never awaits the read.
        """

        normalized_paths = _normalize_paths(paths)
        _validate_positive(max_age, label="max_age")
        snapshot = self._store.snapshot()
        fields: list[FieldSnapshot] = []
        now = self._clock.now()
        for path in normalized_paths:
            try:
                field = snapshot.field(path)
            except KeyError:
                break
            if field.freshness is not FreshnessState.FRESH:
                break
            if field.max_age is not None and now - field.last_observed_monotonic > (
                field.max_age
            ):
                break
            if now - field.last_observed_monotonic > max_age:
                break
            fields.append(field)
        else:
            return EnsureFreshResult(
                status=AcquisitionStatus.FRESH,
                fields=tuple(fields),
            )

        return self._scheduler.ensure_fresh(
            normalized_paths,
            max_age=max_age,
            priority=priority,
            reason=reason,
            timeout=timeout,
            require_fresh_dispatch=require_fresh_dispatch,
        )


def _normalize_paths(
    paths: FieldPath | str | Iterable[FieldPath | str],
) -> tuple[FieldPath, ...]:
    normalized: tuple[FieldPath, ...]
    if isinstance(paths, FieldPath):
        normalized = (paths,)
    elif isinstance(paths, str):
        normalized = (FieldPath.parse(paths),)
    else:
        normalized = tuple(
            FieldPath.parse(path) if isinstance(path, str) else path for path in paths
        )
    if not normalized:
        raise ValueError("ensure_fresh requires at least one field path")
    return tuple(sorted(normalized, key=str))


def _validate_positive(value: float, *, label: str) -> None:
    if value <= 0:
        raise ValueError(f"{label} must be positive")


def _has_acquisition_hook(capability: FieldCapability) -> bool:
    return bool(
        capability.can_poll
        or capability.command_response_observable
        or capability.unsolicited_push
    )


def _request_key(
    path: FieldPath,
    *,
    acquisition_method: AcquisitionMethod,
    policy: AcquisitionPolicy,
) -> _AcquisitionRequestKey:
    return _AcquisitionRequestKey(
        scope=path.scope.value,
        family=path.family.value,
        receiver_id=path.receiver_id,
        slot=None if path.slot is None else path.slot.value,
        acquisition_method=acquisition_method,
        policy=policy,
    )


def _diagnostic_group_key(key: _AcquisitionRequestKey) -> str:
    parts = [
        key.scope,
        key.family,
        "" if key.receiver_id is None else key.receiver_id,
        "" if key.slot is None else key.slot,
        key.acquisition_method,
    ]
    return ":".join(parts)


def _add_pressure(
    pressure: dict[str, int],
    *,
    priority: AcquisitionPriority,
    family: str,
) -> None:
    key = f"{priority.value}:{family}"
    pressure[key] = pressure.get(key, 0) + 1


def _capability_method(
    capability: FieldCapability,
    policy: AcquisitionPolicy,
) -> AcquisitionMethod:
    preferred = ReconciliationPriority(str(policy.reconciliation_priority))
    methods_by_priority: dict[ReconciliationPriority, tuple[AcquisitionMethod, ...]] = {
        ReconciliationPriority.POLL: ("poll",),
        ReconciliationPriority.COMMAND_RESPONSE: ("command_response",),
        ReconciliationPriority.UNSOLICITED: ("wait_for_unsolicited",),
        ReconciliationPriority.LAST_OBSERVATION: (),
    }
    fallback_methods: tuple[AcquisitionMethod, ...] = (
        "poll",
        "command_response",
        "wait_for_unsolicited",
    )
    methods = (*methods_by_priority[preferred], *fallback_methods)
    for method in methods:
        if method == "poll" and capability.can_poll:
            return "poll"
        if method == "command_response" and capability.command_response_observable:
            return "command_response"
        if method == "wait_for_unsolicited" and capability.unsolicited_push:
            return "wait_for_unsolicited"
    raise ValueError(f"{capability.path}: no acquisition hook is declared")


def _merge_paths(
    left: tuple[FieldPath, ...],
    right: tuple[FieldPath, ...],
) -> tuple[FieldPath, ...]:
    return tuple(sorted({*left, *right}, key=str))


def _min_optional_timeout(left: float | None, right: float | None) -> float | None:
    if left is None:
        return right
    if right is None:
        return left
    return min(left, right)
