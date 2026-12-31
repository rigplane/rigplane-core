"""Auth/login FSM, token renewal, watchdog, and reconnect for IcomRadio."""

from __future__ import annotations

import asyncio
import logging
import socket as _socket
import struct
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress as _suppress
from dataclasses import replace
from typing import TYPE_CHECKING, SupportsInt, cast

from rigplane.core.auth import (
    build_conninfo_packet,
    build_login_packet,
    parse_auth_response,
    parse_status_response,
)
from ._connection_state import RadioConnectionState
from ._civ_rx import CivRuntime
from .managed_tx_composition import release_managed_tx_before_retirement
from rigplane.core.exceptions import (
    AuthenticationError,
    ConnectionError,
    RadioSessionBusyError,
    TimeoutError,
)
from ._audio_recovery import AudioRecoveryState
from .startup_checks import wait_for_radio_startup_ready
from rigplane.core.transport import ConnectionState, IcomTransport
from rigplane.core.types import AudioCodec
from rigplane.audio.route import AudioConfigSource

if TYPE_CHECKING:
    from ._runtime_protocols import ControlPhaseHost
    from .session_lifecycle import AttemptResult, RadioPresence

logger = logging.getLogger(__name__)

#: Discovery callable injected into :class:`ControlPhaseSessionMechanism` so the
#: lifecycle's ``scan()`` can probe for radios without ``rigplane.runtime``
#: importing ``rigplane.backends`` (layered-architecture boundary).  Matches
#: ``rigplane.backends.discovery.discover_lan_radios``.
_DiscoverFn = Callable[..., Awaitable[list[dict[str, object]]]]

# Packet size constants (per wfview packettypes.h).
OPENCLOSE_SIZE = 0x16
TOKEN_ACK_SIZE = 0x40
CONNINFO_SIZE = 0x90
STATUS_SIZE = 0x50

# Stereo codec IDs — used to decide stereo→mono fallback on session rejection.
# See #797.
_STEREO_CODECS = (
    AudioCodec.PCM_2CH_8BIT,
    AudioCodec.PCM_2CH_16BIT,
    AudioCodec.ULAW_2CH,
    AudioCodec.OPUS_2CH,
)


class _DataPortDiscoveryCooldown(Exception):
    """Recoverable startup failure after control auth advertised a CI-V port."""


class _StatusBusyReject(Exception):
    """Status-stage busy reject (civ_port=0).

    Same-computer 0xFFFFFFFF, except on a first connect with an
    operator-forced codec, or foreign-holder 0xFDFFFFFF on any codec
    path. Raised by ``_connect_once`` so ``connect_attempt`` can surface
    it as the transient ``AttemptOutcome.SESSION_BUSY_REJECT``: the lifecycle then
    releases the busy-issued token and retries with a fresh login
    instead of re-sending conninfo on the rejected token.
    """


def _session_reject_hint(error: int) -> str:
    """Operator hint for a refused session allocation (IC-7610 measurements, MOR-2618)."""
    if error == 0xFFFFFFFF:
        return (
            "On an IC-7610 this code means the radio already has a LAN session "
            "from this computer. If another RigPlane server or LAN client runs "
            "here, stop one of them: a second login from the same computer "
            "makes the radio drop the first session about 90 s later (see 'One "
            "RigPlane server per radio' in docs/guide/cli.md). If nothing else "
            "runs here, the radio may still hold an earlier session from this "
            "computer; a later retry can succeed."
        )
    if error == 0xFDFFFFFF:
        return (
            "On an IC-7610 this code means a client on another computer holds "
            "the radio's LAN session."
        )
    return "The radio may still hold an earlier session; a later retry can succeed."


__all__ = [
    "ControlPhaseRuntime",
    "ControlPhaseSessionMechanism",
    "OPENCLOSE_SIZE",
    "TOKEN_ACK_SIZE",
    "CONNINFO_SIZE",
    "STATUS_SIZE",
]


