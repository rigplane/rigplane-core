"""The managed-TX ingress gate: which ingress may key a managed radio.

One question, asked identically by every ingress: does this request carry an
identity the supervisor can hold a lease against? Web asks it here, rigctld
(MOR-1014) asks the same helpers, and the CLI/SDK already do too, having
landed under MOR-1170/MOR-1171 — rather than grow a third copy of the
two-step supervisor read, the duplication MOR-1198 exists to remove, and the
one three call sites already got wrong in three different ways (MOR-1187,
MOR-1193, MOR-1196).

It lives in ``runtime`` because ``runtime`` sits below ``backends`` and below
both UI servers, so every one of those callers can reach it while it reaches
nothing but ``core``. Putting it in ``web`` would have made rigctld's copy the
third one.

**The gate is deliberately one-sided: it NEVER refuses an unkey.** Refusing a
key costs an operator one denied transmission, which is recoverable and
visible. Refusing an unkey leaves a transmitter on the air that nobody can take
off. Nothing
here is consulted from an unkey path, and nothing here should ever be.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum
from inspect import getattr_static
from typing import Protocol, cast

from rigplane.core.radio_protocol import (
    ManagedTxApi,
    ManagedTxCapable,
    ManagedTxSupervisor,
)
from rigplane.core.state_pipeline_contracts import CommandSource
from rigplane.core.tx_safety import TxOutcome, TxOwner, TxSource, TxTransition

__all__ = [
    "PttRouteOutcome",
    "PttRouteResult",
    "SessionPttRoute",
    "bind_managed_tx",
    "refuse_key_without_owner",
    "resolve_supervisor",
]

logger = logging.getLogger(__name__)


class _LegacyPttRadio(Protocol):
    """The raw, unsupervised PTT write every radio backend already has."""

    async def set_ptt(self, on: bool) -> None: ...


_ROUTE_ACCEPTED = frozenset({TxOutcome.ACCEPTED, TxOutcome.IDEMPOTENT})


def resolve_supervisor(radio: object) -> ManagedTxSupervisor | None:
    """Read ``radio``'s managed TX supervisor; ``None`` when it is unmanaged.

    The owner-free half of :meth:`ManagedTxApi.bind`, for callers asking only
    *whether* a radio is managed — and the canonical copy of that two-step read
    (MOR-1198).

    Both steps carry their own discipline. ``getattr_static`` settles absence
    without running the accessor, so the single explicit read below is the only
    backend code this touches, and **its failures propagate**: a raising
    ``managed_tx`` is a broken accessor, not a positive finding of "unmanaged".
    Collapsing the pair into ``getattr(radio, "managed_tx", None)`` is the bug
    :class:`ManagedTxCapable` documents — the default absorbs an
    ``AttributeError`` raised *inside* the property and hands a managed rig to
    the unsupervised legacy write. ``isinstance`` cannot draw the line either:
    3.11 probes a non-callable protocol member with ``hasattr`` (gh-102433).

    ``None`` at either step — no such member, or a backend publishing one that
    holds ``None`` — is a positive determination that the radio is unmanaged.
    """
    if getattr_static(radio, "managed_tx", None) is None:
        return None  # no such member, or a backend that publishes none
    return cast(ManagedTxCapable, radio).managed_tx


_STABLE_OWNER_SOURCES: dict[CommandSource, TxSource] = {
    "websocket": TxSource.WEBSOCKET,
    "rigctld": TxSource.RIGCTLD,
    "tci": TxSource.TCI,
}


def _stable_owner(source: CommandSource, session_id: str | None) -> TxOwner | None:
    """The ingress identity a lease can be held against, or ``None``.

    Three ingresses qualify, and for one reason: the id names a *connection*
    that something is obliged to tear down, so a lease taken under it is
    releasable.

    A websocket control session carries its long-lived
    ``ControlHandler._session_id``, not the throwaway the shared executor mints
    per request, which owner-matched ``release_owner`` would miss — stranding
    the rig keyed. A rigctld connection carries the ``rigctld-client-N`` id its
    TCP server mints once per accepted socket and releases on that socket's
    teardown, however the socket ends (MOR-1014). A TCI connection carries
    the ``tci-client-N`` id its adapter mints once per accepted socket and
    releases the same way (MOR-3821).

    Every other ingress has no teardown hook — HTTP params may even carry a
    ``session_id``, and nothing would ever hand its lease back — so its lease
    would be unreleasable and it gets no owner here.
    """
    tx_source = _STABLE_OWNER_SOURCES.get(source)
    if tx_source is None or not session_id:
        return None
    return TxOwner(tx_source, session_id)


def bind_managed_tx(
    radio: object, source: CommandSource, session_id: str | None
) -> ManagedTxApi | None:
    """Bind this ingress's managed TX facade; ``None`` if it cannot hold one.

    ``None`` covers two different findings that the caller must not conflate:
    an ingress with no stable owner (checked first, so the common path runs no
    backend code at all), and an unmanaged radio. On a managed rig the first is
    exactly the case :func:`refuse_key_without_owner` answers, because falling
    through to the raw ``set_ptt`` write there would key a managed rig with no
    lease, no owner and no watchdog.
    """
    owner = _stable_owner(source, session_id)
    if owner is None:
        return None
    return ManagedTxApi.bind(radio, owner)


def refuse_key_without_owner(
    radio: object, source: CommandSource, session_id: str | None
) -> bool:
    """Must this ingress be refused the KEY? Never asked about an unkey.

    ``True`` only where both halves hold: the radio publishes a supervisor, and
    the request carries no identity that supervisor could release later. Either
    half alone is not a refusal — an owned ingress keys through the supervisor,
    and an unmanaged rig (serial/USB Icom, Yaesu CAT, or rigctld-client —
    legacy, pending MOR-1219/MOR-1190) keeps the legacy write those backends
    still use.

    The owner test comes first so a managed websocket key never pays for the
    supervisor read, and a broken accessor cannot turn a perfectly keyable
    session into an error. When the read does happen it happens under
    :func:`resolve_supervisor`'s discipline: a failure propagates rather than
    reading as "unmanaged", so a broken backend denies the key instead of
    silently granting an unsupervised one.

    Callers must ask this only on the key path. An unkey refused for lacking an
    owner strands a keyed transmitter, which is strictly worse than the
    unsupervised de-key it would be preventing.
    """
    if _stable_owner(source, session_id) is not None:
        return False
    return resolve_supervisor(radio) is not None


class PttRouteOutcome(StrEnum):
    """How one routed PTT request ended."""

    APPLIED = "applied"
    NO_OWNER = "no_owner"
    DECLINED = "declined"


@dataclass(frozen=True, slots=True)
class PttRouteResult:
    """The typed answer of one :class:`SessionPttRoute` command.

    ``transition`` is the supervisor's answer when one was consulted;
    ``wrote_raw`` marks that this call itself wrote PTT on the raw legacy
    path, which is what a seat's own key-down bookkeeping keys off.
    """

    outcome: PttRouteOutcome
    transition: TxTransition | None = None
    wrote_raw: bool = False


class SessionPttRoute:
    """One ingress session's PTT route, remembering HOW its key was made.

    The raw-or-supervised decision is made ONCE, at key time (MOR-5666).
    Before this record it was re-decided at release time: a rigctld ``T 1``
    that landed while no supervisor was published keyed raw, and a ``T 0``
    sent after the arm published one was routed to the supervisor, which
    answered STALE for a lease the session never held and wrote nothing —
    the rig stayed keyed until its own TOT. An ingress that keyed raw
    releases raw: the unkey takes the same path the key took.

    MOR-1175 is intact: the raw OFF is written only for a key THIS session
    made itself. A session with no raw key outstanding gets exactly the
    supervised behaviour it always had, and a seat that never keyed writes
    nothing for a key it does not own.
    """

    def __init__(
        self, radio: object, source: CommandSource, session_id: str | None
    ) -> None:
        self._radio, self._source, self._session_id = radio, source, session_id
        self._raw_key_outstanding = False

    @property
    def raw_key_outstanding(self) -> bool:
        """This session's live key was written raw, below any supervisor."""
        return self._raw_key_outstanding

    async def key(self) -> PttRouteResult:
        """Key exactly as today, and remember when the write was raw."""
        managed = bind_managed_tx(self._radio, self._source, self._session_id)
        if managed is None:
            if refuse_key_without_owner(self._radio, self._source, self._session_id):
                return PttRouteResult(PttRouteOutcome.NO_OWNER)
            await cast(_LegacyPttRadio, self._radio).set_ptt(True)
            # Recorded only BELOW the successful write: a key that raised
            # never reached the rig and owes no release.
            self._raw_key_outstanding = True
            return PttRouteResult(PttRouteOutcome.APPLIED, wrote_raw=True)
        transition = await managed.set_ptt(True)
        if transition.outcome in _ROUTE_ACCEPTED:
            # The lease this key took carries its own release, so a raw OFF
            # is no longer this session's to write.
            self._raw_key_outstanding = False
            return PttRouteResult(PttRouteOutcome.APPLIED, transition)
        return PttRouteResult(PttRouteOutcome.DECLINED, transition)

    async def unkey(self) -> PttRouteResult:
        """Release the way the key was made; never refuse an unkey."""
        managed = bind_managed_tx(self._radio, self._source, self._session_id)
        if self._raw_key_outstanding:
            # The OFF goes the way the ON went. The supervised release is
            # still OFFERED afterwards — if the session somehow holds a lease
            # it is handed back — and its STALE answer for a lease this
            # session never held is then harmless. The write comes first: if
            # it raises, the key is still outstanding and the record stays.
            await cast(_LegacyPttRadio, self._radio).set_ptt(False)
            self._raw_key_outstanding = False
            transition: TxTransition | None = None
            if managed is not None:
                try:
                    transition = await managed.set_ptt(False)
                except Exception:
                    # The OFF is already on the wire; a failing bookkeeping
                    # offer must not turn this unkey into an error report.
                    logger.warning(
                        "managed TX release offer failed after a raw unkey "
                        "(source=%s, session_id=%r)",
                        self._source,
                        self._session_id,
                        exc_info=True,
                    )
            return PttRouteResult(PttRouteOutcome.APPLIED, transition, wrote_raw=True)
        if managed is None:
            await cast(_LegacyPttRadio, self._radio).set_ptt(False)
            return PttRouteResult(PttRouteOutcome.APPLIED, wrote_raw=True)
        transition = await managed.set_ptt(False)
        if transition.outcome in _ROUTE_ACCEPTED:
            return PttRouteResult(PttRouteOutcome.APPLIED, transition)
        return PttRouteResult(PttRouteOutcome.DECLINED, transition)
