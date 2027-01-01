"""Ephemeral controller currency beside the existing managed TX authority."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal, NotRequired, TypedDict, cast

logger = logging.getLogger(__name__)

_HEARTBEAT_GAP_LIMIT = 5
_LEASE_LAPSE_LIMIT = 5
#: Heartbeats come every 2 s. A lost one is resent after 1 s, so 3 s is a slow
#: link and more than this is a cut one.
LINK_GAP_S = 3.5
#: The heartbeat that ends a gap may be an old one, and so may those right behind
#: it. The first one this much later was sent after the cut.
LINK_DOUBT_S = 1.5


class HandledHeartbeatTrace(TypedDict):
    generation: int
    handled_heartbeat_gaps_ms: list[int]
    last_heartbeat_age_ms: int | None


class ControllerLeaseLapse(HandledHeartbeatTrace):
    reason: str


class ControllerHeartbeatTrace(TypedDict):
    active: HandledHeartbeatTrace | None
    recent_lapses: list[ControllerLeaseLapse]


@dataclass(slots=True)
class _HeartbeatTrace:
    generation: int
    last_handled_at: float | None = None
    gaps_ms: deque[int] = field(
        default_factory=lambda: deque(maxlen=_HEARTBEAT_GAP_LIMIT)
    )
    #: When a heartbeat ended a gap; ``None`` once a later one proved the link.
    doubt_since: float | None = None

    def record(self, now: float) -> None:
        age = self.age_ms(now)
        if age is not None:
            self.gaps_ms.append(age)
        if self.in_gap(now):
            self.doubt_since = now
        elif self.doubt_since is not None and now - self.doubt_since >= LINK_DOUBT_S:
            self.doubt_since = None
        self.last_handled_at = now

    def in_gap(self, now: float) -> bool:
        last = self.last_handled_at
        return last is not None and now - last > LINK_GAP_S

    def age_ms(self, now: float) -> int | None:
        if self.last_handled_at is None:
            return None
        return round((now - self.last_handled_at) * 1000)

    def snapshot(self, now: float) -> HandledHeartbeatTrace:
        return {
            "generation": self.generation,
            "handled_heartbeat_gaps_ms": list(self.gaps_ms),
            "last_heartbeat_age_ms": self.age_ms(now),
        }


class ControllerError(PermissionError):
    def __init__(self, code: str, status: int = 403) -> None:
        self.code = code
        self.status = status
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class ControllerTicket:
    authority: ControllerAuthority = field(repr=False)
    generation: int
    remote: bool
    session_id: str | None = None
    primary: bool = False
    # Managed-TX owner of the multi-client session this ticket belongs to;
    # ``None`` for the exclusive grant and for sessionless clients.
    tx_owner: str | None = None


@dataclass(slots=True)
class _Session:
    """One multi-client session: correlation for TX ownership, not identity."""

    key: str
    deadline: float
    heartbeat_trace: _HeartbeatTrace
    primary: ControllerTicket | None = None
    channels: dict[ControllerTicket, Callable[[], None]] = field(default_factory=dict)
    # Peer IP that opened the session (MOR-3557); ``None`` when unknown.
    client: str | None = None


_current: ContextVar[ControllerTicket | None] = ContextVar("controller", default=None)
#: Whether the link was in doubt when the request being handled was received.
received_in_doubt: ContextVar[bool] = ContextVar("received_in_doubt", default=False)


@contextmanager
def without_controller_ticket() -> Iterator[None]:
    """Run with no ambient controller ticket.

    A task that outlives its creating HTTP request must not start with
    that request's ticket: after a revoke ``capture()`` would keep
    returning the stale one.
    """
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)


class ControllerStatus(TypedDict):
    protocol_version: Literal[1]
    mode: Literal["local", "remote"]
    ptt_style: Literal["latch", "momentary"]
    state: str
    generation: int
    ttl_ms: int
    heartbeat_ms: int
    remaining_ms: int
    heartbeat_trace: NotRequired[ControllerHeartbeatTrace]


def _decode_handled_heartbeat_trace(value: object) -> HandledHeartbeatTrace | None:
    match value:
        case {
            "generation": int(generation),
            "handled_heartbeat_gaps_ms": list(gaps),
            "last_heartbeat_age_ms": age,
        }:
            if (
                type(generation) is int
                and generation >= 0
                and all(type(gap) is int and gap >= 0 for gap in gaps)
                and (age is None or (type(age) is int and age >= 0))
            ):
                return {
                    "generation": generation,
                    "handled_heartbeat_gaps_ms": list(gaps),
                    "last_heartbeat_age_ms": age,
                }
    return None


def decode_controller_heartbeat_trace(
    document: object,
) -> ControllerHeartbeatTrace | None:
    """Read the optional status field, ignoring unknown keys and reason values."""
    match document:
        case {"heartbeat_trace": {"active": active, "recent_lapses": list(lapses)}}:
            decoded_active = _decode_handled_heartbeat_trace(active)
            if active is not None and decoded_active is None:
                return None
            decoded_lapses: list[ControllerLeaseLapse] = []
            for lapse in lapses:
                match lapse:
                    case {"reason": str(reason)}:
                        trace = _decode_handled_heartbeat_trace(lapse)
                        if trace is None:
                            return None
                        decoded_lapses.append({**trace, "reason": reason})
                    case _:
                        return None
            return {"active": decoded_active, "recent_lapses": decoded_lapses}
    return None


class ControllerAuthority:
    """Controller currency in two modes.

    ``local`` (the default) is multi-session: every ``acquire`` opens its own
    session, keyed by a random correlation key (anyone may obtain one; it
    authenticates nobody). A session's expiry or primary loss fences that
    session only: its channels close and ``release_session`` releases the
    transmitter it holds. Sessionless local clients keep their old semantics.
    ``remote`` is the exclusive single-grant mode.
    """

    TTL_MS = 6000
    HEARTBEAT_MS = 2000
    # MOR-3557: live local-mode sessions one client IP may hold. A gateway puts
    # every remote device behind one IP, so this is a bound on a runaway client,
    # not a per-device quota. Each session bounds its own channels (the
    # ConnectionManager per-channel cap), so this also bounds total channels.
    MAX_SESSIONS_PER_CLIENT = 32

    def __init__(
        self,
        *,
        ready: Callable[[], bool],
        cleanup: Callable[[], Awaitable[None]],
        clock: Callable[[], float] = time.monotonic,
        tx_ready: Callable[[], bool] = lambda: True,
        release_session: Callable[[str], Awaitable[object]] | None = None,
        max_sessions_per_client: int = MAX_SESSIONS_PER_CLIENT,
    ) -> None:
        if max_sessions_per_client < 1:
            raise ValueError("max_sessions_per_client must be >= 1")
        self._max_sessions_per_client = max_sessions_per_client
        self._ready = ready
        self._cleanup = cleanup
        self._clock = clock
        self._tx_ready = tx_ready
        self._release_session = release_session
        self._sessions: dict[str, _Session] = {}
        self._session_watchdog: asyncio.Task[None] | None = None
        self._session_fences: set[asyncio.Future[object]] = set()
        self.mode: Literal["local", "remote"] = "local"
        self.generation = 0
        self._state = "idle"
        self._key: str | None = None
        self._deadline = 0.0
        self._exclusive_heartbeat_trace: _HeartbeatTrace | None = None
        self._recent_lapses: deque[ControllerLeaseLapse] = deque(
            maxlen=_LEASE_LAPSE_LIMIT
        )
        self._primary: ControllerTicket | None = None
        self._channels: dict[ControllerTicket, Callable[[], None]] = {}
        self._revocation: asyncio.Task[None] | None = None
        self._watchdog: asyncio.Task[None] | None = None
        self._taking_back = False
        self._controls: dict[str, ControllerTicket] = {}
        self._audio: tuple[ControllerTicket, object, str | None] | None = None
        self._audio_revoking = False
        #: Last currency a marked remote-TX stream served; the tuple never
        #: repeats, so the slot is never cleared.
        self._remote_tx_served: tuple[int, int, str] | None = None

    def _expire(self) -> None:
        if self._key is not None and self._clock() >= self._deadline:
            self.revoke(reason="expired")
        now = self._clock()
        for owner in [o for o, s in self._sessions.items() if now >= s.deadline]:
            self._end_session(owner, reason="expired")

    def _record_lapse(self, trace: _HeartbeatTrace, reason: str) -> None:
        self._recent_lapses.append({**trace.snapshot(self._clock()), "reason": reason})

    def _end_session(self, owner: str, *, reason: str = "revoked") -> None:
        """Fence one session synchronously, then release the TX it holds."""
        session = self._sessions.pop(owner, None)
        if session is None:
            return
        self._record_lapse(session.heartbeat_trace, reason)
        watchdog = self._session_watchdog
        if (
            not self._sessions
            and watchdog is not None
            and watchdog is not asyncio.current_task()
        ):
            self._session_watchdog = None
            watchdog.cancel()
        for close in tuple(session.channels.values()):
            try:
                close()
            except Exception:
                pass
        if self._release_session is not None:
            fence = asyncio.ensure_future(self._release_session(owner))
            self._session_fences.add(fence)
            fence.add_done_callback(self._session_fences.discard)
            fence.add_done_callback(self._log_failed_release)

    def _is_ready(self) -> bool:
        try:
            return self._ready() is True
        except Exception:
            return False

    def status(
        self, *, momentary_only: bool = False, key: str | None = None
    ) -> ControllerStatus:
        grant = self.credential(key) if key is not None else None
        self._expire()
        if self._state == "blocked" and self._is_ready():
            self._state = "idle"
        active_trace = None
        if grant is not None and grant.generation == self.generation:
            if grant.tx_owner is None:
                active_trace = self._exclusive_heartbeat_trace
            elif (session := self._sessions.get(grant.tx_owner)) is not None:
                active_trace = session.heartbeat_trace
        return {
            "protocol_version": 1,
            "mode": self.mode,
            "ptt_style": "momentary"
            if momentary_only or self.mode == "remote"
            else "latch",
            "state": self._state,
            "generation": self.generation,
            "ttl_ms": self.TTL_MS,
            "heartbeat_ms": self.HEARTBEAT_MS,
            "remaining_ms": max(0, int((self._deadline - self._clock()) * 1000))
            if self._key is not None
            else 0,
            "heartbeat_trace": {
                "active": active_trace.snapshot(self._clock())
                if active_trace
                else None,
                "recent_lapses": [
                    {
                        **lapse,
                        "handled_heartbeat_gaps_ms": list(
                            lapse["handled_heartbeat_gaps_ms"]
                        ),
                    }
                    for lapse in self._recent_lapses
                ],
            },
        }

    async def set_mode(self, mode: str) -> None:
        if mode not in ("local", "remote"):
            raise ControllerError("invalid_request", 400)
        if self._taking_back:
            raise ControllerError("controller_busy", 409)
        if mode == self.mode and self._state != "blocked":
            return
        if mode == "local" and self.mode == "remote":
            self._taking_back = True
            try:
                if self._state != "blocked":
                    self.revoke(reason="mode_changed")
                await self.settle()
                if not self._is_ready():
                    raise ControllerError("controller_not_ready", 503)
                self.generation += 1
                self.mode = "local"
                self._state = "idle"
            finally:
                self._taking_back = False
            return
        if not self._is_ready():
            raise ControllerError("controller_not_ready", 503)
        for owner in tuple(self._sessions):
            self._end_session(owner, reason="mode_changed")
        self.generation += 1
        self.mode = cast(Literal["local", "remote"], mode)
        self._state = "idle"

    def acquire(self, kind: str, client: str | None = None) -> dict[str, object]:
        self._expire()
        if kind not in ("browser", "pro"):
            raise ControllerError("invalid_request", 400)
        if self.mode == "local":
            return self._open_session(client)
        if self._taking_back or self._state in ("held", "revoking"):
            raise ControllerError("controller_busy", 409)
        if not self._is_ready():
            raise ControllerError("controller_not_ready", 503)
        self.generation += 1
        self._key = secrets.token_hex(32)
        self._deadline = self._clock() + self.TTL_MS / 1000
        self._exclusive_heartbeat_trace = _HeartbeatTrace(self.generation)
        self._state = "held"
        self._watchdog = asyncio.create_task(self._watch(self.generation))
        return {
            "controller_key": self._key,
            "generation": self.generation,
            "ttl_ms": self.TTL_MS,
            "heartbeat_ms": self.HEARTBEAT_MS,
        }

    def _open_session(self, client: str | None) -> dict[str, object]:
        # MOR-3557: refuse the NEW session at the cap; never end an existing
        # one, so the TX holder's session is untouched.
        if client is not None and (
            sum(1 for s in self._sessions.values() if s.client == client)
            >= self._max_sessions_per_client
        ):
            raise ControllerError("controller_session_limit", 429)
        # Not sequential: an owner is never accepted from a client, and a
        # guessable one would invite trying.
        owner = f"controller-session-{secrets.token_hex(8)}"
        key = secrets.token_hex(32)
        self._sessions[owner] = _Session(
            key,
            self._clock() + self.TTL_MS / 1000,
            _HeartbeatTrace(self.generation),
            client=client,
        )
        if self._session_watchdog is None or self._session_watchdog.done():
            self._session_watchdog = asyncio.create_task(self._watch_sessions())
        return {
            "controller_key": key,
            "generation": self.generation,
            "ttl_ms": self.TTL_MS,
            "heartbeat_ms": self.HEARTBEAT_MS,
        }

    def credential(self, key: object) -> ControllerTicket:
        self._expire()
        if not (type(key) is str and len(key) == 64 and key.isascii()):
            raise ControllerError("controller_invalid")
        if self.mode == "local":
            for owner, session in self._sessions.items():
                if secrets.compare_digest(key, session.key):
                    return ControllerTicket(
                        self, self.generation, False, tx_owner=owner
                    )
            raise ControllerError("controller_invalid")
        if not (
            self._key is not None
            and self._state == "held"
            and secrets.compare_digest(key, self._key)
        ):
            raise ControllerError("controller_invalid")
        return ControllerTicket(self, self.generation, True)

    def channel_ticket(self, key: object) -> ControllerTicket:
        """Distinct non-primary ticket for one channel on an existing key.

        Liveness only (the ``credential`` check): never primary, never
        requires or installs a primary, and never revokes, detaches, or
        ends anything — so two channels on one key stay independent.
        Each ticket is a distinct dict key, where the shared
        ``credential`` value would collide and one channel's detach would
        drop the other's lifecycle entry.
        """
        grant = self.credential(key)
        return ControllerTicket(
            self,
            grant.generation,
            grant.remote,
            f"channel-{secrets.token_hex(8)}",
            False,
            grant.tx_owner,
        )

    def attach(self, key: object, role: str, session_id: str) -> ControllerTicket:
        grant = self.credential(key)
        if role not in ("primary", "auxiliary"):
            raise ControllerError("invalid_request", 400)
        primary = role == "primary"
        session = None if grant.tx_owner is None else self._sessions[grant.tx_owner]
        current = self._primary if session is None else session.primary
        if not primary and current is None:
            raise ControllerError("controller_primary_required")
        if primary and current is not None:
            raise ControllerError("controller_busy", 409)
        ticket = ControllerTicket(
            self, grant.generation, grant.remote, session_id, primary, grant.tx_owner
        )
        if primary:
            if session is None:
                self._primary = ticket
            else:
                session.primary = ticket
        return ticket

    def capture(self) -> ControllerTicket:
        ticket = _current.get()
        if ticket is None or ticket.authority is not self:
            ticket = ControllerTicket(self, self.generation, False)
        self.validate(ticket)
        if ticket.remote and self._primary is None:
            raise ControllerError("controller_primary_required")
        return ticket

    @contextmanager
    def bind(self, ticket: ControllerTicket) -> Iterator[None]:
        self.validate(ticket)
        token = _current.set(ticket)
        try:
            yield
        finally:
            _current.reset(token)

    def validate(self, ticket: ControllerTicket) -> None:
        self._expire()
        if not (
            ticket.authority is self
            and ticket.generation == self.generation
            and (
                (
                    not ticket.remote
                    and self.mode == "local"
                    and (ticket.tx_owner is None or ticket.tx_owner in self._sessions)
                )
                or (
                    ticket.remote
                    and self.mode == "remote"
                    and self._state == "held"
                    and self._key is not None
                )
            )
        ):
            raise ControllerError("controller_invalid")

    def heartbeat(self, ticket: ControllerTicket) -> dict[str, object]:
        self.validate(ticket)
        session = None if ticket.tx_owner is None else self._sessions[ticket.tx_owner]
        primary = self._primary if session is None else session.primary
        if not ticket.primary or ticket is not primary:
            raise ControllerError("controller_primary_required")
        now = self._clock()
        deadline = now + self.TTL_MS / 1000
        if session is None:
            self._deadline = deadline
            trace = self._exclusive_heartbeat_trace
        else:
            session.deadline = deadline
            trace = session.heartbeat_trace
        if trace is not None:
            trace.record(now)
        return {"type": "controller_heartbeat", "generation": self.generation}

    def is_session_owner(self, owner: str | None) -> bool:
        """Whether ``owner`` is the TX owner of a live multi-client session."""
        return owner is not None and owner in self._sessions

    def validate_positive(self, ticket: ControllerTicket) -> None:
        self.validate(ticket)
        if ticket.remote:
            try:
                ready = not self._audio_revoking and self._tx_ready() is True
            except Exception:
                ready = False
            if not ready:
                raise ControllerError("controller_not_ready", 503)

    def link_in_doubt(self, ticket: ControllerTicket | None = None) -> bool:
        """Whether what this lease (default: the ambient one) sends may be old.

        True in a heartbeat gap, and after it until a heartbeat proves the
        link: what waited in the network arrives in one burst (MOR-6805).
        A ticket without a lease sends no heartbeats and is never in doubt.
        """
        if ticket is None:
            ticket = _current.get()
        if ticket is None or ticket.authority is not self:
            return False
        if ticket.tx_owner is not None:
            session = self._sessions.get(ticket.tx_owner)
            trace = None if session is None else session.heartbeat_trace
        else:
            trace = self._exclusive_heartbeat_trace if ticket.remote else None
        return trace is not None and (
            trace.doubt_since is not None or trace.in_gap(self._clock())
        )

    def add_channel(self, ticket: ControllerTicket, close: Callable[[], None]) -> None:
        self.validate(ticket)
        if ticket.tx_owner is None:
            self._channels[ticket] = close
        else:
            self._sessions[ticket.tx_owner].channels[ticket] = close

    def register_control(self, ticket: ControllerTicket) -> None:
        self.validate(ticket)
        if ticket.session_id is None:
            raise ControllerError("controller_invalid")
        self._controls[ticket.session_id] = ticket

    def control_session_ids(self, ticket: ControllerTicket) -> list[str]:
        """Registration ids of the live control channels of *ticket*'s side.

        A session's control channels attach with one label each: the
        primary and every auxiliary control channel (the browser runs as
        an auxiliary when a native controller holds the primary). An
        auxiliary data channel (audio, scope) shares the session but
        carries a different label. This lists the labels of the primary
        and the session's registered channels, so a targeted
        notification reaches every control channel of the session; the
        server's session-queue registry filters out labels that never
        registered. Empty when the ticket's side has no live primary:
        the session expired or was released, the control channels
        detached, or the ticket is the sessionless ambient one.
        """
        self.validate(ticket)
        tickets: list[ControllerTicket] = []
        if ticket.tx_owner is not None:
            session = self._sessions.get(ticket.tx_owner)
            if session is None:
                return []
            if session.primary is not None:
                tickets.append(session.primary)
            tickets.extend(session.channels)
        else:
            if self._primary is not None:
                tickets.append(self._primary)
            tickets.extend(self._channels)
        return list(
            dict.fromkeys(t.session_id for t in tickets if t.session_id is not None)
        )

    @property
    def remote_tx_served_currency(self) -> tuple[int, int, str] | None:
        """Currency a marked remote-TX stream last served, if any."""
        return self._remote_tx_served

    @remote_tx_served_currency.setter
    def remote_tx_served_currency(self, value: tuple[int, int, str]) -> None:
        self._remote_tx_served = value

    def claim_audio(self, ticket: ControllerTicket, source: object) -> None:
        self.validate(ticket)
        if self._audio is not None and self._audio[1] is not source:
            raise ControllerError("controller_audio_busy", 409)
        if self._audio_revoking:
            raise ControllerError("controller_audio_busy", 409)
        self._audio = (ticket, source, None)

    def audio_matches(
        self, ticket: ControllerTicket, source: object, owner: str
    ) -> bool:
        self.validate(ticket)
        control = self._controls.get(owner)
        audio = self._audio
        if (
            self._audio_revoking
            or control is None
            or audio is None
            or audio[:2] != (ticket, source)
        ):
            return False
        self.validate(control)
        if audio[2] is not None and audio[2] != owner:
            return False
        self._audio = (ticket, source, owner)
        return True

    def fence_audio(self, ticket: ControllerTicket, source: object) -> bool:
        if (
            self._audio_revoking
            or self._audio is None
            or self._audio[:2] != (ticket, source)
        ):
            return False
        self._audio_revoking = True
        try:
            self.validate(ticket)
        except ControllerError:
            return False
        return True

    def release_audio(self, ticket: ControllerTicket, source: object) -> bool:
        audio = self._audio
        if audio is None or audio[:2] != (ticket, source):
            return False
        self._audio = None
        self._audio_revoking = False
        try:
            self.validate(ticket)
        except ControllerError:
            return False
        return True

    def detach(self, ticket: ControllerTicket) -> None:
        self._channels.pop(ticket, None)
        if ticket.tx_owner is not None:
            session = self._sessions.get(ticket.tx_owner)
            if session is not None:
                session.channels.pop(ticket, None)
                if ticket is session.primary:
                    self._end_session(ticket.tx_owner, reason="primary_detached")
            return
        session_id = ticket.session_id
        if session_id is not None and self._controls.get(session_id) is ticket:
            self._controls.pop(session_id)
        if ticket is self._primary:
            self.revoke(reason="primary_detached")

    def disconnect_control(self, session_id: str) -> None:
        ticket = self._controls.get(session_id)
        if ticket is not None:
            self.detach(ticket)

    async def release(self, key: object) -> None:
        ticket = self.credential(key)
        if ticket.tx_owner is not None:
            self._end_session(ticket.tx_owner, reason="released")
        else:
            self.revoke(reason="released")
        await self.settle()

    def revoke(self, *, reason: str = "revoked") -> None:
        """Fence synchronously; socket and TX cleanup stay owned until settled."""
        if self.mode == "local":
            self.generation += 1
            for owner in tuple(self._sessions):
                self._end_session(owner, reason=reason)
            return
        if self._state == "revoking":
            return
        if self._state == "idle" and self._key is None:
            return
        trace, self._exclusive_heartbeat_trace = self._exclusive_heartbeat_trace, None
        if trace is not None:
            self._record_lapse(trace, reason)
        self.generation += 1
        self._key = None
        self._primary = None
        self._controls.clear()
        self._audio = None
        self._audio_revoking = False
        self._state = "revoking"
        channels, self._channels = self._channels, {}
        watchdog, self._watchdog = self._watchdog, None
        if watchdog is not None and watchdog is not asyncio.current_task():
            watchdog.cancel()

        async def cleanup() -> None:
            safe = False
            try:
                for close in channels.values():
                    try:
                        close()
                    except Exception:
                        pass
                await self._cleanup()
                safe = self._is_ready()
            finally:
                self._state = "idle" if safe else "blocked"

        self._revocation = asyncio.create_task(cleanup())
        self._revocation.add_done_callback(self._consume_cleanup)

    @staticmethod
    def _log_failed_release(fence: asyncio.Future[Any]) -> None:
        if not fence.cancelled() and (error := fence.exception()) is not None:
            logger.warning("controller session TX release failed", exc_info=error)

    @staticmethod
    def _consume_cleanup(task: asyncio.Future[Any]) -> None:
        if not task.cancelled():
            task.exception()

    async def settle(self) -> None:
        if self._revocation is not None:
            await asyncio.shield(self._revocation)
        if self._session_fences:
            await asyncio.gather(
                *(asyncio.shield(fence) for fence in tuple(self._session_fences)),
                return_exceptions=True,
            )

    async def _watch(self, generation: int) -> None:
        while generation == self.generation:
            await self._sleep_until(self._deadline)
            self._expire()

    async def _watch_sessions(self) -> None:
        while self._sessions:
            await self._sleep_until(min(s.deadline for s in self._sessions.values()))
            self._expire()

    async def _sleep_until(self, deadline: float) -> None:
        """Wait for the next check: at the deadline, or sooner on the usual beat.

        A fixed beat alone ended a vanished client up to 2 s late, and the key it
        held stayed on the air until then (MOR-6997).
        """
        left = max(0.0, deadline - self._clock())
        await asyncio.sleep(min(left, self.HEARTBEAT_MS / 1000))
