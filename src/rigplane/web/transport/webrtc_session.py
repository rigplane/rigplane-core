"""Stateless SDP-exchange entrypoint + ICE trickle for the WebRTC transport.

This is the *answerer* side of a stand-alone / lab WebRTC session. It does
**no** Tower signaling — the broker path is
A3 / pro. The flow here is a plain HTTP SDP exchange used to drive and test
the A2.1 connection class + the A2.2 multi-channel set against the real
handlers.

Negotiation contract (one ``RTCPeerConnection`` per peer):

* The offerer creates the K5 channel set
  (:data:`~rigplane.web.channel_attach.DATA_CHANNELS`: ``control`` and
  ``api`` ordered/reliable; ``scope`` and ``audio`` lossy for binary frames,
  each with its reliable ordered ``*-text`` companion for text frames)
  exactly as the factories configure them, then POSTs its SDP offer.
* :meth:`WebRtcSessionManager.negotiate` creates the answerer
  ``RTCPeerConnection``, registers an ``on("datachannel")`` callback that wraps
  each inbound channel — a split kind's two channels paired into one — in
  :class:`WebRtcDataChannelConnection` (the A2.1 seam) and serves it — by
  kind — through the single shared attach path
  (``WebServer.attach_client_channel``): the same ticket, handlers, caps,
  supervision and cleanup the WebSocket lane uses. Each channel's first text
  frame must be the attach frame; without it the channel closes. Then
  ``setRemoteDescription`` → ``createAnswer`` → ``setLocalDescription`` and
  returns the answer SDP plus a session id.
* Unlike the scaffold, the peer connection is **kept alive** for the session;
  the handler tasks run until the PC closes. :meth:`close_all` tears every
  live session down (used on server shutdown).

ICE trickle: :meth:`add_ice_candidate` accepts a trickled candidate for a
known session id (the minimal sane contract — a POST keyed by session id).
Server→client trickle is not needed for the local/lab exchange: aiortc
gathers candidates synchronously into the SDP answer, so the answer already
carries the server's candidates.

``aiortc`` is optional (the ``[webrtc]`` extra). This module imports it lazily
so importing the module never fails; :func:`webrtc_available` reports
availability and the HTTP layer degrades to a clean "unavailable" response.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Final, Literal

from ...runtime.controller_authority import ControllerError  # noqa: TID251
from ...ws import WS_OP_TEXT  # noqa: TID251
from ..channel_attach import (  # noqa: TID251
    ATTACH_ACK_KINDS,
    RIGCTL_VERSIONS,
    ChannelKind,
    ClientChannelParams,
    RigctlAttachErrorCode,
    RigctlAttachErrorV1,
    data_channel_spec,
)
from .peer_link import PeerLink
from .webrtc_contract import (  # noqa: TID251
    IceCandidateInit,
    WebRtcAnswer,
    WebRtcSessionEnded,
    WebRtcSessionEndReason,
)
from .webrtc import (  # noqa: TID251
    WebRtcDataChannelConnection,
    webrtc_available,
)

if TYPE_CHECKING:
    from aiortc import (  # type: ignore[import-not-found]
        RTCDataChannel,
        RTCPeerConnection,
    )

    from ...radio_protocol import Radio
    from ..server import WebServer  # noqa: TID251
    from .ice_gathering import IceGatheringPolicy, IceServer, TurnFailureReason  # noqa: TID251

__all__ = [
    "WebRtcSessionError",
    "WebRtcSessionManager",
    "webrtc_available",
]

logger = logging.getLogger(__name__)

_INSTALL_HINT: Final = "WebRTC backend unavailable; install rigplane[webrtc]."

# A data channel that never sends its attach frame is closed after this;
# a split kind's half whose partner never arrives is closed after it too.
_ATTACH_TIMEOUT_S: Final = 5.0
_AUDIO_SUPERSESSION_TIMEOUT_S: Final = 5.0

# How often a scope/audio attach that arrived before its session's
# control attach is re-checked (K5: held, never closed, until control
# attaches or the attach bound passes).
_EARLY_ATTACH_RECHECK_S: Final = 0.05

#: How often the peer's DTLS packet counters are folded into its break
#: memory (MOR-6982): about ten samples a second.
_LINK_SAMPLE_INTERVAL_S: Final = 0.1


class WebRtcSessionError(RuntimeError):
    """Raised when a session operation fails (bad SDP, unknown session)."""


@dataclass
class _AudioAttachment:
    task: asyncio.Task[None]
    # Consumer slot, None until an ``audio_start`` places it: True for the
    # browser window, False for the companion's audio bridge.
    window: bool | None = None
    superseded: bool = False


class _Session:
    """One live peer: its ``RTCPeerConnection`` plus spawned handler tasks.

    The session also owns the in-flight ``negotiate()`` task and the
    shielded ICE-gather calls it started (MOR-4671): closing while the
    gather is still running cancels the negotiate first and settles the
    gather before ``pc.close()``, so no orphaned aiortc/aioice task or
    retry timer ever fails unretrieved after the close.
    """

    def __init__(
        self,
        pc: RTCPeerConnection,
        *,
        correlation_id: str | None = None,
        server: WebServer | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.pc = pc
        self.correlation_id = correlation_id
        self.ever_connected = False
        self._server = server
        self._now = now
        self._close_reason: WebRtcSessionEndReason | None = None
        self._ended_emitted = False
        #: The peer's link-break memory (MOR-6982), shared by all channels
        #: of the peer.
        self.peer_link = PeerLink()
        self.tasks: set[asyncio.Task[None]] = set()
        # The task currently running ``negotiate()`` for this peer, if any:
        # it drives ``setLocalDescription`` (and its ICE gather) and must be
        # cancelled before the pc closes, or aiortc schedules its
        # fire-and-forget ``__connect`` on a closed pc.
        self.negotiate_task: asyncio.Task[Any] | None = None
        # Shielded inner gather calls started under this peer's negotiate
        # (registered by the gathering hook): the close awaits them before
        # ``pc.close()`` so no STUN retry timer fires on a closed transport.
        self.gather_inflight: set[asyncio.Task[Any]] = set()
        # Each attachment tracks its own owners, even when siblings share a key.
        self.controller_owners: dict[WebRtcDataChannelConnection, set[str]] = {}
        # MOR-4676: the peer's audio attachments, so the fence ends the
        # peer's audio sender even when it holds no controller owner
        # (remote mode mints ownerless tickets, leaving the owner sets
        # empty and the fence with no session to end).
        self.audio_attachments: dict[WebRtcDataChannelConnection, _AudioAttachment] = {}
        self.primary_controls: set[WebRtcDataChannelConnection] = set()
        # The split-kind half (scope/audio) waiting for its partner, at most
        # ONE per (kind, carriage); it already queues its frames.
        self.unpaired: dict[tuple[str, str], WebRtcDataChannelConnection] = {}
        # The peer's lossy channels (audio, scope): one send budget for all.
        self.media_channels: list[RTCDataChannel] = []

    async def start_audio(
        self,
        conn: WebRtcDataChannelConnection,
        direction: Literal["rx", "tx"],
        identity: str | None,
    ) -> None:
        """Place an attachment in its consumer slot and retire earlier ones there.

        The window sends a ``client_id`` with its RX start; the companion's
        audio bridge sends none, and it starts RX before TX. So a TX start on
        an attachment with no slot yet is the window's. The id's value is not
        compared: a reloaded window sends a new one, and its earlier
        attachment may still hold the TX audio claim.
        """
        current = self.audio_attachments[conn]
        # An aborted channel can still have a queued start to read.
        if current.superseded:
            raise EOFError("audio attachment superseded")
        if direction == "rx":
            current.window = identity is not None
        elif current.window is None:
            current.window = True
        retiring: list[asyncio.Task[None]] = []
        for old_conn, old in self.audio_attachments.items():
            if old_conn is conn or old.window is not current.window:
                continue
            # Include attachments already retiring: an overlapping restart
            # must wait for the earlier TX claim too.
            retiring.append(old.task)
            if not old.superseded:
                old.superseded = True
                old_conn.abort()
        if retiring:
            # Normal teardown releases the RX subscription and the TX claim;
            # wait for it before this reader handles its next message.
            _, pending = await asyncio.wait(
                retiring, timeout=_AUDIO_SUPERSESSION_TIMEOUT_S
            )
            if pending:
                logger.warning(
                    "WebRTC: superseded audio attachment still running after %.0f s",
                    _AUDIO_SUPERSESSION_TIMEOUT_S,
                )
        if current.superseded:
            raise EOFError("audio attachment superseded")

    async def close(
        self, reason: WebRtcSessionEndReason = WebRtcSessionEndReason.CLOSE_REQUESTED
    ) -> None:
        if self._close_reason is None:
            self._close_reason = reason
        current = asyncio.current_task()
        negotiate = self.negotiate_task
        self.negotiate_task = None
        pending: list[asyncio.Task[Any]] = [
            task for task in self.tasks if task is not current
        ]
        if negotiate is not None and negotiate is not current:
            pending.append(negotiate)
        for task in pending:
            task.cancel()
        for task in pending:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        # Settle the shielded gather calls the cancelled negotiate left
        # behind (bounded by the gather cap): their wait owns the STUN/TURN
        # grandchildren, so awaiting them retrieves every late failure
        # instead of leaving "never retrieved" noise. Only then close the
        # pc, so no retry timer fires on a closed transport (MOR-4671).
        # The whole tail runs shielded: a caller cancelled here (an HTTP
        # close raced by server shutdown, which already removed this session
        # from the registry) must not leave the peer half torn down — the
        # teardown runs on in order, then the cancellation is re-raised.
        settle = asyncio.ensure_future(
            self._settle_gather_and_close(tuple(self.gather_inflight))
        )
        try:
            await asyncio.shield(settle)
        except asyncio.CancelledError:
            await settle
            raise

    async def _settle_gather_and_close(
        self, inflight: tuple[asyncio.Task[Any], ...]
    ) -> None:
        """Await the live gather calls, then close the peer connection."""
        if inflight:
            await asyncio.gather(*inflight, return_exceptions=True)
        # Shielded: aiortc resolves its internal "closed" future only at the
        # end of pc teardown, so a cancel landing here would poison every
        # later ``pc.close()`` await (MOR-1431). The shielded teardown still
        # runs to completion; the CancelledError is re-raised afterwards.
        await asyncio.shield(self.pc.close())
        if (
            self.correlation_id is not None
            and self._server is not None
            and not self._ended_emitted
        ):
            self._ended_emitted = True
            assert self._close_reason is not None
            self._server.broadcast_event(
                "webrtc_session_ended",
                WebRtcSessionEnded(
                    correlation_id=self.correlation_id,
                    ended_at=int(self._now()),
                    reason=self._close_reason.value,
                    ever_connected=self.ever_connected,
                    path="unknown",
                ).to_json(),
            )


def _dtls_packet_counters(pc: Any) -> tuple[int, int] | None:
    """``(packetsReceived, packetsSent)`` of the peer's DTLS transport.

    ``None`` while unknown (no SCTP yet, or an aiortc without the
    counters): the sampler skips the round and judges nothing. aiortc
    1.14 has no public per-transport packet counters —
    ``RTCPeerConnection.getStats()`` is RTP-only and empty on a
    data-channel link — so this reads the read-only private
    ``RTCDtlsTransport._get_stats()`` report through the public
    ``pc.sctp.transport`` path. No monkeypatching, no writes.
    """
    try:
        sctp = pc.sctp
        dtls = sctp.transport if sctp is not None else None
        report = dtls._get_stats() if dtls is not None else None  # noqa: SLF001
    except Exception:  # noqa: BLE001 - a counter read never breaks the session
        return None
    if report is None:
        return None
    try:
        entries = list(report.values())
    except Exception:  # noqa: BLE001 - never break the session on stats shape
        return None
    for entry in entries:
        if getattr(entry, "type", None) != "transport":
            continue
        received = getattr(entry, "packetsReceived", None)
        sent = getattr(entry, "packetsSent", None)
        if type(received) is int and type(sent) is int:
            return received, sent
    return None


async def _sample_peer_link(session: _Session) -> None:
    """Fold the peer's DTLS counters into its break memory, ten times a second.

    One task per session, owned by the session: it ends with it.
    """
    while True:
        await asyncio.sleep(_LINK_SAMPLE_INTERVAL_S)
        counters = _dtls_packet_counters(session.pc)
        if counters is not None:
            session.peer_link.sample(*counters)


class WebRtcSessionManager:
    """Stateless-per-request SDP exchange that keeps live sessions.

    "Stateless" is from the *client's* perspective: each offer fully describes
    its session and gets one answer back. The manager itself holds the live
    ``RTCPeerConnection`` set so it can route trickled ICE and tear sessions
    down on shutdown.
    """

    def __init__(
        self,
        radio: "Radio | None",
        server: "WebServer | None",
        radio_model: str,
        *,
        gather_policy: "IceGatheringPolicy | None" = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._radio = radio
        self._server = server
        self._radio_model = radio_model
        self._gather_policy = gather_policy
        self._now = now
        self._sessions: dict[str, _Session] = {}
        # Process-wide, installed once: the hooks read each negotiation's
        # policy from a ContextVar, so concurrent negotiations stay separate.
        from .ice_gathering import install_ice_gathering_policy  # noqa: TID251

        install_ice_gathering_policy()

    async def negotiate(
        self,
        offer_sdp: str,
        offer_type: str,
        ice_servers: list[IceServer] | None = None,
        *,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """Process an SDP offer and return the :class:`WebRtcAnswer` wire body.

        ``ice_servers`` carries the client's STUN/TURN servers (``None`` or
        ``[]`` means host-only gathering with an explicit empty
        configuration). Gathering runs under the manager's gathering policy
        and is bounded at ``GATHER_TIMEOUT_S`` total: candidates found by
        then are used and the answer is produced from them.

        Raises :class:`WebRtcSessionError` if WebRTC is unavailable or the SDP
        cannot be processed.
        """
        if not webrtc_available():
            raise WebRtcSessionError(_INSTALL_HINT)

        try:
            from aiortc import (  # type: ignore[import-not-found]
                RTCConfiguration,
                RTCIceServer,
                RTCPeerConnection,
                RTCSessionDescription,
            )
        except ImportError as exc:  # pragma: no cover - race/broken install
            raise WebRtcSessionError(_INSTALL_HINT) from exc

        from .ice_gathering import (  # noqa: TID251
            IceGatheringPolicy,
            apply_ice_gather_scope,
            apply_ice_gathering_policy,
        )

        if ice_servers:
            rtc_servers = [
                RTCIceServer(
                    urls=list(server.urls),
                    username=server.username,
                    credential=server.credential,
                )
                for server in ice_servers
            ]
        else:
            rtc_servers = []
        pc = RTCPeerConnection(RTCConfiguration(iceServers=rtc_servers))
        session_id = uuid.uuid4().hex
        session = _Session(
            pc, correlation_id=correlation_id, server=self._server, now=self._now
        )
        # Owned by the session from here on: a close racing the gather
        # below cancels this task first (MOR-4671).
        session.negotiate_task = asyncio.current_task()
        self._sessions[session_id] = session
        # The break-memory sampler: one task per session, ended with it.
        sampler = asyncio.create_task(_sample_peer_link(session))
        session.tasks.add(sampler)
        sampler.add_done_callback(session.tasks.discard)

        @pc.on("datachannel")  # type: ignore[misc, no-untyped-call, untyped-decorator]
        def _on_datachannel(channel: RTCDataChannel) -> None:
            self._dispatch_channel(session_id, session, channel)

        def _begin_close(reason: WebRtcSessionEndReason) -> asyncio.Task[None] | None:
            if session._close_reason is not None:
                return None
            session._close_reason = reason
            task = asyncio.create_task(self._drop(session_id, reason))
            session.tasks.add(task)
            task.add_done_callback(session.tasks.discard)
            return task

        def _on_turn_failure(reason: TurnFailureReason) -> None:
            _begin_close(WebRtcSessionEndReason(reason))

        @pc.on("connectionstatechange")  # type: ignore[misc, no-untyped-call, untyped-decorator]
        def _on_state() -> asyncio.Task[None] | None:
            state = pc.connectionState
            if state == "connected":
                session.ever_connected = True
            elif state == "disconnected":
                self._fence_peer(session_id)
            elif state == "failed":
                return _begin_close(WebRtcSessionEndReason.PEER_FAILED)
            elif state == "closed":
                return _begin_close(WebRtcSessionEndReason.PEER_CLOSED)
            return None

        try:
            policy = (
                self._gather_policy
                if self._gather_policy is not None
                else IceGatheringPolicy()
            )
            with (
                apply_ice_gathering_policy(policy, on_turn_failure=_on_turn_failure),
                apply_ice_gather_scope(session.gather_inflight),
            ):
                offer = RTCSessionDescription(sdp=offer_sdp, type=offer_type)
                await pc.setRemoteDescription(offer)
                answer = await pc.createAnswer()
                await pc.setLocalDescription(answer)
        except Exception as exc:
            logger.warning("WebRTC session negotiation failed: %s", exc)
            # A CancelledError (a close racing this gather) is not an
            # Exception: it propagates without dropping here — the closer
            # already popped and closed this session (MOR-4671).
            await self._drop(session_id, WebRtcSessionEndReason.NEGOTIATION_FAILED)
            raise WebRtcSessionError(f"Failed to process SDP offer: {exc}") from exc
        finally:
            session.negotiate_task = None

        local_desc = pc.localDescription
        if local_desc is None:  # pragma: no cover - defensive
            await self._drop(session_id, WebRtcSessionEndReason.NEGOTIATION_FAILED)
            raise WebRtcSessionError("Failed to generate SDP answer.")

        logger.info("WebRTC session %s negotiated (answer generated)", session_id)
        return WebRtcAnswer(
            session_id=session_id, sdp=local_desc.sdp, type=local_desc.type
        ).to_json()

    async def add_ice_candidate(
        self, session_id: str, candidate: IceCandidateInit | None
    ) -> None:
        """Add a trickled ICE candidate to ``session_id``.

        ``None`` marks end-of-candidates (a no-op for aiortc). Raises
        :class:`WebRtcSessionError` for an unknown session.
        """
        session = self._sessions.get(session_id)
        if session is None:
            raise WebRtcSessionError(f"Unknown session: {session_id}")

        if candidate is None:
            # End-of-candidates sentinel; nothing to add.
            return

        from aiortc import (  # type: ignore[import-not-found]
            RTCIceCandidate,
        )
        from aiortc.sdp import (  # type: ignore[import-not-found]
            candidate_from_sdp,
        )

        try:
            text = candidate.candidate
            parsed: RTCIceCandidate = candidate_from_sdp(
                text.split(":", 1)[-1] if text.startswith("candidate:") else text
            )
            parsed.sdpMid = candidate.sdpMid
            parsed.sdpMLineIndex = candidate.sdpMLineIndex
            await session.pc.addIceCandidate(parsed)
        except Exception as exc:
            raise WebRtcSessionError(f"Failed to add ICE candidate: {exc}") from exc

    async def close_all(self) -> list[str]:
        """Tear down every live session; return the ids whose teardown completed.

        The one teardown path for the whole peer set: Core shutdown and
        the ``close`` route's close-all form both end here. A session whose
        teardown raised is logged and left out of the returned ids.
        """
        sessions = list(self._sessions.items())
        for session_id, session in sessions:
            if session._close_reason is None:
                session._close_reason = WebRtcSessionEndReason.ALL_SESSIONS_CLOSED
            self._log_close(session_id, WebRtcSessionEndReason.ALL_SESSIONS_CLOSED)
            self._fence_peer(session_id)
        self._sessions.clear()
        closed: list[str] = []
        for session_id, session in sessions:
            try:
                await session.close(WebRtcSessionEndReason.ALL_SESSIONS_CLOSED)
            except Exception:  # noqa: BLE001 - best-effort shutdown
                logger.debug("session close failed", exc_info=True)
                continue
            closed.append(session_id)
        return closed

    async def close_session(self, session_id: str) -> None:
        """Tear down one live session through the existing drop path.

        Raises :class:`WebRtcSessionError` for an unknown session, like
        :meth:`add_ice_candidate`.
        """
        if session_id not in self._sessions:
            raise WebRtcSessionError(f"Unknown session: {session_id}")
        await self._drop(session_id, WebRtcSessionEndReason.CLOSE_REQUESTED)

    @property
    def active_session_ids(self) -> list[str]:
        """Session ids currently held (test/diagnostic visibility)."""
        return list(self._sessions)

    @staticmethod
    def _log_close(session_id: str, reason: WebRtcSessionEndReason) -> None:
        logger.info(
            "WebRTC session %s closing on answerer: %s", session_id, reason.value
        )

    async def _drop(self, session_id: str, reason: WebRtcSessionEndReason) -> None:
        if session_id in self._sessions:
            self._log_close(session_id, reason)
        self._fence_peer(session_id)
        session = self._sessions.pop(session_id, None)
        if session is not None:
            await session.close(reason)
        if not self._sessions:
            # The manager holds the radio/server refs from its creation;
            # reset it once the last peer is gone so the next offer builds
            # a fresh one (mirrors the shutdown reset in web_startup).
            server = self._server
            if server is not None and server._webrtc_sessions is self:  # noqa: SLF001
                server._webrtc_sessions = None  # noqa: SLF001

    def _fence_peer(self, session_id: str) -> None:
        """Fence the controller sessions attached through this peer, now.

        A ``disconnected``/``failed`` peer connection must not hold TX
        until its controller session expires. The sessions end through
        the existing session-loss path — the same ``_end_session`` the
        expiry watchdog calls: their channels close and the transmitter
        they hold is released. Unknown or already-ended owners are a
        no-op inside ``_end_session``.

        MOR-4676: the peer's own audio attachments end here too, even
        when they hold no controller owner (remote mode mints ownerless
        tickets, so the owner sets above are empty and there is no
        session to end). A peer whose lossy audio channels died without
        a close event would otherwise keep its audio sender and its bus
        subscription while the grant stays refreshed. Aborting the
        connection runs that attachment's normal exit path (sender
        cancelled, unsubscribe, unregister); a live peer sees the close
        and re-attaches.
        """
        session = self._sessions.get(session_id)
        server = self._server
        if session is None or server is None:
            return
        owners = {
            owner
            for attachment_owners in session.controller_owners.values()
            for owner in attachment_owners
        }
        for owner in owners:
            try:
                server._controller._end_session(owner, reason="peer_closed")  # noqa: SLF001
            except Exception:
                logger.debug("webrtc: fence failed", exc_info=True)
        for conn in tuple(session.audio_attachments):
            try:
                conn.abort()
            except Exception:
                logger.debug("webrtc: fence audio abort failed", exc_info=True)

    def _dispatch_channel(
        self, session_id: str, session: _Session, channel: RTCDataChannel
    ) -> None:
        """Wrap an inbound channel and serve it through the shared attach.

        A ``control``/``api`` channel is served alone. A split kind's half
        (``scope``/``audio`` binary, or its ``*-text`` companion) is paired
        with the other half of its kind, whatever order they arrive in; the
        pair becomes ONE connection. At most one half waits per
        (kind, carriage): a second simultaneous half of the same key is
        closed at once. The half that arrives first is wrapped immediately,
        so every frame it receives
        before its partner (the attach frame included) is kept. A half
        whose partner does not arrive within the attach bound is closed,
        and so is a channel whose label is outside the channel set.

        A channel that arrives for a session already removed from the
        registry (its teardown is in progress: :meth:`_drop` and
        :meth:`close_all` remove a session before awaiting its handlers)
        is closed without a handler, so nothing is dispatched on a peer
        being closed and its teardown never waits on a late handler.
        """
        if self._sessions.get(session_id) is not session:
            logger.info(
                "WebRTC: closing %r channel of a session being closed", channel.label
            )
            with contextlib.suppress(Exception):
                channel.close()
            return
        spec = data_channel_spec(channel.label)
        if spec is None:
            logger.info("WebRTC: closing unknown data channel %r", channel.label)
            with contextlib.suppress(Exception):
                channel.close()
            return
        if spec.kind == "rigctl" and (
            not channel.ordered
            or channel.maxRetransmits is not None
            or channel.maxPacketLifeTime is not None
        ):
            channel.close()
            return
        if spec.max_retransmits == 0:
            session.media_channels[:] = [
                source
                for source in session.media_channels
                if source.readyState != "closed" or source.bufferedAmount
            ] + [channel]
        if spec.carries == "all":
            conn = WebRtcDataChannelConnection(channel, session.pc)
            conn.peer_link = session.peer_link
        else:
            partner_carriage = "text" if spec.carries == "binary" else "binary"
            own_key = (spec.kind, spec.carries)
            partner = session.unpaired.pop((spec.kind, partner_carriage), None)
            if partner is None or not partner.is_alive():
                waiting = session.unpaired.get(own_key)
                if waiting is not None and waiting.is_alive():
                    logger.info(
                        "WebRTC: second %r half while one waits; closing", spec.label
                    )
                    with contextlib.suppress(Exception):
                        channel.close()
                    return
                first = WebRtcDataChannelConnection(
                    channel, session.pc, media_channels=session.media_channels
                )
                first.peer_link = session.peer_link
                session.unpaired[own_key] = first
                asyncio.get_running_loop().call_later(
                    _ATTACH_TIMEOUT_S, self._close_unpaired, session, own_key, first
                )
                return
            conn = partner
            conn.add_partner(channel, partner_is_text=spec.carries == "text")
        task = asyncio.create_task(
            self._attach_and_serve(session_id, session, conn, spec.kind)
        )
        session.tasks.add(task)
        task.add_done_callback(session.tasks.discard)

    @staticmethod
    async def _refuse_rigctl(
        conn: WebRtcDataChannelConnection, code: RigctlAttachErrorCode
    ) -> None:
        try:
            await conn.send_text(RigctlAttachErrorV1(code).encode())
        except (EOFError, OSError):
            pass
        finally:
            await conn.close(1008, code)

    @staticmethod
    def _close_unpaired(
        session: _Session,
        key: tuple[str, str],
        conn: WebRtcDataChannelConnection,
    ) -> None:
        """Close a split-kind half still waiting for its partner."""
        if session.unpaired.get(key) is conn:
            del session.unpaired[key]
            logger.info("WebRTC: %r channel without its pair; closing", key[0])
            conn.abort()

    async def _attach_and_serve(
        self,
        session_id: str,
        session: _Session,
        conn: WebRtcDataChannelConnection,
        kind: ChannelKind,
    ) -> None:
        """Read the attach frame, then serve the channel through the shared path.

        The FIRST text frame must be the attach frame
        (``ClientChannelParams.from_attach_frame``); a bad, non-text, or
        missing frame (5 s) closes the channel before any handler exists.
        A refused ticket closes it too. Otherwise the channel attaches
        through ``WebServer.attach_client_channel`` — the same ticket,
        handlers, caps, supervision and cleanup the WebSocket lane uses.
        The ``api`` label alone admits a keyless attach (it is how a
        browser acquires its first key); every other label still
        requires a session key.

        K5 attach order (MOR-272): every attach frame rides a reliable
        ordered channel (a split kind's ``*-text`` companion), so it is
        never lost and never resent. A scope/audio attach that arrives
        before its session's control attach
        (``controller_primary_required``) is held without closing the
        channel and re-checked until control attaches; the 5 s attach
        bound covers the whole wait.
        """
        server = self._server
        if server is None:
            logger.warning("WebRTC: no server for data channel %r; closing", kind)
            with contextlib.suppress(Exception):
                await conn.close(1008, "no server")
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _ATTACH_TIMEOUT_S
        try:
            async with asyncio.timeout_at(deadline):
                while True:
                    opcode, payload = await conn.recv()
                    if opcode != WS_OP_TEXT:
                        raise ValueError("attach frame must be text")
                    if kind == "rigctl":
                        params = ClientChannelParams.from_rigctl_attach_frame(payload)
                        if params is None:
                            continue
                    else:
                        params = ClientChannelParams.from_attach_frame(
                            payload, require_key=kind != "api"
                        )
                    break
        except TimeoutError:
            logger.info(
                "WebRTC: %r channel sent no attach frame within %.0f s; closing",
                kind,
                _ATTACH_TIMEOUT_S,
            )
            with contextlib.suppress(Exception):
                await conn.close(1000, "no attach frame")
            return
        except EOFError:  # the client closed the channel first: not a failure
            with contextlib.suppress(Exception):
                await conn.close(1000, "no attach frame")
            return
        except ValueError as exc:
            logger.info("WebRTC: bad attach frame on %r: %s", kind, exc)
            if kind == "rigctl":
                await self._refuse_rigctl(conn, "invalid_attach")
            else:
                await conn.close(1008, "bad attach frame")
            return
        if kind == "rigctl":
            try:
                grant = server._controller.credential(params.controller_key)  # noqa: SLF001
            except ControllerError:
                await self._refuse_rigctl(conn, "controller_invalid")
                return
            refusal: RigctlAttachErrorCode | None = None
            if not conn.begin_rigctl_admission():
                refusal = "invalid_attach"
            elif params.rigctl_version not in RIGCTL_VERSIONS:
                refusal = "unsupported_version"
            elif grant.tx_owner is None:
                refusal = "controller_invalid"
            elif not any(
                primary.is_alive()
                and grant.tx_owner in session.controller_owners[primary]
                for primary in session.primary_controls
            ):
                refusal = "controller_primary_required"
            if refusal is not None:
                await self._refuse_rigctl(conn, refusal)
                return
        while True:
            conn.serving = True  # past the attach: the handler reads freely
            # Control only: its channel carries no binary messages of its own.
            conn.text_deflate = kind == "control" and params.text_deflate
            # Stamped texts: an 8-byte binary send mark before each text
            # (control with sent_clock, rigctl with version 2). Version 1
            # behaves exactly as today: binary still ends the channel.
            conn.sent_clock = (kind == "control" and params.sent_clock) or (
                kind == "rigctl" and params.rigctl_version == 2
            )
            attachment_owners: set[str] = set()
            session.controller_owners[conn] = attachment_owners
            on_audio_start = None
            if kind == "audio":
                task = asyncio.current_task()
                assert task is not None
                session.audio_attachments[conn] = _AudioAttachment(task)
                on_audio_start = partial(session.start_audio, conn)
            if kind == "control" and params.controller_role == "primary":
                session.primary_controls.add(conn)
            try:
                await server.attach_client_channel(
                    conn,
                    kind,
                    params,
                    (session_id, 0),
                    transport="datachannel",
                    track_owners=attachment_owners,
                    on_audio_start=on_audio_start,
                )
            except ControllerError as exc:
                if (
                    kind != "rigctl"
                    and kind in ATTACH_ACK_KINDS
                    and exc.code == "controller_primary_required"
                    and loop.time() + _EARLY_ATTACH_RECHECK_S < deadline
                    and conn.is_alive()
                ):
                    logger.debug("WebRTC: %r attach before control; holding", kind)
                    conn.serving = False  # held: frames stay bounded
                    await asyncio.sleep(_EARLY_ATTACH_RECHECK_S)
                    continue
                logger.info("WebRTC: data channel %r refused: %s", kind, exc.code)
                if kind == "rigctl":
                    await self._refuse_rigctl(
                        conn,
                        "rigctl_unavailable"
                        if exc.code == "rigctl_unavailable"
                        else "controller_invalid",
                    )
                else:
                    with contextlib.suppress(Exception):
                        await conn.close(1008, "refused")
            finally:
                session.primary_controls.discard(conn)
                session.audio_attachments.pop(conn, None)
                del session.controller_owners[conn]
            return