class ControlPhaseRuntime:
    """Composed control-phase runtime: connect, disconnect, token renewal, watchdog.

    Holds a reference to the host (CoreRadio); all state remains on the host.
    """

    TOKEN_RENEWAL_INTERVAL = 60.0
    TOKEN_PACKET_SIZE = 0x40
    WATCHDOG_CHECK_INTERVAL = 0.5
    _WATCHDOG_HEALTH_LOG_INTERVAL = 30.0
    # Conninfo re-send pause for the WITHIN-attempt busy-retry inside
    # ``_connect_once`` (a packet-mechanism detail: how long to wait before
    # re-sending conninfo when the radio reports civ_port==0 mid-handshake).
    # NOTE: this is NOT the lifecycle's COOLDOWN-between-attempts policy — that
    # now lives solely in ``session_lifecycle.CoreRadioSessionLifecycle``.  The
    # legacy ``ControlPhaseRuntime.connect()`` retry wrapper and its
    # ``_DATA_PORT_COOLDOWN_RETRIES`` loop were removed in A3; the lifecycle
    # owns CONNECTING↔COOLDOWN (it RELEASES before each cooldown wait).
    _STATUS_RETRY_PAUSE = 10.0
    _STATUS_REJECT_COOLDOWN = 30.0
    # Cap for first-connect busy-hold retries after a busy reject (status
    # error=0xFFFFFFFF: the radio still holds a dead client's session).
    # Sizing bench (MOR-3391, 2026-10-12): a hold bounded at
    # (70.7, 85.9] s with separate client ports; a token issued during
    # the hold is unusable afterwards, so each reject releases
    # (token-remove) and the retry logs in again. This constant now sizes
    # the lifecycle's fresh-login loop (``CoreRadioSessionLifecycle``
    # first-connect busy policy, wired in ``CoreRadio``); exhausting it
    # raises that loop's resident never-ready ConnectionError.
    STARTUP_BUSY_HOLD_BUDGET_S: float = 600.0
    # Live-holder stop for first-connect busy retries (MOR-3391 part 1b):
    # the dead client's last packet precedes our first busy reject and its
    # hold ends at most 85.9 s after that packet, so a busy reject on an
    # attempt that STARTS at or after first-busy + this threshold proves a
    # LIVE session holds the radio — retrying would fight it. Sizing bench
    # (2026-10-12): (70.7, 85.9] s with separate client ports; about 71 s
    # in proxy-recorded windows. The data-path recovery uses the same bound:
    # until this long after our own last packet the radio may still hold our
    # session, so recovery resumes it instead of logging in (MOR-6378).
    STARTUP_BUSY_LIVE_HOLDER_AFTER_S: float = 90.0
    # Unanswered-first-discovery retries: the bench saw 1-in-3 restarts
    # answer no first discovery. Nine discoveries of 10 s each, back to back
    # (MOR-6463), give a slow radio 90 s to answer.
    STARTUP_DISCOVERY_RETRIES: int = 8
    # Token-renewal probe of a held session (``probe_control_session``). An
    # answer counts only with reply flag 0x02 at 0x14, request type 0x05 and
    # our token at 0x1C; the u32 at ``_RENEWAL_RESPONSE_OFFSET`` is the verdict.
    _RENEWAL_PROBE_TIMEOUT_S = 1.0
    _RENEWAL_PROBE_ATTEMPTS = 3
    _RENEWAL_RESPONSE_OFFSET = 0x30
    _RENEWAL_OK = 0x00000000
    _RENEWAL_REJECT = 0xFFFFFFFF
    # Soft-reconnect audio-rebuild retry bound: a failed
    # ``_ensure_audio_transport`` re-arm is retried at most this many attempts
    # with ``_SOFT_AUDIO_REBUILD_BACKOFF_S`` between them, and only while
    # recovery is owed (the snapshot holds audio demand and
    # ``_auto_recover_audio`` is set) and the CI-V / owner-stop epochs,
    # re-checked immediately before every attempt, say this session still
    # owns the radio.
    _SOFT_AUDIO_REBUILD_ATTEMPTS = 3
    _SOFT_AUDIO_REBUILD_BACKOFF_S = 0.1

    def __init__(self, host: ControlPhaseHost) -> None:
        self._host = host
        self._renewal_waiter: asyncio.Future[bool] | None = None
        self._renewal_sent_at: float | None = None
        self._renewal_answered_at: float | None = None

    def _resolve_local_bind_host(self) -> str:
        """Resolve the routed local interface IP used to reach the radio."""
        h = self._host
        probe = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        try:
            probe.connect((h._host, h._port))
            local_host = probe.getsockname()[0]
        except OSError:
            logger.debug(
                "Falling back to wildcard UDP bind while resolving local interface for %s:%d",
                h._host,
                h._port,
                exc_info=True,
            )
            return "0.0.0.0"
        finally:
            probe.close()
        return local_host or "0.0.0.0"

    def _close_pending_sockets(self) -> None:
        """Close any pre-bound sockets that were not yet consumed by a transport."""
        h = self._host
        for attr in ("_civ_sock_pending", "_audio_sock_pending"):
            sock = getattr(h, attr, None)
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
                setattr(h, attr, None)

    async def _connect_once(self) -> None:
        """Open connection to the radio and authenticate."""
        h = self._host
        h._conn_state = RadioConnectionState.CONNECTING
        h._civ_resume_seq = None
        h._audio_resume_seq = None
        h._civ_stream_ready = False
        h._civ_recovering = False
        h._last_status_error = 0
        h._last_auth_error = 0
        # Re-enable queue during setup — we need status packets from radio.
        # The notice callback stays clear so _receive_guid still reads the
        # first 0x90 from the queue.
        h._ctrl_transport._discard_data_packets = False
        h._ctrl_transport._conninfo_notice_callback = None
        h._ctrl_transport._token_reply_callback = None
        local_bind_host = self._resolve_local_bind_host()
        h._local_bind_host = local_bind_host

        _reconnect = getattr(h, "_has_connected_once", False)
        try:
            if _reconnect:
                await h._ctrl_transport.reconnect(
                    h._host,
                    h._port,
                    local_host=local_bind_host,
                )
            else:
                await h._ctrl_transport.connect(
                    h._host,
                    h._port,
                    local_host=local_bind_host,
                )
        except OSError as exc:
            logger.warning(
                "Radio host/control UDP open failed: %s:%d: %s", h._host, h._port, exc
            )
            raise ConnectionError(
                f"Failed to connect to {h._host}:{h._port}: {exc}"
            ) from exc
        except TimeoutError as exc:
            logger.warning(
                "Control discovery failed before auth: %s:%d: %s", h._host, h._port, exc
            )
            await h._ctrl_transport.disconnect()
            h._conn_state = RadioConnectionState.DISCONNECTED
            raise

        h._ctrl_transport.start_ping_loop()
        h._ctrl_transport.start_retransmit_loop()

        login_pkt = build_login_packet(
            h._username,
            h._password,
            sender_id=h._ctrl_transport.my_id,
            receiver_id=h._ctrl_transport.remote_id,
        )
        await h._ctrl_transport.send_tracked(login_pkt)
        resp_data = await self._wait_for_packet(
            h._ctrl_transport,
            size=0x60,
            label="login response",
        )
        auth = parse_auth_response(resp_data)
        if not auth.success:
            logger.warning(
                "Control auth failed: %s:%d error=0x%08X", h._host, h._port, auth.error
            )
            # Record the raw auth error so the lifecycle mechanism seam can tell a
            # hard credential rejection (0xFEFFFFFF) apart from a transient
            # "previous session still active" reject (0xFFFFFFFF) at the auth
            # stage — only the former is a non-retryable AUTH_CREDENTIALS hard
            # fail (D3 / lifecycle Note 1).
            h._last_auth_error = auth.error
            raise AuthenticationError(
                f"Authentication failed (error=0x{auth.error:08X})"
            )
        h._token = auth.token
        h._tok_request = auth.tok_request
        logger.info(
            "Authenticated with %s:%d",
            h._host,
            h._port,
        )

        await self._send_token_ack()

        guid = await self._receive_guid()

        _civ_sock = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        _civ_sock.bind((local_bind_host, 0))
        _civ_local_port = _civ_sock.getsockname()[1]
        _audio_sock = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        _audio_sock.bind((local_bind_host, 0))
        _audio_local_port = _audio_sock.getsockname()[1]
        # Sockets are kept open until the transport consumes them,
        # eliminating the TOCTOU race where another process could grab
        # the port between close() and the transport bind.
        logger.debug(
            "Reserved local ports on %s: civ=%d, audio=%d",
            local_bind_host,
            _civ_local_port,
            _audio_local_port,
        )

        h._civ_port = h._port + 1
        h._audio_port = h._port + 2
        h._civ_local_port = _civ_local_port
        h._audio_local_port = _audio_local_port
        h._civ_sock_pending = _civ_sock
        h._audio_sock_pending = _audio_sock
        await self._send_conninfo(guid, _civ_local_port, _audio_local_port)

        try:
            civ_port = await self._receive_civ_port()
            if civ_port > 0 and civ_port != h._civ_port:
                logger.warning(
                    "Radio reported non-default civ_port=%d (expected %d), using radio value",
                    civ_port,
                    h._civ_port,
                )
                h._civ_port = civ_port
            elif civ_port == 0:
                # Immediate session rejection. 0xFFFFFFFF once this host has
                # connected is a held session, whoever asks and whoever chose
                # the codec: that codec is known to work (MOR-6438). On the
                # first connect a profile- or default-selected codec is a
                # busy session too (MOR-5490), except that a global-default
                # stereo is first downgraded to mono and retried once (#797);
                # an operator-forced codec is reported at once.
                # A foreign-holder reject (error=0xFDFFFFFF: another
                # computer holds the radio's LAN session) is transient
                # busy on every codec path — profile, global, explicit,
                # or mono — never a codec question.
                # A busy-issued token is unusable after the hold (MOR-3391
                # bench 2026-10-12): never re-send conninfo on it.
                if getattr(h, "_last_status_error", 0) == 0xFDFFFFFF:
                    raise _StatusBusyReject("status busy reject (foreign holder)")
                if getattr(h, "_last_status_error", 0) == 0xFFFFFFFF:
                    codec_source = h._audio_stream_contract.rx_codec_source
                    allow_stereo_fallback = (
                        not _reconnect
                        and h._audio_codec in _STEREO_CODECS
                        and codec_source is AudioConfigSource.GLOBAL_DEFAULT
                    )
                    if allow_stereo_fallback:
                        # Single-RX firmwares (IC-7300/IC-705, possibly IC-9700)
                        # may reject stereo rx_codec at conninfo. Retry once with
                        # PCM_1CH_16BIT before failing. See issue #797.
                        logger.warning(
                            "Status rejected session (error=0xFFFFFFFF) with "
                            "stereo rx_codec=%s; retrying with PCM_1CH_16BIT fallback",
                            h._audio_codec.name,
                        )
                        h._audio_codec = AudioCodec.PCM_1CH_16BIT
                        h._audio_stream_contract = replace(
                            h._audio_stream_contract,
                            rx_codec=AudioCodec.PCM_1CH_16BIT,
                            rx_channels=1,
                            rx_codec_source=AudioConfigSource.FALLBACK,
                            fallback_reason="conninfo-stereo-rx-rejected",
                        )
                        h._last_status_error = 0
                        await self._send_conninfo(
                            guid, _civ_local_port, _audio_local_port
                        )
                        civ_port = await self._receive_civ_port()
                        if civ_port > 0:
                            logger.info(
                                "Stereo-to-mono fallback succeeded (civ_port=%d)",
                                civ_port,
                            )
                            h._civ_port = civ_port
                        elif getattr(h, "_last_status_error", 0) == 0xFDFFFFFF:
                            # Foreign-holder reject after the fallback: a
                            # transient busy, not proof mono failed. Keep
                            # the once-performed mono selection untouched.
                            raise _StatusBusyReject(
                                "status busy reject (foreign holder) "
                                "after stereo fallback"
                            )
                        elif getattr(h, "_last_status_error", 0) == 0xFFFFFFFF:
                            # MOR-5490: the mono came from the global
                            # default, not from the operator — a second busy
                            # reject is a held session, not proof mono
                            # failed.
                            raise _StatusBusyReject(
                                "status busy reject on first connect (stereo+mono)"
                            )
                        # else: civ_port=0 without 0xFFFFFFFF — session still
                        # warming up after fallback. Fall through to the
                        # not-ready loop with the now-mono codec.
                    elif _reconnect or codec_source is not AudioConfigSource.EXPLICIT:
                        raise _StatusBusyReject("status busy reject")
                    else:
                        # The release returns the login before it closes the
                        # control socket.
                        await self.release()
                        raise ConnectionError(
                            f"Radio rejected session allocation (civ_port=0, "
                            f"error=0x{h._last_status_error:08X}). "
                            f"{_session_reject_hint(h._last_status_error)}"
                        )

                # Within-attempt retry loop for a session that is not ready:
                # civ_port=0 without a busy error, first or after the mono
                # fallback above. Three attempts; a busy answer ends it.
                if civ_port == 0:
                    retry_pause = self._STATUS_RETRY_PAUSE
                    status_error = getattr(h, "_last_status_error", 0)
                    logger.warning(
                        "Status returned civ_port=0 (error=0x%08X) — the radio "
                        "did not allocate a session. Retrying after %.0fs "
                        "pause. %s",
                        status_error,
                        retry_pause,
                        _session_reject_hint(status_error),
                    )
                    attempts = 0
                    while True:
                        if attempts >= 3:
                            error_val = getattr(h, "_last_status_error", 0)
                            await self.release()
                            raise ConnectionError(
                                f"Radio rejected session allocation (civ_port=0, "
                                f"error=0x{error_val:08X}) after retries. "
                                f"{_session_reject_hint(error_val)}"
                            )
                        attempts += 1
                        await asyncio.sleep(retry_pause)
                        logger.info("Retrying conninfo (attempt %d)...", attempts)
                        await self._send_conninfo(
                            guid, _civ_local_port, _audio_local_port
                        )
                        try:
                            civ_port = await self._receive_civ_port()
                            if getattr(h, "_last_status_error", 0) == 0xFDFFFFFF:
                                # Late foreign-holder reject (a not-ready
                                # status, or a post-fallback warming status,
                                # followed by FD): transient busy, never
                                # another conninfo retry.
                                raise _StatusBusyReject(
                                    "status busy reject (foreign holder)"
                                )
                            if getattr(h, "_last_status_error", 0) == 0xFFFFFFFF:
                                raise _StatusBusyReject("status busy reject")
                            if civ_port > 0:
                                logger.info("Radio now reports civ_port=%d", civ_port)
                                h._civ_port = civ_port
                                break
                        except asyncio.TimeoutError:
                            pass
        except asyncio.TimeoutError:
            logger.debug("No status packet received, using default ports")
            logger.warning("Audio port not in status, using default %d", h._audio_port)

        from rigplane.transport import IcomCivTransport

        h._civ_transport = IcomCivTransport()
        h._civ_transport._scope_shed_callback = h._scope_assembler.shed_incomplete
        civ_sock = getattr(h, "_civ_sock_pending", None)
        try:
            await h._civ_transport.connect(
                h._host,
                h._civ_port,
                local_host=getattr(h, "_local_bind_host", None),
                local_port=h._civ_local_port,
                sock=civ_sock,
            )
        except OSError as exc:
            # create_datagram_endpoint never ran — safe to close both sockets.
            self._close_pending_sockets()
            await h._ctrl_transport.disconnect()
            raise ConnectionError(
                f"Failed to connect CI-V port {h._civ_port}: {exc}"
            ) from exc
        except TimeoutError as exc:
            logger.warning(
                "CI-V data-port discovery timeout after control auth/status "
                "(host=%s, control=%d, civ=%d, audio=%d): %s",
                h._host,
                h._port,
                h._civ_port,
                h._audio_port,
                exc,
            )
            await self._cleanup_data_port_discovery_timeout()
            raise _DataPortDiscoveryCooldown() from exc
        except Exception:
            # asyncio consumed civ_sock — don't double-close it.
            h._civ_sock_pending = None
            # audio socket is still ours — clean it up.
            audio_sock = getattr(h, "_audio_sock_pending", None)
            if audio_sock is not None:
                audio_sock.close()
                h._audio_sock_pending = None
            raise
        else:
            # Socket consumed by asyncio — no longer ours to close.
            h._civ_sock_pending = None

        h._civ_transport.start_ping_loop()
        h._civ_transport.start_retransmit_loop()
        h._civ_transport.start_idle_loop()

        await self._send_open_close(open_stream=True)

        await asyncio.sleep(0.3)
        await self._flush_queue(h._civ_transport)

        civ_rt = getattr(h, "_civ_runtime", None)
        if civ_rt is not None:
            civ_rt.advance_generation("connect")
        else:
            h._advance_civ_generation("connect")
        # MOR-6892 standby binds to THIS connect: capture the CI-V
        # generation and owner-stop epoch just advanced to. A soft
        # disconnect (or any owner stop) that lands during the readiness
        # wait below advances the generation again; the establishment at
        # the end of this function must then stand down instead of
        # serving a transport that survives the teardown.
        standby_civ_epoch = h._civ_epoch
        standby_owner_stop_epoch = h._owner_stop_epoch
        h._civ_last_waiter_gc_monotonic = time.monotonic()
        if civ_rt is not None:
            civ_rt.retire_pump()
            civ_rt.start_pump()
            civ_rt.start_data_watchdog()
            civ_rt.start_worker()
        else:
            h._start_civ_rx_pump()
            h._start_civ_data_watchdog()
            h._start_civ_worker()
        h._conn_state = RadioConnectionState.CONNECTED
        h._ctrl_transport.state = ConnectionState.CONNECTED
        # Control transport queue has no consumer after setup — discard
        # incoming data packets to prevent unbounded queue growth. A 0x90
        # conninfo notice and a 0x40 token answer are the exceptions.
        h._ctrl_transport._discard_data_packets = True
        h._ctrl_transport._conninfo_notice_callback = self._on_conninfo_notice
        h._ctrl_transport._token_reply_callback = self._on_token_reply
        self._start_token_renewal()
        if h._auto_reconnect:
            self._start_watchdog()
        await self._offer_open_command_path()

        # The identity read is information only (MOR-4382): it is published,
        # never gates the connect. Its reply also starts the CI-V stream the
        # readiness wait below needs. A radio that answers nothing yet (a
        # stale session still held, a radio still starting) is not a failed
        # connect: the link stays up, the watchdog keeps nudging it and the
        # post-connect tail runs on its first answer.
        wait_ingress = getattr(h._civ_transport, "wait_for_ingress_ready", None)
        if wait_ingress is not None:
            await wait_ingress(timeout=getattr(h, "_timeout", 5.0))

        probe_identity = getattr(h, "probe_connection_identity", None)
        answered = True if probe_identity is None else await probe_identity()
        if answered:
            try:
                await wait_for_radio_startup_ready(
                    h,  # type: ignore[arg-type]
                    timeout=getattr(h, "_timeout", 5.0),
                    component="radio connect",
                )
            except RuntimeError as exc:
                # End this attempt only: ``CoreRadio.disconnect`` is the
                # owner's stop. Retire the identity this attempt recorded, as
                # that teardown does.
                await self.disconnect()
                cancel_identity_read = getattr(h, "_cancel_identity_read", None)
                if cancel_identity_read is not None:
                    cancel_identity_read()
                h._connection_identity = None
                raise ConnectionError(str(exc)) from exc
        else:
            logger.warning(
                "Radio at %s did not answer CI-V yet; staying connected and "
                "completing the connect when it answers",
                h._host,
            )

        # Establish the LAN audio standby for the whole session (MOR-6892):
        # control and CI-V are up, so attach the advertised local audio
        # socket inline — fast, no radio contact — and let the
        # transport-owned handshake, ping loop and discard serve the
        # channel in the background: no audio open request, no idle loop,
        # no AudioStream. Fail-soft: a silent audio port logs one warning
        # and CAT is unaffected. The establishment is bound to this
        # connect's epochs: a teardown that landed during the readiness
        # wait above means the link this connect opened is gone, so no
        # standby is opened against the retained control session.
        if (
            h._civ_epoch == standby_civ_epoch
            and h._owner_stop_epoch == standby_owner_stop_epoch
        ):
            await self._establish_audio_standby()
        else:
            logger.debug(
                "LAN audio standby not established: connect superseded "
                "during CI-V readiness wait"
            )
        h._has_connected_once = True
        logger.info(
            "Connected to %s (control=%d, civ=%d)",
            h._host,
            h._port,
            h._civ_port,
        )

    async def _establish_audio_standby(self) -> None:
        """Attach the advertised audio socket as the session's standby.

        Consumes the reserved pending socket; when none is left (a
        reconnect rotation) the session's fixed local audio port is
        reserved anew. Fail-soft: without an advertised audio port or a
        bindable local port there is nothing to serve; a local failure
        logs one warning and releases the socket. CAT is never affected.
        """
        h = self._host
        if getattr(h, "_audio_port", 0) == 0:
            return
        sock = getattr(h, "_audio_sock_pending", None)
        if sock is not None:
            h._audio_sock_pending = None
        else:
            # Reconnect rotation: no reserved socket is left (the session
            # established its standby on it at connect). Reserve the
            # session's fixed local audio port anew — the radio keeps
            # sending its audio there, so a standby on any other port
            # would serve nothing. Without a fixed port there is nothing
            # correct to bind, so stand down instead of guessing.
            local_port = getattr(h, "_audio_local_port", 0) or 0
            if not local_port:
                return
            try:
                sock = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
                sock.bind(
                    (getattr(h, "_local_bind_host", None) or "0.0.0.0", local_port)
                )
            except OSError as exc:
                logger.warning(
                    "LAN audio channel unavailable at %s:%d (%s); "
                    "CAT continues without audio",
                    h._host,
                    h._audio_port,
                    exc,
                )
                return
        transport = IcomTransport()
        try:
            await transport.attach_standby(h._host, h._audio_port, sock=sock)
        except asyncio.CancelledError:
            # Cancelled mid-attach: the endpoint may never have existed
            # (asyncio never took the socket), so close whichever side
            # holds it — mirroring the failure path below — then let the
            # cancellation propagate.
            if getattr(transport, "_udp_transport", None) is not None:
                with _suppress(Exception):
                    await transport.disconnect()
            else:
                try:
                    sock.close()
                except OSError:
                    pass
            raise
        except Exception as exc:
            logger.warning(
                "LAN audio channel unavailable at %s:%d (%s); "
                "CAT continues without audio",
                h._host,
                h._audio_port,
                exc,
            )
            if getattr(transport, "_udp_transport", None) is not None:
                with _suppress(Exception):
                    await transport.disconnect()
            else:
                try:
                    sock.close()
                except OSError:
                    pass
            return
        h._audio_standby = transport

    async def _close_audio_standby(self) -> None:
        """Close the LAN audio standby without touching CI-V/control/token.

        Pops the slot first so a concurrent adoption finds nothing, then
        disconnects — retiring the transport-owned handshake task and
        releasing the socket. Best-effort like the audio transport close
        beside it: a failure never skips the CI-V, control or token
        cleanup that follows. Idempotent; safe when nothing is serving.
        """
        h = self._host
        standby = getattr(h, "_audio_standby", None)
        if standby is None:
            return
        h._audio_standby = None
        with _suppress(Exception):
            await standby.disconnect()

    async def _rotate_audio_standby(self) -> None:
        """Close the pre-reconnect standby and serve a fresh one (MOR-6892).

        A reconnect re-creates the standby on the session's fixed local
        audio port so the radio's audio channel stays served even with no
        audio demand. Callers gate this on unchanged CI-V / owner-stop
        epochs: when ownership moved on, no audio opens at all.
        """
        await self._close_audio_standby()
        await self._establish_audio_standby()

    async def _offer_open_command_path(self) -> None:
        """Hand the open CI-V path to managed TX before any read on it.

        A shutdown drain that owes a release writes it on this path at once;
        at any other time this changes nothing and the connect's own gates
        decide when the path is published.
        """
        h = self._host
        composition = getattr(h, "_managed_tx_composition", None)
        transport = h._civ_transport
        if composition is not None and transport is not None:
            await composition.command_path_open(transport)

    async def _cleanup_data_port_discovery_timeout(self) -> None:
        """Release startup resources after data-port discovery times out."""
        h = self._host
        # Timeout happens after asyncio has consumed civ_sock; the datagram
        # transport owns closing it.  The audio socket has not been consumed.
        h._civ_sock_pending = None
        self._close_pending_sockets()
        if h._civ_transport is not None:
            try:
                await h._civ_transport.disconnect()
            except Exception:
                logger.debug(
                    "data-port cooldown cleanup: civ disconnect failed",
                    exc_info=True,
                )
            h._civ_transport = None
        try:
            if h._token:
                await self._send_token(0x01)
        except Exception:
            logger.debug(
                "data-port cooldown cleanup: token remove failed", exc_info=True
            )
        finally:
            try:
                await h._ctrl_transport.disconnect()
            except Exception:
                logger.debug(
                    "data-port cooldown cleanup: control disconnect failed",
                    exc_info=True,
                )
        h._conn_state = RadioConnectionState.DISCONNECTED
        h._civ_stream_ready = False
        h._civ_recovering = False

    async def disconnect(self) -> None:
        """Cleanly disconnect from the radio."""
        h = self._host
        self._renewal_waiter = None
        # A LAN audio standby (MOR-6892) still handshaking must not outlive
        # the session; closed before the CONNECTED check so an in-flight
        # connect's standby is stopped too.
        await self._close_audio_standby()
        if h._conn_state != RadioConnectionState.CONNECTED:
            return
        h._conn_state = RadioConnectionState.DISCONNECTING
        h._civ_resume_seq = None
        h._audio_resume_seq = None
        civ_rt = getattr(h, "_civ_runtime", None)
        if civ_rt is not None:
            civ_rt.advance_generation("disconnect")
        else:
            h._advance_civ_generation("disconnect")
        self._stop_watchdog()
        self._stop_token_renewal()
        stop_audio_wd = getattr(h, "_stop_audio_watchdog", None)
        if stop_audio_wd is not None:
            await stop_audio_wd()
        if h._audio_stream is not None:
            await h._audio_stream.stop_rx()
            await h._audio_stream.stop_tx()
            h._audio_stream = None
        h._pcm_tx_fmt = None
        h._pcm_rx_user_callback = None
        h._opus_rx_user_callback = None
        if h._audio_transport is not None:
            try:
                await self._send_audio_open_close(open_stream=False)
            except Exception:
                logger.debug("disconnect: audio open/close failed", exc_info=True)
            await h._audio_transport.disconnect()
            h._audio_transport = None
        if h._civ_transport:
            try:
                await self._send_open_close(open_stream=False)
            except Exception:
                logger.debug("disconnect: civ open/close failed", exc_info=True)
        # MOR-3807: stop the CI-V tasks even when the CI-V transport is
        # already gone, as ``release`` does; a surviving pump keeps its old
        # generation and drops every reply of the next session. A stop that
        # fails or is cancelled must not skip the remaining stops, the token
        # removal or the control disconnect: the first error is raised after
        # them, as ``IcomTransport.disconnect`` defers its initiating error.
        if civ_rt is not None:
            stops = (civ_rt.stop_data_watchdog, civ_rt.stop_worker, civ_rt.stop_pump)
        else:
            stops = (
                h._stop_civ_data_watchdog,
                h._stop_civ_worker,
                h._stop_civ_rx_pump,
            )
        stop_error: BaseException | None = None
        for stop in stops:
            try:
                await stop()
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                if stop_error is None:
                    stop_error = exc
        if h._civ_transport:
            await h._civ_transport.disconnect()
            h._civ_transport = None
        # Shield the token-remove on the graceful CONNECTED path too (A3-verifier
        # forward-note).  Now that recovery/shutdown can run this disconnect()
        # under asyncio cancellation (the lifecycle's teardown / SIGTERM
        # graceful-close cancels in-flight tasks), a pending cancel could
        # otherwise truncate the load-bearing token-remove mid-flight and leave
        # the radio's single-owner lock held.  ``asyncio.shield`` runs it to
        # completion even under a pending cancel, mirroring the already-shielded
        # token-remove in :meth:`release`.
        try:
            await asyncio.shield(self._send_token(0x01))
        except Exception:
            logger.debug("disconnect: token remove failed", exc_info=True)
        await h._ctrl_transport.disconnect()
        h._conn_state = RadioConnectionState.DISCONNECTED
        h._civ_stream_ready = False
        h._civ_recovering = False
        logger.info("Disconnected from %s:%d", h._host, h._port)
        if stop_error is not None:
            raise stop_error

    # ------------------------------------------------------------------
    # Packet-mechanism seam for the unified session lifecycle (task A2)
    # ------------------------------------------------------------------
    #
    # These methods are the demoted, pure-mechanism surface the
    # ``CoreRadioSessionLifecycle`` policy layer drives.  They contain NO
    # retry/sleep/cooldown — that policy lives in the lifecycle.  A3 wires an
    # adapter (``ControlPhaseSessionMechanism`` below) so the lifecycle owns
    # CONNECTING↔COOLDOWN and ``ControlPhaseRuntime`` owns packet I/O only.

    async def connect_attempt(self) -> "AttemptResult":
        """Perform ONE connect attempt (auth + CI-V port); classify the outcome.

        Pure mechanism: no retry, no cooldown sleep.  The release obligation is
        considered registered the instant auth succeeds — the lifecycle's RAII
        discharges it via :meth:`release` on every exit path.

        Returns an :class:`~rigplane.runtime.session_lifecycle.AttemptResult`:

        * ``CONNECTED`` — ``_connect_once`` reached CONNECTED;
        * ``SESSION_NOT_READY`` — civ_port==0 / data-port discovery cooldown;
        * ``SESSION_BUSY_REJECT`` — status (or auth) error 0xFFFFFFFF
          ("previous session still active"), or status error 0xFDFFFFFF
          (a client on another computer holds the session);
        * ``AUTH_CREDENTIALS`` — auth rejected with the *non-transient*
          credential error 0xFEFFFFFF.

        Classification rules (lifecycle Note 1; behaviour-preserving wiring):

        * ``_connect_once`` emits two transient signals:
          :class:`_DataPortDiscoveryCooldown` (CI-V data-port discovery timed
          out after a successful auth/status) → ``SESSION_NOT_READY``.  This
          mirrors the removed legacy ``connect()`` wrapper, which retried
          exactly this case (its ``_DATA_PORT_COOLDOWN_RETRIES`` loop) and
          let every other failure propagate.
        * :class:`_StatusBusyReject` (status-stage busy reject: 0xFFFFFFFF
          or foreign-holder 0xFDFFFFFF; see that class) → ``SESSION_BUSY_REJECT``.  The lifecycle releases
          the rejected attempt's token and logs in again instead of
          re-sending conninfo on it.
        * **Note 1 (auth over-hard-fail fix):** ``_connect_once`` raises
          :class:`AuthenticationError` for ANY ``auth.success == False`` — which
          covers BOTH 0xFEFFFFFF (wrong credentials, hard) AND 0xFFFFFFFF
          (previous session active, transient).  Only 0xFEFFFFFF maps to the
          non-retryable ``AUTH_CREDENTIALS``; any other auth failure (notably the
          0xFFFFFFFF busy reject surfaced at the auth stage) maps to the
          transient ``SESSION_BUSY_REJECT`` so a transient auth glitch is retried
          rather than permanently failed.
        * Every other ``ConnectionError`` (the radio definitively rejected the
          session/codec after ``_connect_once`` exhausted its own within-attempt
          fallbacks; CI-V/control open failure; startup-readiness abort) is a
          genuine HARD error and is **propagated unchanged** — it is NOT
          downgraded to a silent transient retry.
        """
        from rigplane.runtime.session_lifecycle import AttemptOutcome, AttemptResult

        h = self._host
        try:
            await self._connect_once()
        except _DataPortDiscoveryCooldown:
            return AttemptResult(AttemptOutcome.SESSION_NOT_READY)
        except _StatusBusyReject:
            return AttemptResult(AttemptOutcome.SESSION_BUSY_REJECT)
        except AuthenticationError:
            # Note 1: ONLY 0xFEFFFFFF is a hard credential failure.  Any other
            # auth failure (e.g. 0xFFFFFFFF "previous session active" surfaced at
            # the auth stage) is transient → cooldown-aware resident retry.
            if getattr(h, "_last_auth_error", 0) == 0xFEFFFFFF:
                return AttemptResult(AttemptOutcome.AUTH_CREDENTIALS)
            return AttemptResult(AttemptOutcome.SESSION_BUSY_REJECT)
        return AttemptResult(AttemptOutcome.CONNECTED)

    async def release(self) -> None:
        """Release the session UNCONDITIONALLY (token-remove + close + sockets).

        This is the guaranteed-release primitive (design §2.5).  Unlike
        :meth:`disconnect`, it does NOT early-return on
        ``conn_state != CONNECTED`` — a partially-claimed session (post-auth,
        pre-CONNECTED) is still released, closing graceful-close Holes 1/5/8.
        Idempotent: safe to call when nothing is claimed.
        """
        h = self._host
        self._renewal_waiter = None
        h._civ_resume_seq = None
        h._audio_resume_seq = None
        # A LAN audio standby (MOR-6892) still handshaking must not outlive
        # the release or publish to the slots cleared below.
        await self._close_audio_standby()
        # Best-effort teardown of any data/audio transports first (mirrors
        # disconnect ordering), then the always-sent token-remove.
        self._stop_watchdog()
        self._stop_token_renewal()
        # Retire the generation of any live CI-V task before closing
        # transports or accepting late replies.
        civ_rt = getattr(h, "_civ_runtime", None)
        if civ_rt is not None:
            civ_rt.advance_generation("release")
        else:
            h._advance_civ_generation("release")
        cancel_identity_read = getattr(h, "_cancel_identity_read", None)
        if cancel_identity_read is not None:
            cancel_identity_read()
        self._close_pending_sockets()
        # Stop the stream before the transport teardown, mirroring
        # ``disconnect``: a stale stream left in RECEIVING makes
        # ``_ensure_audio_transport`` return early, so the post-reconnect
        # audio recovery fails with "Cannot start RX in state receiving".
        if h._audio_stream is not None:
            with _suppress(Exception):
                await h._audio_stream.stop_rx()
            with _suppress(Exception):
                await h._audio_stream.stop_tx()
            h._audio_stream = None
        audio_t = getattr(h, "_audio_transport", None)
        if audio_t is not None:
            with _suppress(Exception):
                await self._send_audio_open_close(open_stream=False)
            with _suppress(Exception):
                await audio_t.disconnect()
            h._audio_transport = None
        civ_t = getattr(h, "_civ_transport", None)
        if civ_t is not None:
            with _suppress(Exception):
                await self._send_open_close(open_stream=False)
        # Stop tasks even if a failed attempt already cleared its transport.
        pump_cancelled = False
        if civ_rt is not None:
            with _suppress(Exception):
                await civ_rt.stop_data_watchdog()
            with _suppress(Exception):
                await civ_rt.stop_worker()
            with _suppress(Exception):
                pump_cancelled = await CivRuntime.defer_pump_cancellation(
                    civ_rt.stop_pump()
                )
        else:
            with _suppress(Exception):
                await h._stop_civ_data_watchdog()
            with _suppress(Exception):
                await h._stop_civ_worker()
            with _suppress(Exception):
                pump_cancelled = await CivRuntime.defer_pump_cancellation(
                    h._stop_civ_rx_pump()
                )
        if civ_t is not None:
            with _suppress(Exception):
                await civ_t.disconnect()
            h._civ_transport = None
        # The token-remove is the load-bearing release: send it whenever a
        # control transport exists, regardless of conn_state.
        #
        # Note 2 (release truncated by cancel): when release runs on the SIGTERM
        # graceful-close path (``CoreRadioSessionLifecycle.request_shutdown`` →
        # teardown) a fresh cancellation may already be pending on this task.
        # The earlier ``await``s here (audio/CI-V disconnect) do NOT swallow
        # ``CancelledError`` — only ``Exception`` — so an un-shielded await
        # before the token-remove could be cancelled mid-flight and skip it.
        # ``asyncio.shield`` runs the token-remove to completion even under a
        # pending cancel, guaranteeing the radio is freed within the close
        # deadline.  We re-suppress here because ``shield`` re-raises the
        # outer ``CancelledError`` once the shielded coroutine finishes.
        ctrl_t = getattr(h, "_ctrl_transport", None)
        if ctrl_t is not None and h._token:
            with _suppress(Exception):
                await asyncio.shield(self._send_token(0x01))
        if ctrl_t is not None:
            with _suppress(Exception):
                await asyncio.shield(ctrl_t.disconnect())
        h._conn_state = RadioConnectionState.DISCONNECTED
        h._civ_stream_ready = False
        h._civ_recovering = False
        if pump_cancelled:
            raise asyncio.CancelledError

    def _control_session_kept(self) -> bool:
        """Whether an established control session is still there to reuse.

        ``IcomTransport.connect``/``reconnect`` leave the transport
        CONNECTING until ``_connect_once`` marks it, so an open UDP socket
        alone is no session.  Transport doubles without a ``state``
        attribute count as established.
        """
        ctrl = self._host._ctrl_transport
        return (
            ctrl is not None
            and getattr(ctrl, "_udp_transport", None) is not None
            and getattr(ctrl, "state", ConnectionState.CONNECTED)
            is ConnectionState.CONNECTED
        )

    def last_control_packet_at(self) -> float | None:
        """Monotonic time of the kept control session's last packet.

        ``None`` when no control session is kept.
        """
        if not self._control_session_kept():
            return None
        last = getattr(self._host._ctrl_transport, "last_rx_monotonic", None)
        return last if isinstance(last, float) else None

    async def soft_reconnect(self) -> None:
        """Reconnect CI-V transport using existing control session."""
        h = self._host
        if h._civ_transport is not None:
            now = time.monotonic()
            last_data = getattr(h, "_last_civ_data_received", None)
            transport_open = (
                getattr(h._civ_transport, "_udp_transport", None) is not None
            )
            data_flowing = isinstance(last_data, (int, float)) and (
                now - float(last_data)
            ) <= getattr(h, "_civ_ready_idle_timeout", 3.0)
            # MOR-6385: the no-op also requires a live control session. An
            # open CI-V transport with data flowing says nothing about the
            # control channel — with the control transport closed (or never
            # marked CONNECTED by ``_connect_once``) a no-op would report
            # the radio connected and ready with no control session and
            # nothing repairing it. Same gate as the full-connect branch
            # below.
            control_live = self._control_session_kept()
            if transport_open and data_flowing and control_live:
                h._conn_state = RadioConnectionState.CONNECTED
                h._civ_stream_ready = True
                h._civ_recovering = False
                # ``data_flowing`` being True implies ``last_data`` is numeric;
                # re-narrow for mypy so ``float(last_data)`` type-checks.
                assert isinstance(last_data, (int, float))
                logger.info(
                    "civ.soft_reconnect.noop",
                    extra={
                        "reason": "already_open_data_flowing",
                        "civ_idle_seconds": now - float(last_data),
                    },
                )
                return
            # Transport object exists but the stream is stalled (no data is
            # flowing) or the control session is dead.  Returning here is
            # the freeze bug (#1217): recovery would never progress past
            # one attempt because the watchdog has already exited and
            # nothing re-arms it.  Tear the stalled transport down so this
            # call falls through to the genuine rebuild path below, which
            # re-establishes CI-V (or, with the control session dead, runs
            # the full connect) and re-arms the watchdog.
            logger.warning(
                "civ.soft_reconnect.already_open_stalled",
                extra={
                    "transport_open": transport_open,
                    "data_flowing": data_flowing,
                    "control_live": control_live,
                    "action": "tearing_down_stalled_transport_for_rebuild",
                },
            )
            async with release_managed_tx_before_retirement(
                h, h._civ_transport, eligible=transport_open
            ):
                await h._force_cleanup_civ()
            if h._civ_transport is not None:
                # Defensive: _force_cleanup_civ normally nulls the transport.
                # If a subclass/mock left it set, do not loop forever — bail.
                return
        if not self._control_session_kept():
            logger.info(
                "soft_reconnect: control session not established, doing full connect"
            )
            # The legacy ``connect()`` retry wrapper was removed in A3; the
            # lifecycle owns retry.  A full re-establish here is a single
            # mechanism attempt (``_connect_once``); the lifecycle's RECOVERING
            # accounting / exhaustion handles repeated failures.
            audio_runtime = getattr(h, "_audio_runtime", None)
            audio_snapshot = (
                audio_runtime.capture_snapshot() if audio_runtime is not None else None
            )
            teardown_audio = getattr(h, "_teardown_audio_transport", None)
            if teardown_audio is not None:
                try:
                    await teardown_audio()
                except Exception:
                    logger.debug("soft_reconnect: audio teardown failed", exc_info=True)
            if getattr(h._ctrl_transport, "_udp_transport", None) is not None:
                # Open but not CONNECTED: ``_connect_once`` opens a new
                # endpoint on this transport without closing this one.
                with _suppress(Exception):
                    await h._ctrl_transport.disconnect()
            from rigplane.runtime.session_lifecycle import AttemptOutcome

            outcome = (await self.connect_attempt()).outcome
            if outcome is AttemptOutcome.SESSION_BUSY_REJECT:
                # MOR-6378: release the refused login, sockets and token
                # and fail this attempt with the busy error, so the
                # recovery loop paces the fresh login with the busy
                # cooldown instead of the recovery backoff.
                error_val = h._last_status_error or h._last_auth_error
                await self.release()
                # The wait that follows must read as recovery, not as the
                # release's DISCONNECTED: a user Connect then joins it.
                h._conn_state = RadioConnectionState.RECONNECTING
                raise RadioSessionBusyError(
                    f"Radio rejected session allocation during recovery "
                    f"(error=0x{error_val:08X}). "
                    f"{_session_reject_hint(error_val)}"
                )
            if outcome is AttemptOutcome.AUTH_CREDENTIALS:
                raise AuthenticationError(
                    f"Authentication failed (error=0x{h._last_auth_error:08X})"
                )
            if outcome is not AttemptOutcome.CONNECTED:
                raise ConnectionError("Radio session not ready during recovery")
            # Epochs for the audio tail below: ``_connect_once`` just
            # advanced this reconnect's own generation, so capture them
            # here — a soft_disconnect completing while the tail runs
            # (readiness wait, initial fetch) must read as moved on.
            # The fresh standby ``_connect_once`` established needs no
            # rotation in the tail.
            reconnect_civ_epoch = h._civ_epoch
            reconnect_owner_stop_epoch = h._owner_stop_epoch
            # A quiet login may have queued the normal connect tail. Take
            # ownership before yielding so only the recovery tail publishes.
            cancel_connect_tail = getattr(h, "_cancel_connect_tail", None)
            if cancel_connect_tail is not None:
                cancel_connect_tail()
            await self._wait_for_reconnect_ready()
            await self._after_reconnect_parts(
                audio_runtime,
                audio_snapshot,
                reconnect_civ_epoch=reconnect_civ_epoch,
                reconnect_owner_stop_epoch=reconnect_owner_stop_epoch,
                fresh_audio_standby=True,
            )
            return

        h._conn_state = RadioConnectionState.CONNECTING
        h._civ_stream_ready = False
        h._civ_recovering = True

        # Tear down the audio transport BEFORE the CI-V rebuild and re-arm it
        # AFTER, mirroring the audio-before-civ order in ``disconnect()``.  Soft
        # reconnect is the repair path for a dropped LAN audio sub-stream too:
        # without an explicit teardown the stale audio-UDP socket FD leaks and
        # the next ``_ensure_audio_transport`` re-arm raises
        # ``RuntimeError: File descriptor ... is used by transport`` — RX never
        # recovers.  Snapshot live demand first so the re-arm can restore it.
        audio_runtime = getattr(h, "_audio_runtime", None)
        audio_snapshot = (
            audio_runtime.capture_snapshot() if audio_runtime is not None else None
        )
        teardown_audio = getattr(h, "_teardown_audio_transport", None)
        if teardown_audio is not None:
            try:
                await teardown_audio()
            except Exception:
                logger.debug("soft_reconnect: audio teardown failed", exc_info=True)

        from rigplane.transport import IcomCivTransport

        requested_local_port = getattr(h, "_civ_local_port", 0)
        h._civ_transport = IcomCivTransport()
        try:
            await h._civ_transport.connect(
                h._host,
                h._civ_port,
                local_host=getattr(h, "_local_bind_host", None),
                local_port=requested_local_port,
            )
        except (OSError, TimeoutError) as exc:
            # ``connect`` resets the numbering to 0 before discovery, and a
            # rebuild that failed never carried this session's numbering:
            # drop it without recording ``send_seq``, or a later attempt
            # resumes 0 and the radio ignores the packets of the session it
            # still holds.  Close it only when it actually holds an
            # endpoint: ``IcomTransport.connect`` sets ``_udp_transport``
            # only once the datagram endpoint exists, so a bind failure
            # (nothing open) has no socket to close, while a discovery
            # timeout is bound to the fixed local CI-V port the next
            # attempt needs and must be closed.
            failed = h._civ_transport
            if (
                failed is not None
                and getattr(failed, "_udp_transport", None) is not None
            ):
                with _suppress(Exception):
                    await failed.disconnect()
            h._civ_transport = None
            ctrl_alive = getattr(h, "control_connected", False)
            h._conn_state = (
                RadioConnectionState.RECONNECTING
                if ctrl_alive
                else RadioConnectionState.DISCONNECTED
            )
            h._civ_stream_ready = False
            h._civ_recovering = ctrl_alive
            raise ConnectionError(f"Failed to reconnect CI-V: {exc}") from exc

        if h._civ_resume_seq is not None:
            # ``connect`` reset the numbering to 0; continue that of the CI-V
            # transport torn down on this session.
            h._civ_transport.send_seq = h._civ_resume_seq

        h._civ_transport.start_ping_loop()
        h._civ_transport.start_retransmit_loop()
        h._civ_transport.start_idle_loop()
        await self._send_open_close(open_stream=True)

        civ_rt = getattr(h, "_civ_runtime", None)
        if civ_rt is not None:
            civ_rt.advance_generation("soft_reconnect")
        else:
            h._advance_civ_generation("soft_reconnect")
        # Epochs for the audio tail below: captured right after this
        # reconnect's own generation advance, so a soft_disconnect that
        # completes while the tail runs (readiness wait, initial fetch)
        # reads as moved on and no audio opens over the retained
        # control session.
        reconnect_civ_epoch = h._civ_epoch
        reconnect_owner_stop_epoch = h._owner_stop_epoch
        h._civ_last_waiter_gc_monotonic = time.monotonic()
        if civ_rt is not None:
            await civ_rt.stop_pump()
            civ_rt.start_pump()
        else:
            await h._stop_civ_rx_pump()
            h._start_civ_rx_pump()
        h._conn_state = RadioConnectionState.CONNECTED
        setattr(h._civ_transport, "_udp_error_count", 0)
        self._start_token_renewal()
        if h._auto_reconnect:
            self._start_watchdog()
        if civ_rt is not None:
            civ_rt.start_worker()
            civ_rt.start_data_watchdog()
        else:
            h._start_civ_worker()
            h._start_civ_data_watchdog()
        # The open path carries a release the shutdown drain owes before the
        # identity read wakes the stream.
        await self._offer_open_command_path()
        # Start the identity read that wakes the rebuilt CI-V stream.
        start_identity_read = getattr(h, "_start_identity_read", None)
        if start_identity_read is not None:
            start_identity_read()
        await self._wait_for_reconnect_ready()
        logger.info("Soft reconnect to %s (civ=%d)", h._host, h._civ_port)
        await self._after_reconnect_parts(
            audio_runtime,
            audio_snapshot,
            reconnect_civ_epoch=reconnect_civ_epoch,
            reconnect_owner_stop_epoch=reconnect_owner_stop_epoch,
        )

    async def _wait_for_reconnect_ready(self) -> None:
        """Require real CI-V data before running the recovery tail."""
        h = self._host
        if getattr(h, "radio_ready", None) is None:
            return
        try:
            await wait_for_radio_startup_ready(
                h,  # type: ignore[arg-type]
                timeout=getattr(h, "_timeout", 5.0),
                component="soft reconnect",
                # A switched-off radio still answers, with refusals.
                any_reply=True,
            )
        except (RuntimeError, asyncio.CancelledError) as exc:
            cancel_identity_read = getattr(h, "_cancel_identity_read", None)
            if cancel_identity_read is not None:
                cancel_identity_read()
            # A late reply on this stream could send the next attempt down
            # the no-op branch and skip the tail that re-arms managed TX.
            transport = h._civ_transport
            async with release_managed_tx_before_retirement(
                h,
                transport,
                eligible=getattr(transport, "_udp_transport", None) is not None,
            ):
                await h._force_cleanup_civ()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise ConnectionError(str(exc)) from exc

    async def _after_reconnect_parts(
        self,
        audio_runtime: object,
        audio_snapshot: object,
        *,
        reconnect_civ_epoch: int | None = None,
        reconnect_owner_stop_epoch: int | None = None,
        fresh_audio_standby: bool = False,
    ) -> None:
        """Run fail-soft re-arm, callback and audio after a recovered link.

        The audio tail is gated on the epochs the reconnect's own
        generation advance left behind: when the caller passes them, a
        soft_disconnect (or any owner stop / new generation) that
        completed while the tail ran means this session no longer owns
        the radio, and no audio rebuild or standby may open over the
        retained control session. Callers that pass nothing keep the
        previous behaviour (epochs read after the initial fetch).

        ``fresh_audio_standby`` skips the standby rotation: the recovery
        path through ``_connect_once`` already established one.
        """
        h = self._host
        start_identity_read = getattr(h, "_start_identity_read", None)
        if start_identity_read is not None:
            start_identity_read()
        # Managed TX is re-armed here, ahead of every reconnect consumer, so
        # the durable OFF a drop armed reaches the wire before any recovered
        # work does — and so it happens at all on a headless rig, which has no
        # ``_on_reconnect`` consumer to piggyback on. The rebind captures the
        # CI-V port this method just rebuilt, which is why it cannot run any
        # earlier. ``rearm_managed_tx`` is the only re-arm path there is: a
        # consumer that replaced the provider itself would retire the port this
        # call captured, taking the repaired transport down with it.
        #
        # Fail-soft, and by a different rule than the callback below: arming
        # already fails closed inside the radio (TX stays refused, the
        # supervisor stays published), so an exception escaping it is a
        # surprise worth a warning rather than a debug line — but never worth
        # failing a CI-V reconnect that otherwise succeeded.
        rearm_managed_tx = getattr(h, "rearm_managed_tx", None)
        if rearm_managed_tx is not None:
            try:
                await rearm_managed_tx()
            except Exception:
                logger.warning(
                    "soft_reconnect: managed TX re-arm failed", exc_info=True
                )

        scope_ready = getattr(h, "_scope_session_ready", None)
        if scope_ready is not None:
            await scope_ready()
        # The soft-recovery completion fetches the initial state here, in
        # the radio layer: a recovered link owes the same completion as a
        # fresh one (``_complete_connect``), and the web reconnect reacquire
        # (``_on_radio_reconnect`` → ``_refetch_and_reenable``) replays only
        # its web-epoch facts and never fetches — exactly one initial fetch
        # per connect completion (MOR-4382 double fetch). After the re-arm
        # and scope above, so a safety-owed OFF keeps wire priority over
        # these best-effort reads; and only while the link is answering —
        # the shared ``radio_ready`` signal the late-connect tail also waits
        # on. A recovery whose CI-V is still silent skips the fetch instead
        # of burning read timeouts ahead of the callback and audio below;
        # its state stays as stale as a failed fetch would have left it,
        # and the next recovery fetches again.
        link_ready = getattr(h, "radio_ready", True)
        if link_ready:
            fetch_initial_state = getattr(h, "_fetch_initial_state", None)
            if fetch_initial_state is not None:
                await fetch_initial_state()
        on_reconnect = getattr(h, "_on_reconnect", None)
        if on_reconnect is not None:
            try:
                on_reconnect()
            except Exception:
                logger.debug(
                    "soft_reconnect: _on_reconnect callback failed", exc_info=True
                )

        # Re-arm the audio transport on a fresh FD and restore any live
        # demand. Each failed attempt logs a WARNING with the cause.
        # ``AudioRecoveryState.FAILED`` reaches ``on_audio_recovery`` at most
        # once — only after the retrying ends with the transport still not
        # rebuilt, only when recovery was owed (the reconnect snapshot
        # holds audio demand and ``_auto_recover_audio`` is set, the same
        # gate the hard path and the audio watchdog apply before running
        # ``recover`` (radio_reconnect)), and only while ownership is
        # unchanged: the hard path returns silently on an owner stop and
        # a new CI-V generation runs its own recovery, so this tail
        # stays silent too. With nothing owed, exactly one best-effort
        # attempt runs and its failure stays a WARNING. On the
        # identity-hold path this tail runs in a task ``disconnect()`` cannot
        # cancel, so unchanged CI-V / owner-stop epochs are the only
        # ownership guard: they are re-read after every backoff sleep,
        # immediately before the attempt they authorize, and once more
        # before the post-success ``recover`` and the FAILED report.
        # ``_ensure_audio_transport`` captures the same epochs at entry
        # and re-checks them after acquiring its lock and after
        # ``connect()``. Bounded/safe:
        # failures are never raised, so a CI-V soft reconnect still
        # succeeds even if audio cannot be re-established.
        ensure_audio = getattr(h, "_ensure_audio_transport", None)
        if ensure_audio is not None:
            owed = audio_snapshot is not None and getattr(
                h, "_auto_recover_audio", False
            )
            if reconnect_civ_epoch is None:
                reconnect_civ_epoch = getattr(h, "_civ_epoch", None)
            if reconnect_owner_stop_epoch is None:
                reconnect_owner_stop_epoch = getattr(h, "_owner_stop_epoch", None)
            civ_epoch = reconnect_civ_epoch
            owner_stop_epoch = reconnect_owner_stop_epoch

            def _ownership_moved_on() -> bool:
                return (
                    getattr(h, "_civ_epoch", None) != civ_epoch
                    or getattr(h, "_owner_stop_epoch", None) != owner_stop_epoch
                )

            if _ownership_moved_on():
                # A soft_disconnect (or any owner stop / new CI-V
                # generation) completed while the tail ran: this session
                # no longer owns the radio, so no audio opens over the
                # retained control session — neither a standby nor a
                # rebuild.
                logger.debug(
                    "soft_reconnect: ownership moved on during reconnect "
                    "tail; skipping audio rotation and re-arm"
                )
                return

            if not fresh_audio_standby and getattr(h, "_audio_transport", None) is None:
                # Close the pre-reconnect standby and serve a fresh one on
                # the session's fixed local audio port, so the reconnected
                # session keeps the radio's audio channel served even with
                # no audio demand. The re-arm below adopts it. Skipped
                # while the adopted transport lives: it already serves the
                # channel, and a parallel standby would fork the radio's
                # single audio destination onto itself.
                await self._rotate_audio_standby()

            rearmed = False
            for attempt in range(1, self._SOFT_AUDIO_REBUILD_ATTEMPTS + 1):
                if attempt > 1:
                    await asyncio.sleep(self._SOFT_AUDIO_REBUILD_BACKOFF_S)
                    if _ownership_moved_on():
                        # An owner stop or a new CI-V generation landed
                        # inside the backoff sleep: this session no longer
                        # owns the radio, so no further rebuild attempt.
                        break
                try:
                    await ensure_audio()
                    rearmed = True
                    break
                except Exception as exc:
                    if not owed or attempt >= self._SOFT_AUDIO_REBUILD_ATTEMPTS:
                        logger.warning(
                            "soft_reconnect: audio re-arm failed on attempt %d/%d: %s",
                            attempt,
                            self._SOFT_AUDIO_REBUILD_ATTEMPTS,
                            exc,
                        )
                        break
                    logger.warning(
                        "soft_reconnect: audio re-arm failed on attempt %d/%d: "
                        "%s; retrying while this session owns the radio",
                        attempt,
                        self._SOFT_AUDIO_REBUILD_ATTEMPTS,
                        exc,
                    )
            if not rearmed and owed and not _ownership_moved_on():
                on_audio_recovery = getattr(h, "_on_audio_recovery", None)
                if on_audio_recovery is not None:
                    on_audio_recovery(AudioRecoveryState.FAILED)
            elif rearmed and owed and not _ownership_moved_on():
                # ``ensure_audio()`` is itself an await, so ownership may
                # have moved on while the rebuild ran. Re-check before
                # restoring demand, mirroring the hard path's post-connect
                # owner-stop check.
                recover = getattr(audio_runtime, "recover", None)
                if recover is not None:
                    try:
                        await recover(audio_snapshot)
                    except Exception:
                        logger.debug(
                            "soft_reconnect: audio recovery failed", exc_info=True
                        )

    async def _send_token_ack(self) -> None:
        h = self._host
        pkt = bytearray(TOKEN_ACK_SIZE)
        struct.pack_into("<I", pkt, 0x00, TOKEN_ACK_SIZE)
        struct.pack_into("<I", pkt, 0x08, h._ctrl_transport.my_id)
        struct.pack_into("<I", pkt, 0x0C, h._ctrl_transport.remote_id)
        struct.pack_into(">I", pkt, 0x10, TOKEN_ACK_SIZE - 0x10)
        pkt[0x14] = 0x01
        pkt[0x15] = 0x02
        struct.pack_into(">H", pkt, 0x16, h._auth_seq)
        h._auth_seq += 1
        struct.pack_into("<H", pkt, 0x1A, h._tok_request)
        struct.pack_into("<I", pkt, 0x1C, h._token)
        struct.pack_into(">H", pkt, 0x24, 0x0798)
        await h._ctrl_transport.send_tracked(bytes(pkt))
        logger.debug("Token ack sent")

    def _on_conninfo_notice(self, data: bytes) -> None:
        """A 0x90 notice on the control port. On the IC-7610, busy=0 is sent when the radio drops our streams.

        Runs inside the datagram callback, so it only reads the flag and asks
        the CI-V runtime to recover. busy=1 is our own connect or another
        client logging in from our address; those leave the session alone.
        """
        busy = struct.unpack_from("<I", data, 0x60)[0]
        if busy != 0:
            logger.debug("conninfo notice busy=%d, session left alone", busy)
            return
        logger.warning(
            "conninfo notice: radio reported the LAN session free (busy=0), "
            "requesting recovery now"
        )
        self._host._civ_runtime.request_recovery_now(
            "radio reported the LAN session free (conninfo busy=0)"
        )

    def _on_token_reply(self, data: bytes) -> None:
        token = struct.unpack_from("<I", data, 0x1C)[0]
        if data[0x14] != 0x02 or data[0x15] != 0x05 or token != self._host._token:
            return
        result = struct.unpack_from("<I", data, self._RENEWAL_RESPONSE_OFFSET)[0]
        if result == self._RENEWAL_OK:
            self._renewal_answered_at = time.monotonic()
            holds = True
            logger.info("token renewal answered: accepted")
        elif result == self._RENEWAL_REJECT:
            holds = False
            logger.warning("token renewal answered: rejected")
        else:
            logger.warning("token renewal answered: unknown result 0x%08X", result)
            return
        waiter = self._renewal_waiter
        if waiter is not None:
            if not waiter.done():
                waiter.set_result(holds)
        elif not holds:
            self._host._civ_runtime.request_recovery_now(
                "control token renewal rejected"
            )

    async def probe_control_session(self) -> str | None:
        """Ask the radio, by token renewal, whether it still holds our session.

        Returns None on an OK answer; otherwise why the session is dead:
        ``"reject"`` on a rejected renewal, ``"no renewal answer"`` when
        ``_RENEWAL_PROBE_ATTEMPTS`` renewals each go unanswered for
        ``_RENEWAL_PROBE_TIMEOUT_S``.
        """
        loop = asyncio.get_running_loop()
        try:
            for _ in range(self._RENEWAL_PROBE_ATTEMPTS):
                waiter: asyncio.Future[bool] = loop.create_future()
                self._renewal_waiter = waiter
                await self._send_token(0x05)
                try:
                    holds = await asyncio.wait_for(
                        waiter, self._RENEWAL_PROBE_TIMEOUT_S
                    )
                except asyncio.TimeoutError:
                    continue
                return None if holds else "reject"
            return "no renewal answer"
        finally:
            self._renewal_waiter = None

    def renewal_unanswered(self) -> bool:
        """The last renewal sent has had no OK answer for over the probe timeout."""
        sent = self._renewal_sent_at
        if sent is None:
            return False
        answered = self._renewal_answered_at
        if answered is not None and answered >= sent:
            return False
        return time.monotonic() - sent > self._RENEWAL_PROBE_TIMEOUT_S

    async def _receive_guid(self) -> bytes | None:
        await asyncio.sleep(0.3)
        guid = None
        h = self._host
        for _ in range(30):
            try:
                d = await h._ctrl_transport.receive_packet(timeout=0.1)
                if len(d) == CONNINFO_SIZE:
                    guid = d[0x20:0x30]
                    logger.debug("Got radio GUID: %s", guid.hex())
            except asyncio.TimeoutError:
                break
        return guid

    async def _send_conninfo(
        self,
        guid: bytes | None,
        civ_local_port: int = 0,
        audio_local_port: int = 0,
    ) -> None:
        h = self._host
        contract = h._audio_stream_contract
        conninfo = build_conninfo_packet(
            sender_id=h._ctrl_transport.my_id,
            receiver_id=h._ctrl_transport.remote_id,
            username=h._username,
            token=h._token,
            tok_request=h._tok_request,
            # R59/MOR-2425: a host that cannot name a radio puts no rig name
            # on the wire. ``ControlPhaseHost`` does not declare ``model``;
            # ``CoreRadio``, the only host built in ``src/``, always has it.
            radio_name=getattr(h, "model", "unspecified"),
            mac_address=b"\x00" * 6,
            auth_seq=h._auth_seq,
            guid=guid,
            rx_codec=int(contract.rx_codec),
            tx_codec=int(contract.tx_codec),
            rx_sample_rate=contract.rx_sample_rate_hz,
            tx_sample_rate=contract.tx_sample_rate_hz,
            civ_local_port=civ_local_port,
            audio_local_port=audio_local_port,
        )
        h._auth_seq += 1
        await h._ctrl_transport.send_tracked(conninfo)
        logger.debug(
            "Conninfo sent (civ_local=%d, audio_local=%d)",
            civ_local_port,
            audio_local_port,
        )

    async def _receive_civ_port(self) -> int:
        h = self._host
        deadline = time.monotonic() + 2.0
        civ_port = 0
        status_packets_seen = 0
        while time.monotonic() < deadline:
            try:
                remaining = max(0.1, deadline - time.monotonic())
                d = await h._ctrl_transport.receive_packet(timeout=min(remaining, 0.3))
                if len(d) != STATUS_SIZE:
                    continue
                status = parse_status_response(d)
                got_civ: int = status.civ_port
                got_audio: int = status.audio_port
                status_packets_seen += 1
                h._last_status_error = status.error
                logger.info(
                    "Status: civ_port=%d, audio_port=%d, error=0x%08X, disconnected=%s",
                    got_civ,
                    got_audio,
                    status.error,
                    status.disconnected,
                )
                if got_audio > 0:
                    h._audio_port = got_audio
                if status.error in (0xFFFFFFFF, 0xFDFFFFFF):
                    logger.warning(
                        "Status indicates session rejection (error=0x%08X); "
                        "forcing retry/cooldown path",
                        status.error,
                    )
                    return 0
                if got_civ > 0:
                    return got_civ
                if status_packets_seen >= 2:
                    logger.warning(
                        "Status packet has civ_port=0, falling back to default"
                    )
                    break
            except asyncio.TimeoutError:
                continue
        return civ_port

    async def _send_open_close(self, *, open_stream: bool) -> None:
        h = self._host
        if h._civ_transport is None:
            return
        await self._send_open_close_on_transport(
            h._civ_transport,
            send_seq=h._civ_send_seq,
            open_stream=open_stream,
        )
        h._civ_send_seq = (h._civ_send_seq + 1) & 0xFFFF

    async def _send_audio_open_close(self, *, open_stream: bool) -> None:
        h = self._host
        if h._audio_transport is None:
            return
        await self._send_open_close_on_transport(
            h._audio_transport,
            send_seq=h._audio_send_seq,
            open_stream=open_stream,
        )
        h._audio_send_seq = (h._audio_send_seq + 1) & 0xFFFF

    async def _send_open_close_on_transport(
        self,
        transport: IcomTransport,
        *,
        send_seq: int,
        open_stream: bool,
    ) -> None:
        pkt = bytearray(OPENCLOSE_SIZE)
        struct.pack_into("<I", pkt, 0x00, OPENCLOSE_SIZE)
        struct.pack_into("<I", pkt, 0x08, transport.my_id)
        struct.pack_into("<I", pkt, 0x0C, transport.remote_id)
        struct.pack_into("<H", pkt, 0x10, 0x01C0)
        struct.pack_into(">H", pkt, 0x13, send_seq)
        pkt[0x15] = 0x04 if open_stream else 0x00
        await transport.send_tracked(bytes(pkt))
        logger.debug("OpenClose(%s) sent", "open" if open_stream else "close")

    async def _wait_for_packet(
        self, transport: IcomTransport, *, size: int, label: str
    ) -> bytes:
        deadline = time.monotonic() + 2.0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"{label} timed out")
            try:
                data: bytes = await transport.receive_packet(timeout=remaining)
            except asyncio.TimeoutError:
                raise TimeoutError(f"{label} timed out")
            if len(data) == size:
                return data
            logger.debug(
                "Skipping packet (len=%d) while waiting for %s", len(data), label
            )

    @staticmethod
    async def _flush_queue(transport: IcomTransport, max_pkts: int = 200) -> int:
        count = 0
        for _ in range(max_pkts):
            try:
                await transport.receive_packet(timeout=0.01)
                count += 1
            except asyncio.TimeoutError:
                break
        return count

    def _start_token_renewal(self) -> None:
        h = self._host
        if h._token_task is None or h._token_task.done():
            h._token_task = asyncio.create_task(self._token_renewal_loop())

    def _stop_token_renewal(self) -> None:
        h = self._host
        if h._token_task is not None and not h._token_task.done():
            h._token_task.cancel()
            h._token_task = None

    async def _token_renewal_loop(self) -> None:
        try:
            while self._token_session_alive():
                await asyncio.sleep(self.TOKEN_RENEWAL_INTERVAL)
                if not self._token_session_alive():
                    break
                try:
                    await self._send_token(0x05)
                    logger.debug("Token renewal sent")
                except Exception as exc:
                    logger.warning("Token renewal failed: %s", exc)
        except asyncio.CancelledError:
            pass

    def _token_session_alive(self) -> bool:
        h = self._host
        return h._conn_state == RadioConnectionState.CONNECTED

    async def _send_token(self, magic: int) -> None:
        h = self._host
        pkt = bytearray(self.TOKEN_PACKET_SIZE)
        struct.pack_into("<I", pkt, 0x00, self.TOKEN_PACKET_SIZE)
        struct.pack_into("<H", pkt, 0x04, 0x00)
        struct.pack_into("<I", pkt, 0x08, h._ctrl_transport.my_id)
        struct.pack_into("<I", pkt, 0x0C, h._ctrl_transport.remote_id)
        struct.pack_into(">I", pkt, 0x10, self.TOKEN_PACKET_SIZE - 0x10)
        pkt[0x14] = 0x01
        pkt[0x15] = magic
        struct.pack_into(">H", pkt, 0x16, h._auth_seq)
        h._auth_seq += 1
        struct.pack_into("<H", pkt, 0x1A, h._tok_request)
        struct.pack_into(">H", pkt, 0x24, 0x0798)
        struct.pack_into("<I", pkt, 0x1C, h._token)
        if magic == 0x05:
            self._renewal_sent_at = time.monotonic()
        await h._ctrl_transport.send_tracked(bytes(pkt))

    def _start_watchdog(self) -> None:
        h = self._host
        if h._watchdog_task is None or h._watchdog_task.done():
            h._watchdog_task = asyncio.create_task(h._watchdog_loop())

    def _stop_watchdog(self) -> None:
        h = self._host
        if h._watchdog_task is not None and not h._watchdog_task.done():
            h._watchdog_task.cancel()
            h._watchdog_task = None

    def _stop_reconnect(self) -> None:
        h = self._host
        if h._reconnect_task is not None and not h._reconnect_task.done():
            # Never cancel the calling task itself; keep the handle so a
            # later owner stop can still cancel it.
            if h._reconnect_task is asyncio.current_task():
                return
            h._reconnect_task.cancel()
        h._reconnect_task = None


