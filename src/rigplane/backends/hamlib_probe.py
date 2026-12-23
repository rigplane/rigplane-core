"""Safe read-only probing and ranking for external Hamlib ``rigctld`` targets."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from rigplane.exceptions import CommandError
from rigplane.exceptions import ConnectionError as RadioConnectionError
from rigplane.exceptions import TimeoutError as RadioTimeoutError

from .hamlib_models import HamlibModelCatalog, HamlibModelMetadata
from .rigctld_client import RigctldTransport
from .rigctld_client.transport import _MODE_NAME, DumpStateBlock

__all__ = [
    "DiscoveryCandidate",
    "DiscoveryEvidence",
    "DumpStateLevelLists",
    "HamlibProbeTarget",
    "ProbeAuditRecord",
    "ProbeOptions",
    "ProbeResult",
    "parse_dump_state_level_lists",
    "probe_hamlib_rigctld_targets",
    "rank_hamlib_probe",
]

Confidence = Literal["high", "medium", "low"]
AuditStatus = Literal[
    "ok",
    "unsupported",
    "timeout",
    "malformed",
    "error",
    "cancelled",
]
#: Every operation a :class:`ProbeAuditRecord` can name. The ``read_*`` ones
#: are what the public validation payload lists as ``safeOperations``.
AuditOperation = Literal[
    "probe_target",
    "connect",
    "read_info",
    "read_frequency",
    "read_mode",
    "read_model",
]
SAFE_PROBE_OPERATIONS: tuple[AuditOperation, ...] = (
    "read_info",
    "read_frequency",
    "read_mode",
    "read_model",
)

_READ_INFO = r"\get_info"
_READ_FREQUENCY = "f"
_READ_MODE = "m"
_READ_DUMP_STATE = r"\dump_state"
_INTEGER_LINE = re.compile(r"[0-9]+")
_TARGET_LOCKS: dict[str, asyncio.Lock] = {}


@dataclass(frozen=True, slots=True)
class DiscoveryEvidence:
    """Privacy-safe evidence explaining a discovery candidate ranking."""

    source: str
    kind: str
    status: str
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class DiscoveryCandidate:
    """Ranked setup candidate produced from safe discovery evidence."""

    transport: str
    address: str
    observed_identity: dict[str, object]
    suggested_backend: str
    suggested_model: str | None
    confidence: Confidence
    evidence: list[DiscoveryEvidence]
    safe_next_action: str


@dataclass(frozen=True, slots=True)
class HamlibProbeTarget:
    """External ``rigctld`` endpoint to probe with read-only commands."""

    host: str
    port: int = 4532
    model_id: int | None = None


@dataclass(frozen=True, slots=True)
class ProbeOptions:
    """Safety controls for Hamlib probing.

    Probing is disabled by default. When disabled, callers must receive an empty
    result without constructing transports or touching any target.
    """

    enabled: bool = False
    max_concurrency: int = 2
    command_timeout: float = 0.25
    target_timeout: float = 1.0


@dataclass(frozen=True, slots=True)
class ProbeAuditRecord:
    """Privacy-safe audit record for one semantic read operation."""

    target_ref: str
    operation: AuditOperation
    status: AuditStatus
    duration_ms: int
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """Read-only probe outcome for one redacted target."""

    target_ref: str
    candidates: list[DiscoveryCandidate]
    audit: list[ProbeAuditRecord] = field(default_factory=list)


async def probe_hamlib_rigctld_targets(
    targets: Iterable[HamlibProbeTarget],
    *,
    options: ProbeOptions | None = None,
    catalog: HamlibModelCatalog | None = None,
    _transport_factory: Any = RigctldTransport,
) -> list[ProbeResult]:
    """Probe external ``rigctld`` targets using only safe read commands.

    The runner sends only ``\\get_info``, ``f``, ``m``, and ``\\dump_state``.
    ``\\dump_state`` goes last: its reply is a variable-length block and the
    probe reads only the first two lines (protocol version, model number),
    so the unread tail never sits ahead of another command — the probe
    closes the connection right after and the tail dies with it. The runner
    does not call the higher-level radio backend because backend connection
    setup may perform additional reads outside this discovery safety
    envelope.
    """
    probe_options = options or ProbeOptions()
    if not probe_options.enabled:
        return []

    target_list = list(targets)
    if not target_list:
        return []

    model_catalog = catalog or HamlibModelCatalog(models={})
    semaphore = asyncio.Semaphore(max(1, probe_options.max_concurrency))
    tasks = [
        asyncio.create_task(
            _probe_one_with_limits(
                target,
                options=probe_options,
                catalog=model_catalog,
                semaphore=semaphore,
                transport_factory=_transport_factory,
            )
        )
        for target in target_list
    ]
    try:
        return await asyncio.gather(*tasks)
    except asyncio.CancelledError:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _probe_one_with_limits(
    target: HamlibProbeTarget,
    *,
    options: ProbeOptions,
    catalog: HamlibModelCatalog,
    semaphore: asyncio.Semaphore,
    transport_factory: Any,
) -> ProbeResult:
    target_ref = _target_ref(target)
    async with semaphore:
        lock = _lock_for(target)
        async with lock:
            try:
                return await asyncio.wait_for(
                    _probe_one(
                        target,
                        options=options,
                        catalog=catalog,
                        target_ref=target_ref,
                        transport_factory=transport_factory,
                    ),
                    timeout=options.target_timeout,
                )
            except TimeoutError:
                audit = [
                    ProbeAuditRecord(
                        target_ref=target_ref,
                        operation="probe_target",
                        status="timeout",
                        duration_ms=int(options.target_timeout * 1000),
                    )
                ]
                candidates = rank_hamlib_probe(target=target, catalog=catalog)
                return ProbeResult(
                    target_ref=target_ref,
                    candidates=candidates,
                    audit=audit,
                )


async def _probe_one(
    target: HamlibProbeTarget,
    *,
    options: ProbeOptions,
    catalog: HamlibModelCatalog,
    target_ref: str,
    transport_factory: Any,
) -> ProbeResult:
    audit: list[ProbeAuditRecord] = []
    transport = transport_factory(
        host=target.host,
        port=target.port,
        timeout=options.command_timeout,
    )

    info_text: str | None = None
    frequency_readable = False
    mode_readable = False
    dump_state_model_id: int | None = None

    try:
        await asyncio.wait_for(transport.connect(), timeout=options.command_timeout)
        info_text = await _query_info(transport, options, target_ref, audit)
        frequency_readable = await _query_frequency(
            transport,
            options,
            target_ref,
            audit,
        )
        mode_readable = await _query_mode(transport, options, target_ref, audit)
        # Last: the reply is a variable-length block and only its first two
        # lines are read, so the unread tail cannot shift a later command.
        dump_state_model_id = await _query_dump_state_model(
            transport, options, target_ref, audit
        )
    except asyncio.CancelledError:
        audit.append(
            ProbeAuditRecord(
                target_ref=target_ref,
                operation="probe_target",
                status="cancelled",
                duration_ms=0,
            )
        )
        raise
    except (RadioTimeoutError, TimeoutError):
        audit.append(
            ProbeAuditRecord(
                target_ref=target_ref,
                operation="connect",
                status="timeout",
                duration_ms=0,
                detail="timeout",
            )
        )
    except (CommandError, RadioConnectionError, OSError, RuntimeError):
        audit.append(
            ProbeAuditRecord(
                target_ref=target_ref,
                operation="connect",
                status="error",
                duration_ms=0,
            )
        )
    finally:
        await transport.close()

    candidates = rank_hamlib_probe(
        target=target,
        catalog=catalog,
        info_text=info_text,
        frequency_readable=frequency_readable,
        mode_readable=mode_readable,
        dump_state_model_id=dump_state_model_id,
    )
    return ProbeResult(target_ref=target_ref, candidates=candidates, audit=audit)


async def _query_info(
    transport: RigctldTransport,
    options: ProbeOptions,
    target_ref: str,
    audit: list[ProbeAuditRecord],
) -> str | None:
    lines, status, duration_ms = await _query_read(
        transport,
        command=_READ_INFO,
        response_lines=1,
        timeout=options.command_timeout,
    )
    audit.append(
        ProbeAuditRecord(
            target_ref=target_ref,
            operation="read_info",
            status=status,
            duration_ms=duration_ms,
            detail=_status_detail(status),
        )
    )
    if status != "ok" or not lines:
        return None
    return lines[0]


async def _query_frequency(
    transport: RigctldTransport,
    options: ProbeOptions,
    target_ref: str,
    audit: list[ProbeAuditRecord],
) -> bool:
    lines, status, duration_ms = await _query_read(
        transport,
        command=_READ_FREQUENCY,
        response_lines=1,
        timeout=options.command_timeout,
    )
    if status == "ok" and (not lines or not _is_sane_frequency(lines[0])):
        status = "malformed"
    audit.append(
        ProbeAuditRecord(
            target_ref=target_ref,
            operation="read_frequency",
            status=status,
            duration_ms=duration_ms,
            detail=_status_detail(status),
        )
    )
    return status == "ok"


async def _query_mode(
    transport: RigctldTransport,
    options: ProbeOptions,
    target_ref: str,
    audit: list[ProbeAuditRecord],
) -> bool:
    lines, status, duration_ms = await _query_read(
        transport,
        command=_READ_MODE,
        response_lines=2,
        timeout=options.command_timeout,
    )
    if status == "ok" and not _is_sane_mode(lines):
        status = "malformed"
    audit.append(
        ProbeAuditRecord(
            target_ref=target_ref,
            operation="read_mode",
            status=status,
            duration_ms=duration_ms,
            detail=_status_detail(status),
        )
    )
    return status == "ok"


async def _query_dump_state_model(
    transport: RigctldTransport,
    options: ProbeOptions,
    target_ref: str,
    audit: list[ProbeAuditRecord],
) -> int | None:
    """Read the Hamlib model number from the ``\\dump_state`` reply.

    Line 1 of the reply is the protocol version and line 2 the model number.
    Both must arrive as complete newline-terminated integer lines; whatever
    follows is never read and is discarded with the connection, which the
    caller closes right after. The number is the model ``rigctld`` was
    started with, not a detection of the radio behind it. A refused or
    unanswered command, a cut-off reply or a non-integer line yields
    ``None``; a number outside the catalog simply matches nothing, so ranking
    carries on exactly as without it.
    """
    lines, status, duration_ms = await _query_read(
        transport,
        command=_READ_DUMP_STATE,
        response_lines=2,
        timeout=options.command_timeout,
        require_trailing_newline=True,
    )
    model_id: int | None = None
    if status == "ok":
        model_id = _parse_dump_state_model(lines)
        if model_id is None:
            status = "malformed"
    audit.append(
        ProbeAuditRecord(
            target_ref=target_ref,
            operation="read_model",
            status=status,
            duration_ms=duration_ms,
            detail=_status_detail(status),
        )
    )
    return model_id


def _parse_dump_state_model(lines: list[str]) -> int | None:
    """Return the model number of a complete ``\\dump_state`` header.

    The header is two integer lines: the protocol version, then the model
    number. Anything else is not a header.
    """
    if len(lines) < 2:
        return None
    version, number = (line.strip() for line in lines[:2])
    if not _INTEGER_LINE.fullmatch(version) or not _INTEGER_LINE.fullmatch(number):
        return None
    return int(number)


@dataclass(frozen=True, slots=True)
class DumpStateLevelLists:
    """Preamp/attenuator value lists of a ``\\dump_state`` reply.

    Values are the daemon's own units in daemon order. RigPlane preamp
    level ``i`` selects ``preamp_db[i - 1]``; level 0 is off.
    """

    preamp_db: tuple[int, ...]
    attenuator_db: tuple[int, ...]


def parse_dump_state_level_lists(block: DumpStateBlock) -> DumpStateLevelLists | None:
    """Return the preamp + attenuator dB lists of a capability block.

    MOR-6232. The preamp line is the fixed-tail line the block carries
    before the attenuator line (four scalar lines after the filter
    section end, then preamp, then attenuator; Hamlib 4.6/4.7 — the
    recorded replies in ``tests/fixtures/rigctld_dump_state_*`` pin
    every shape). The attenuator line is read by this same function so
    MOR-3879 needs no second reader for it.

    A bare ``0`` line is an empty list (a radio with no such step); a
    blank line or any non-integer token is not a list.
    """
    if block.preamp_index < 0 or block.preamp_index + 1 >= len(block.lines):
        return None
    preamp = _parse_dump_state_db_list(block.lines[block.preamp_index])
    attenuator = _parse_dump_state_db_list(block.lines[block.preamp_index + 1])
    if preamp is None or attenuator is None:
        return None
    return DumpStateLevelLists(preamp_db=preamp, attenuator_db=attenuator)


def _parse_dump_state_db_list(line: str) -> tuple[int, ...] | None:
    """Parse one ``\\dump_state`` preamp/attenuator line into dB values."""
    tokens = line.split()
    if not tokens:
        return None
    values: list[int] = []
    for token in tokens:
        try:
            value = int(token)
        except ValueError:
            return None
        if value != 0:
            values.append(value)
    return tuple(values)


async def _query_read(
    transport: RigctldTransport,
    *,
    command: str,
    response_lines: int,
    timeout: float,
    require_trailing_newline: bool = False,
) -> tuple[list[str], AuditStatus, int]:
    start = time.monotonic()
    try:
        lines = await asyncio.wait_for(
            transport.query(
                command,
                response_lines=response_lines,
                require_trailing_newline=require_trailing_newline,
            ),
            timeout=timeout,
        )
    except asyncio.CancelledError:
        raise
    except (RadioTimeoutError, TimeoutError):
        return [], "timeout", _duration_ms(start)
    except CommandError as exc:
        if "unsupported" in str(exc).lower():
            return [], "unsupported", _duration_ms(start)
        return [], "error", _duration_ms(start)
    except (OSError, RuntimeError):
        return [], "error", _duration_ms(start)
    return lines, "ok", _duration_ms(start)


def rank_hamlib_probe(
    *,
    target: HamlibProbeTarget,
    catalog: HamlibModelCatalog,
    info_text: str | None = None,
    frequency_readable: bool = False,
    mode_readable: bool = False,
    dump_state_model_id: int | None = None,
) -> list[DiscoveryCandidate]:
    """Rank safe Hamlib observations into one or more candidates."""
    matches = _matched_models(target, catalog, info_text, dump_state_model_id)
    evidence = _ranking_evidence(
        target=target,
        catalog=catalog,
        info_text=info_text,
        frequency_readable=frequency_readable,
        mode_readable=mode_readable,
        dump_state_model_id=dump_state_model_id,
    )

    if len(matches) > 1:
        return [
            _candidate(
                target=target,
                model=model,
                confidence="medium",
                evidence=evidence,
                safe_next_action="confirm_model",
            )
            for model in matches
        ]

    if len(matches) == 1:
        # Only the model number ``rigctld`` reports confirms a candidate: it
        # must name a catalog entry, frequency and mode must read, and a
        # selected model id must agree with it. Text and the hint alone only
        # order candidates, so everything else stays ``medium``.
        number_confirms = (
            dump_state_model_id is not None
            and dump_state_model_id in catalog.models
            and frequency_readable
            and mode_readable
            and (target.model_id is None or target.model_id == dump_state_model_id)
        )
        confidence: Confidence = "high" if number_confirms else "medium"
        return [
            _candidate(
                target=target,
                model=matches[0],
                confidence=confidence,
                evidence=evidence,
                safe_next_action=(
                    "read_only_probe_confirmed"
                    if confidence == "high"
                    else "confirm_model"
                ),
            )
        ]

    confidence = _fallback_confidence(
        target=target,
        catalog=catalog,
        info_text=info_text,
        frequency_readable=frequency_readable,
        mode_readable=mode_readable,
    )
    return [
        _candidate(
            target=target,
            model=None,
            confidence=confidence,
            evidence=evidence,
            safe_next_action=(
                "confirm_model"
                if confidence == "medium"
                else "manual_configuration_required"
            ),
        )
    ]


def _candidate(
    *,
    target: HamlibProbeTarget,
    model: HamlibModelMetadata | None,
    confidence: Confidence,
    evidence: list[DiscoveryEvidence],
    safe_next_action: str,
) -> DiscoveryCandidate:
    observed_identity: dict[str, object] = {
        "rigctld_endpoint": "redacted",
    }
    if target.model_id is not None:
        observed_identity["target_model_id"] = target.model_id
    if any(
        item.kind == "rigctld_info" and item.status == "available" for item in evidence
    ):
        observed_identity["rigctld_info"] = "available"
    if any(item.kind == "frequency" and item.status == "readable" for item in evidence):
        observed_identity["frequency"] = "readable"
    if any(item.kind == "mode" and item.status == "readable" for item in evidence):
        observed_identity["mode"] = "readable"

    return DiscoveryCandidate(
        transport="rigctld",
        address=_target_ref(target),
        observed_identity=observed_identity,
        suggested_backend="hamlib",
        suggested_model=_model_label(model),
        confidence=confidence,
        evidence=evidence,
        safe_next_action=safe_next_action,
    )


def _matched_models(
    target: HamlibProbeTarget,
    catalog: HamlibModelCatalog,
    info_text: str | None,
    dump_state_model_id: int | None = None,
) -> list[HamlibModelMetadata]:
    # A hint that names another catalog model than the reported number
    # settles nothing: both stay candidates, the hinted one first, and the
    # operator confirms.
    matches: list[HamlibModelMetadata] = []
    if target.model_id is not None:
        hinted = catalog.models.get(target.model_id)
        if hinted is not None:
            matches.append(hinted)
    if dump_state_model_id is not None:
        reported = catalog.models.get(dump_state_model_id)
        if reported is not None and reported not in matches:
            matches.append(reported)
    if matches:
        return matches
    if not info_text or not catalog.models:
        return []

    info = info_text.lower()
    ids = {int(value) for value in re.findall(r"\b\d{2,6}\b", info)}
    id_matches = [
        model for model_id, model in catalog.models.items() if model_id in ids
    ]
    if id_matches:
        return sorted(id_matches, key=lambda item: item.model_id)

    full_name_matches = [
        model for model in catalog.models.values() if model.name.lower() in info
    ]
    if full_name_matches:
        return sorted(full_name_matches, key=lambda item: item.model_id)

    info_tokens = {
        token
        for token in re.split(r"[^a-z0-9]+", info)
        if len(token) >= 4 and not token.isdigit()
    }
    if not info_tokens:
        return []
    token_matches = [
        model
        for model in catalog.models.values()
        if info_tokens & set(re.split(r"[^a-z0-9]+", model.name.lower()))
    ]
    return sorted(token_matches, key=lambda item: item.model_id)


def _ranking_evidence(
    *,
    target: HamlibProbeTarget,
    catalog: HamlibModelCatalog,
    info_text: str | None,
    frequency_readable: bool,
    mode_readable: bool,
    dump_state_model_id: int | None = None,
) -> list[DiscoveryEvidence]:
    evidence: list[DiscoveryEvidence] = []
    if target.model_id is not None:
        evidence.append(
            DiscoveryEvidence(
                source="inventory",
                kind="hamlib_model_id",
                status=(
                    "catalog_match"
                    if target.model_id in catalog.models
                    else "catalog_unknown"
                ),
            )
        )
    if info_text:
        evidence.append(
            DiscoveryEvidence(
                source="rigctld_probe",
                kind="rigctld_info",
                status="available",
            )
        )
    if frequency_readable:
        evidence.append(
            DiscoveryEvidence(
                source="rigctld_probe",
                kind="frequency",
                status="readable",
            )
        )
    if mode_readable:
        evidence.append(
            DiscoveryEvidence(
                source="rigctld_probe",
                kind="mode",
                status="readable",
            )
        )
    if dump_state_model_id is not None:
        if target.model_id is not None and dump_state_model_id != target.model_id:
            # No detail: the raw reported number stays out of the payload.
            evidence.append(
                DiscoveryEvidence(
                    source="rigctld_probe",
                    kind="rigctld_dump_state",
                    status="mismatch",
                )
            )
        elif dump_state_model_id in catalog.models:
            evidence.append(
                DiscoveryEvidence(
                    source="rigctld_probe",
                    kind="rigctld_dump_state",
                    status="available",
                )
            )
    if catalog.degraded_reason is not None:
        evidence.append(
            DiscoveryEvidence(
                source="hamlib_catalog",
                kind="catalog",
                status="degraded",
                detail=catalog.degraded_reason,
            )
        )
    if not evidence:
        evidence.append(
            DiscoveryEvidence(
                source="rigctld_probe",
                kind="probe",
                status="unconfirmed",
            )
        )
    return evidence


def _fallback_confidence(
    *,
    target: HamlibProbeTarget,
    catalog: HamlibModelCatalog,
    info_text: str | None,
    frequency_readable: bool,
    mode_readable: bool,
) -> Confidence:
    if catalog.degraded_reason is not None:
        return "low"
    if target.model_id is not None and target.model_id in catalog.models:
        return "medium"
    if info_text and frequency_readable and mode_readable and catalog.models:
        return "medium"
    return "low"


def _is_sane_frequency(value: str) -> bool:
    try:
        frequency = int(value)
    except ValueError:
        return False
    return 1_000 <= frequency <= 3_000_000_000


def _is_sane_mode(lines: list[str]) -> bool:
    if len(lines) != 2:
        return False
    # A mode name starts with a letter; digits, ``-`` and ``_`` may follow
    # (``C4FM``, ``FM-D``). A number alone (``3``) is not a mode name.
    if not _MODE_NAME.fullmatch(lines[0].strip()):
        return False
    try:
        passband = int(lines[1])
    except ValueError:
        return False
    return passband >= 0


def _target_ref(target: HamlibProbeTarget) -> str:
    digest = hashlib.sha256(f"{target.host}:{target.port}".encode("utf-8")).hexdigest()
    return f"rigctld:{digest[:12]}"


def _target_key(target: HamlibProbeTarget) -> str:
    return f"{target.host}:{target.port}"


def _lock_for(target: HamlibProbeTarget) -> asyncio.Lock:
    key = _target_key(target)
    lock = _TARGET_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _TARGET_LOCKS[key] = lock
    return lock


def _duration_ms(start: float) -> int:
    return max(0, int((time.monotonic() - start) * 1000))


def _status_detail(status: AuditStatus) -> str | None:
    if status == "ok":
        return "readable"
    if status in {"unsupported", "timeout", "malformed", "cancelled"}:
        return status
    return None


def _model_label(model: HamlibModelMetadata | None) -> str | None:
    if model is None:
        return None
    return f"{model.model_id} {model.name}"