class ControlPhaseSessionMechanism:
    """Production :class:`~rigplane.runtime.session_lifecycle.SessionMechanism`.

    Adapts a :class:`ControlPhaseRuntime` (the packet I/O mechanism) to the
    :class:`SessionMechanism` protocol the :class:`CoreRadioSessionLifecycle`
    policy layer drives (task A3).  One :meth:`connect_attempt` per lifecycle
    attempt; :meth:`release` for guaranteed teardown; :meth:`soft_reconnect_once`
    for recovery; a discovery-based :meth:`scan`.

    The lifecycle owns CONNECTING↔COOLDOWN retry; this adapter performs no
    sleeps or retries of its own beyond the packet-mechanism internals of
    ``_connect_once``.
    """

    def __init__(
        self,
        control_phase: ControlPhaseRuntime,
        *,
        discover_fn: "_DiscoverFn | None" = None,
    ) -> None:
        self._cp = control_phase
        # Presence-probe discovery is INJECTED from an upper layer (CLI/web).
        # ``rigplane.runtime`` may not import ``rigplane.backends`` (layered
        # architecture, enforced by import-linter), so the lifecycle's
        # ``scan()`` borrows a discovery callable supplied by the caller rather
        # than importing ``backends.discovery`` here.
        self._discover_fn = discover_fn

    async def connect_attempt(self) -> "AttemptResult":
        return await self._cp.connect_attempt()

    async def release(self) -> None:
        """Guaranteed release (token-remove + close).

        When a full CONNECTED session exists, route through the graceful
        :meth:`ControlPhaseRuntime.disconnect` (audio/CI-V teardown, generation
        advance, token-remove) so observable teardown behaviour is unchanged.
        Otherwise fall through to the unconditional :meth:`ControlPhaseRuntime.
        release`, which still token-removes a partially-claimed session (Holes
        1/5/8).  Both are idempotent.

        Supervised TX is stopped first (MOR-1016).  This is the single funnel
        every lifecycle path that gives the session up goes through, and it is
        the only one of them ``CoreRadio.disconnect()`` does not sit above:
        ``request_shutdown()`` (the SIGTERM hook) and recovery exhaustion reach
        it directly, and before this they closed the transport with the
        supervisor still armed over the captured CI-V port — a SIGTERM'd
        process left a possibly-keyed rig with no release even attempted.
        """
        h = self._cp._host
        transport = getattr(h, "_civ_transport", None)
        async with release_managed_tx_before_retirement(
            h,
            transport,
            eligible=getattr(transport, "_udp_transport", None) is not None,
        ):
            await self._shutdown_supervised_tx(h)
            if getattr(h, "_conn_state", None) is RadioConnectionState.CONNECTED:
                # Full graceful teardown (audio/CI-V stop, generation advance,
                # token-remove, ctrl disconnect).  This already sends token-remove,
                # so do NOT also run the partial-claim ``release`` afterwards.
                await self._cp.disconnect()
                return
            await self._cp.release()

    @staticmethod
    async def _shutdown_supervised_tx(host: object) -> None:
        """Run the host's managed-TX teardown ahead of the session release.

        Ordering, boundedness and fail-softness all belong to
        ``CoreRadio._shutdown_managed_tx`` — the durable OFF must go out while
        the CI-V path can still carry it, and a supervisor wedged on a rig that
        stopped answering must not hold the socket close (the de-key of last
        resort) open behind it.  Nothing is re-implemented here; this is only
        the second call site, and deliberately without a second ``except``:
        that method already catches its own timeout and every ``Exception``
        around the shutdown and clears its members in ``finally``, so wrapping
        it again could only hide a break in that contract — and would hide it
        from the very ordering assertion below, since an exception raised here
        skips the session close this method is supposed to precede.

        **Idempotent by construction, and relied upon as such.**
        ``CoreRadio.disconnect()`` runs the same teardown one level above,
        because the lifecycle may treat its own ``disconnect()`` as a no-op
        (nothing claimed) and never reach this method at all.  When both do
        run, the second finds ``_managed_tx_runtime is None`` — the first
        call's ``finally`` cleared it — and returns without touching anything.

        ``getattr`` rather than a direct call: ``ControlPhaseHost`` is a
        Protocol, and a host that never assembles managed TX (a backend, a test
        double) simply has nothing to tear down.  Same idiom as
        ``_stop_audio_watchdog`` in :meth:`ControlPhaseRuntime.disconnect`.

        Side benefit worth naming, because it looks accidental otherwise: this
        await also unwedges a 3.11-only teardown hang.  ``_arm_managed_tx``'s
        PTT probe is the last thing ``connect()`` does, and when it times out
        its ``asyncio.wait_for`` cancels the in-flight CI-V execute task.  On
        3.12+ ``wait_for`` is built on ``asyncio.timeouts``, which unwinds the
        probing task through ``__aexit__`` and costs enough loop ticks for the
        commander worker to drain that cancelled execute before ``connect()``
        returns.  3.11's future-juggling ``wait_for`` returns in fewer ticks,
        so the worker is still parked on ``await execute_task`` when teardown
        arrives — and ``IcomCommander._loop`` classifies the cancel it then
        receives by ``item.future.cancelled()``, which the probe's timeout
        already set.  The worker's own ``stop()`` cancel is read as the
        caller's, swallowed by the ``continue``, and ``stop()`` waits on a
        worker that has gone back to ``queue.get()`` forever.  Any yield before
        the release closes that window; this one is here for the production
        reason above, and the commander's cancel classification is the real
        (pre-existing, managed-TX-independent) bug behind the hang.
        """
        shutdown = getattr(host, "_shutdown_managed_tx", None)
        if shutdown is None:
            return
        await shutdown()

    def last_control_packet_at(self) -> float | None:
        return self._cp.last_control_packet_at()

    async def soft_reconnect_once(self) -> None:
        await self._cp.soft_reconnect()

    async def scan(
        self, targets: list[str] | None, *, timeout: float
    ) -> list["RadioPresence"]:
        from rigplane.runtime.session_lifecycle import RadioPresence

        if self._discover_fn is None:
            raise NotImplementedError(
                "lifecycle scan() requires a discovery callable; construct "
                "ControlPhaseSessionMechanism with discover_fn= from an upper "
                "layer (e.g. rigplane.backends.discovery.discover_lan_radios)."
            )
        found = await self._discover_fn(timeout=timeout)
        presences = [
            RadioPresence(
                host=str(r["host"]),
                remote_id=int(cast("SupportsInt", r["remote_id"])),
            )
            for r in found
        ]
        if targets is not None:
            wanted = set(targets)
            presences = [p for p in presences if p.host in wanted]
        return presences
