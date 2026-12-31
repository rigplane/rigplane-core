"""Tests for IcomRadio connect/disconnect lifecycle and internal helpers."""

import asyncio
import contextlib
import struct
import time
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from rigplane.core.exceptions import RadioSessionBusyError
from rigplane.exceptions import (
    ConnectionError,
    TimeoutError,
)
from rigplane.radio import (
    CONNINFO_SIZE,
    IcomRadio,
    STATUS_SIZE,
    TOKEN_ACK_SIZE,
)
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.audio import AudioState
from rigplane.audio.route import AudioConfigSource
from rigplane.profiles import RadioProfile
from rigplane.runtime._control_phase import ControlPhaseRuntime, _session_reject_hint
from rigplane.runtime import session_lifecycle as session_lifecycle_module
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.runtime.session_lifecycle import (
    AttemptOutcome,
    AttemptResult,
    CoreRadioSessionLifecycle,
    LifecycleState,
)
from rigplane.transport import ConnectionState
from rigplane.types import AudioCodec

from rigplane_testkit.icom import MockIcomRadio

from _perf_helpers import fast_connect
from test_radio import MockTransport
from test_session_lifecycle import FakeMechanism


# ---------------------------------------------------------------------------
# Extended MockTransport for connection tests
# ---------------------------------------------------------------------------


class ConnectMockTransport(MockTransport):
    """Extended mock that simulates the connection handshake."""

    def __init__(self) -> None:
        super().__init__()
        self.state = ConnectionState.DISCONNECTED
        self.connect_count = 0
        self.disconnect_count = 0

    async def connect(
        self,
        host: str,
        port: int,
        *,
        local_host: str | None = None,
        local_port: int = 0,
        sock: "object | None" = None,
    ) -> None:
        self.connect_count += 1
        self.connected = True
        self.state = ConnectionState.CONNECTING
        self.connect_args = {
            "host": host,
            "port": port,
            "local_host": local_host,
            "local_port": local_port,
        }

    async def disconnect(self) -> None:
        self.disconnect_count += 1
        await super().disconnect()

    async def reconnect(
        self,
        host: str,
        port: int,
        *,
        local_host: str | None = None,
    ) -> None:
        self.connected = True
        self.state = ConnectionState.CONNECTING
        self.reconnect_args = {
            "host": host,
            "port": port,
            "local_host": local_host,
        }

    def start_ping_loop(self) -> None:
        pass

    def start_retransmit_loop(self) -> None:
        pass

    def start_idle_loop(self) -> None:
        pass


def _lan_profile_without_codec_preference() -> RadioProfile:
    return RadioProfile(
        id="test-lan",
        model="Test LAN",
        civ_addr=0x98,
        receiver_count=1,
        capabilities=frozenset({"lan"}),
        cmd29_routes=frozenset(),
        has_lan=True,
    )


def _build_login_response(
    success: bool = True,
    token: int = 0x12345678,
    tok_request: int = 0xABCD,
) -> bytes:
    """Build a fake 0x60-byte login response."""
    pkt = bytearray(0x60)
    struct.pack_into("<I", pkt, 0, 0x60)
    struct.pack_into("<H", pkt, 4, 0x00)
    if success:
        struct.pack_into("<I", pkt, 0x1C, token)
        struct.pack_into("<H", pkt, 0x1A, tok_request)
        struct.pack_into("<I", pkt, 0x20, 0x00000000)  # error = 0 (success)
    else:
        struct.pack_into("<I", pkt, 0x20, 0xFEFFFFFF)  # error = auth fail
    return bytes(pkt)


def _build_conninfo() -> bytes:
    """Build a fake 0x90-byte conninfo from radio."""
    pkt = bytearray(CONNINFO_SIZE)
    struct.pack_into("<I", pkt, 0, CONNINFO_SIZE)
    # GUID area
    pkt[0x20:0x30] = b"\x01\x02\x03\x04\x05\x06\x07\x08\x09\x0a\x0b\x0c\x0d\x0e\x0f\x10"
    return bytes(pkt)


class _VirtualMonotonic:
    """Fake ``time.monotonic`` for the busy-retry budget tests.

    The production loop sizes a busy hold in ``ControlPhaseRuntime``'s
    start-up budget constant; these tests advance the virtual clock by one
    reject cooldown's worth of time per scripted busy exchange so a hold
    spanning minutes plays out in real seconds.
    """

    def __init__(self) -> None:
        self.now = 1_000.0

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


#: Virtual seconds one scripted busy exchange advances the clock: slightly
#: more than one ``_STATUS_REJECT_COOLDOWN`` (30 s in production), so four
#: rejections span past the old three-retry ~90 s window.
_REJECT_STEP_S = 35.0


def _busy_hold_patch_stack(
    radio: IcomRadio,
    clock: _VirtualMonotonic,
    *,
    login_responses: list[bytes],
    status_flow: object,
    send_mock: AsyncMock,
) -> ExitStack:
    """Shared fake stack for first-connect busy rows.

    Every attempt logs in with the next scripted token, reports the
    scripted status flow, and records the token each conninfo is sent on;
    the lifecycle cooldown sleeps and both virtual clocks are the shared
    virtual seam. Use as ``with _busy_hold_patch_stack(...)``.
    """
    stack = ExitStack()
    stack.enter_context(patch.object(radio._control_phase, "_STATUS_RETRY_PAUSE", 0.0))
    stack.enter_context(
        patch("rigplane.runtime._control_phase.time.monotonic", new=clock.monotonic)
    )
    stack.enter_context(
        patch(
            "rigplane.runtime.session_lifecycle.time.monotonic",
            new=clock.monotonic,
        )
    )
    stack.enter_context(
        patch(
            "rigplane.runtime.session_lifecycle.asyncio.sleep",
            new=AsyncMock(),
        )
    )
    stack.enter_context(
        patch.object(
            radio._control_phase,
            "_wait_for_packet",
            new=AsyncMock(side_effect=list(login_responses)),
        )
    )
    stack.enter_context(
        patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock())
    )
    stack.enter_context(
        patch.object(
            radio._control_phase,
            "_receive_guid",
            new=AsyncMock(return_value=b"\x00" * 16),
        )
    )
    stack.enter_context(
        patch.object(radio._control_phase, "_send_conninfo", new=send_mock)
    )
    stack.enter_context(
        patch.object(
            radio._control_phase,
            "_receive_civ_port",
            new=AsyncMock(side_effect=status_flow),
        )
    )
    stack.enter_context(
        patch.object(
            radio._control_phase, "_flush_queue", new=AsyncMock(return_value=0)
        )
    )
    stack.enter_context(patch.object(radio._control_phase, "_start_token_renewal"))
    stack.enter_context(patch.object(radio._control_phase, "_start_watchdog"))
    stack.enter_context(patch.object(radio._civ_runtime, "start_pump"))
    stack.enter_context(patch.object(radio._civ_runtime, "start_data_watchdog"))
    stack.enter_context(patch.object(radio._civ_runtime, "start_worker"))
    stack.enter_context(
        patch(
            "rigplane.transport.IcomCivTransport",
            return_value=ConnectMockTransport(),
        )
    )
    stack.enter_context(
        patch(
            "rigplane.runtime._control_phase.wait_for_radio_startup_ready",
            new=AsyncMock(),
        )
    )
    stack.enter_context(patch.object(radio, "_fetch_initial_state", new=AsyncMock()))
    stack.enter_context(patch.object(radio, "_arm_managed_tx", new=AsyncMock()))
    # MOR-3064 seam: the fake CI-V transport runs no rx pump, so the
    # identity read is answered directly with the IC-7610 token 0x98.
    stack.enter_context(
        patch.object(
            radio,
            "_read_lan_identity_payload",
            new=AsyncMock(return_value=b"\x98"),
        )
    )
    return stack


def _token_remove_tokens(packets: list[bytes]) -> list[int]:
    """Tokens carried by token-remove (magic 0x01) packets on the wire."""
    removes = []
    for pkt in packets:
        assert len(pkt) == 0x40 and pkt[0x15] == 0x01, (
            f"expected only token-remove traffic besides logins, got {len(pkt)} bytes"
        )
        removes.append(struct.unpack_from("<I", pkt, 0x1C)[0])
    return removes


def _build_status(
    civ_port: int = 50002,
    audio_port: int = 50003,
    *,
    error: int = 0,
    disc: int = 0,
) -> bytes:
    """Build a fake 0x50-byte status packet."""
    pkt = bytearray(STATUS_SIZE)
    struct.pack_into("<I", pkt, 0, STATUS_SIZE)
    struct.pack_into("<I", pkt, 0x30, error)
    pkt[0x40] = disc
    struct.pack_into(">H", pkt, 0x42, civ_port)
    struct.pack_into(">H", pkt, 0x46, audio_port)
    return bytes(pkt)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestSendTokenAck:
    @pytest.mark.asyncio
    async def test_sends_token_ack(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        radio._token = 0x12345678
        radio._tok_request = 0xABCD
        await radio._control_phase._send_token_ack()
        assert len(mt.sent_packets) == 1
        pkt = mt.sent_packets[0]
        assert len(pkt) == TOKEN_ACK_SIZE
        # token should be at offset 0x1C
        token = struct.unpack_from("<I", pkt, 0x1C)[0]
        assert token == 0x12345678


class _ConnectOnceStubs:
    """Patches that let _connect_once run without a radio or a real socket.

    The GUID step is left real: the queued 0x90 is what _receive_guid reads.
    """

    def __init__(self, radio: IcomRadio) -> None:
        fake_civ_transport = ConnectMockTransport()
        self._patches = (
            patch.object(
                radio._control_phase,
                "_resolve_local_bind_host",
                return_value="127.0.0.1",
            ),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(radio._control_phase, "_send_conninfo", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(return_value=50002),
            ),
            patch.object(
                radio._control_phase, "_flush_queue", new=AsyncMock(return_value=0)
            ),
            patch.object(radio._control_phase, "_start_token_renewal"),
            patch.object(radio._control_phase, "_start_watchdog"),
            patch.object(radio._civ_runtime, "advance_generation"),
            patch.object(radio._civ_runtime, "start_pump"),
            patch.object(radio._civ_runtime, "start_data_watchdog"),
            patch.object(radio._civ_runtime, "start_worker"),
            patch(
                "rigplane.transport.IcomCivTransport", return_value=fake_civ_transport
            ),
            patch("rigplane._control_phase.asyncio.sleep", new=AsyncMock()),
            patch(
                "rigplane._control_phase.wait_for_radio_startup_ready",
                new=AsyncMock(),
            ),
        )

    def __enter__(self) -> "_ConnectOnceStubs":
        for item in self._patches:
            item.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for item in reversed(self._patches):
            item.stop()


class TestConninfoNoticeWiring:
    @pytest.mark.asyncio
    async def test_setup_keeps_the_notice_callback_clear_so_guid_is_queued(
        self,
    ) -> None:
        """During setup the callback is clear and _receive_guid reads the 0x90."""
        radio = IcomRadio("192.168.1.100", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        radio._ctrl_transport._conninfo_notice_callback = (
            radio._control_phase._on_conninfo_notice
        )
        seen: list[bool] = []
        real_receive_guid = radio._control_phase._receive_guid

        async def spy_receive_guid() -> bytes | None:
            seen.append(radio._ctrl_transport._conninfo_notice_callback is None)
            return await real_receive_guid()

        mt.queue_response(_build_conninfo())
        with (
            _ConnectOnceStubs(radio),
            patch.object(
                radio._control_phase, "_receive_guid", side_effect=spy_receive_guid
            ),
        ):
            await radio._control_phase._connect_once()
        assert seen == [True]
        await radio.disconnect()

    @pytest.mark.asyncio
    async def test_after_setup_the_callback_is_the_notice_handler(self) -> None:
        radio = IcomRadio("192.168.1.100", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        mt.queue_response(_build_conninfo())
        seen: list[object] = []

        def record(_self: object, callback: object) -> None:
            seen.append(callback)

        with (
            _ConnectOnceStubs(radio),
            patch.object(
                type(mt),
                "_conninfo_notice_callback",
                property(lambda self: None, record),
                create=True,
            ),
        ):
            await radio._control_phase._connect_once()
        assert seen[-1] == radio._control_phase._on_conninfo_notice
        await radio.disconnect()

    def test_busy_zero_requests_recovery(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        radio._civ_runtime.request_recovery_now = MagicMock()
        pkt = bytearray(_build_conninfo())
        struct.pack_into("<I", pkt, 0x60, 0)
        radio._control_phase._on_conninfo_notice(bytes(pkt))
        radio._civ_runtime.request_recovery_now.assert_called_once_with(
            "radio reported the LAN session free (conninfo busy=0)"
        )

    def test_busy_one_does_not_request_recovery(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        radio._civ_runtime.request_recovery_now = MagicMock()
        pkt = bytearray(_build_conninfo())
        struct.pack_into("<I", pkt, 0x60, 1)
        radio._control_phase._on_conninfo_notice(bytes(pkt))
        radio._civ_runtime.request_recovery_now.assert_not_called()


class TestReceiveGuid:
    @pytest.mark.asyncio
    async def test_receives_guid(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        mt.queue_response(_build_conninfo())
        guid = await radio._control_phase._receive_guid()
        assert guid is not None
        assert len(guid) == 16

    @pytest.mark.asyncio
    async def test_no_conninfo(self) -> None:
        radio = IcomRadio("192.168.1.100", timeout=0.5, model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        # No response queued → returns None
        guid = await radio._control_phase._receive_guid()
        assert guid is None


def _conninfo_radio_name(packet: bytes) -> bytes:
    """The conninfo radio-name field — 32 ASCII bytes at 0x40, NUL-padded.

    Offset and width per ``core/auth.py: build_conninfo_packet``.
    """
    return packet[0x40:0x60].rstrip(b"\x00")


class _NamelessControlPhaseHost:
    """Control-phase host with no ``model`` attribute at all.

    Carries only what ``ControlPhaseRuntime._send_conninfo`` reads.
    """

    def __init__(self) -> None:
        self._ctrl_transport = ConnectMockTransport()
        self._username = "user"
        self._token = 0x12345678
        self._tok_request = 0xABCD
        self._auth_seq = 0
        self._audio_stream_contract = SimpleNamespace(
            rx_codec=AudioCodec.PCM_1CH_16BIT,
            tx_codec=AudioCodec.PCM_1CH_16BIT,
            rx_sample_rate_hz=48000,
            tx_sample_rate_hz=48000,
        )


class TestSendConninfo:
    @pytest.mark.asyncio
    async def test_sends_conninfo(self) -> None:
        radio = IcomRadio(
            "192.168.1.100", username="test", password="pass", model="IC-7610"
        )
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        radio._token = 0x12345678
        radio._tok_request = 0xABCD
        await radio._control_phase._send_conninfo(b"\x00" * 16)
        assert len(mt.sent_packets) == 1
        assert len(mt.sent_packets[0]) == CONNINFO_SIZE

    @pytest.mark.asyncio
    async def test_conninfo_carries_the_radios_own_model(self) -> None:
        """The name field at 0x40 is whatever the rig calls itself."""
        radio = IcomRadio("192.168.1.100", model="IC-7300")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        await radio._control_phase._send_conninfo(b"\x00" * 16)
        assert _conninfo_radio_name(mt.sent_packets[0]) == b"IC-7300"

    @pytest.mark.asyncio
    async def test_conninfo_names_no_radio_when_the_host_names_none(self) -> None:
        """R59/MOR-2425: an unnamed host puts no rig name on the wire.

        The default here used to be ``"IC-7610"``. ``ControlPhaseHost``
        (``runtime/_runtime_protocols.py``) does not declare ``model``, so
        ``_send_conninfo`` reaches for it with ``getattr``.
        """
        host = _NamelessControlPhaseHost()
        await ControlPhaseRuntime(host)._send_conninfo(b"\x00" * 16)  # type: ignore[arg-type]
        packet = host._ctrl_transport.sent_packets[0]
        assert _conninfo_radio_name(packet) == b"unspecified"

    @pytest.mark.asyncio
    async def test_sends_conninfo_without_guid(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        radio._token = 0
        radio._tok_request = 0
        await radio._control_phase._send_conninfo(None)
        assert len(mt.sent_packets) == 1

    @pytest.mark.asyncio
    async def test_tx_codec_is_mono_even_when_rx_codec_is_stereo(self) -> None:
        """Issue #794: IC-7610 stock firmware rejects conninfo with stereo
        ``txcodec`` (mic path is mono-only).  Regardless of the requested RX
        codec, the conninfo ``txcodec`` byte at offset 0x73 must be mono
        (PCM_1CH_16BIT = 0x04).
        """
        from rigplane.types import AudioCodec

        radio = IcomRadio(
            "192.168.1.100",
            username="u",
            password="p",
            audio_codec=AudioCodec.PCM_2CH_16BIT,
            profile=_lan_profile_without_codec_preference(),
        )
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        radio._token = 0x12345678
        radio._tok_request = 0xABCD
        await radio._control_phase._send_conninfo(b"\x00" * 16)
        assert len(mt.sent_packets) == 1
        packet = mt.sent_packets[0]
        # Conninfo layout: rxcodec at byte 0x72, txcodec at byte 0x73
        # (see ``src/rigplane/auth.py`` ``build_conninfo_packet``).
        assert packet[0x72] == int(AudioCodec.PCM_2CH_16BIT), (
            f"rxcodec should reflect requested codec 0x10, got 0x{packet[0x72]:02X}"
        )
        assert packet[0x73] == int(AudioCodec.PCM_1CH_16BIT), (
            f"txcodec must be mono 0x04 even for stereo RX, got 0x{packet[0x73]:02X}"
        )
        rx_sample = struct.unpack_from(">I", packet, 0x74)[0]
        tx_sample = struct.unpack_from(">I", packet, 0x78)[0]
        assert rx_sample == 48000
        assert tx_sample == 48000

    @pytest.mark.asyncio
    async def test_conninfo_honors_explicit_sample_rate_override(self) -> None:
        from rigplane.types import AudioCodec

        radio = IcomRadio(
            "192.168.1.100",
            username="u",
            password="p",
            audio_codec=AudioCodec.PCM_2CH_16BIT,
            audio_sample_rate=48000,
            model="IC-7610",
        )
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        radio._token = 0x12345678
        radio._tok_request = 0xABCD

        await radio._control_phase._send_conninfo(b"\x00" * 16)

        packet = mt.sent_packets[0]
        assert packet[0x72] == int(AudioCodec.PCM_2CH_16BIT)
        assert packet[0x73] == int(AudioCodec.PCM_1CH_16BIT)
        assert struct.unpack_from(">I", packet, 0x74)[0] == 48000
        assert struct.unpack_from(">I", packet, 0x78)[0] == 48000


class TestReceiveCivPort:
    @pytest.mark.asyncio
    async def test_receives_civ_port(self) -> None:
        radio = IcomRadio("192.168.1.100", timeout=1.0, model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        mt.queue_response(_build_status(50002, 50003))
        port = await radio._control_phase._receive_civ_port()
        assert port == 50002
        assert radio._audio_port == 50003

    @pytest.mark.asyncio
    async def test_timeout_returns_zero(self) -> None:
        radio = IcomRadio("192.168.1.100", timeout=0.2, model="IC-7610")
        mt = ConnectMockTransport()
        # Cap receive_packet timeout so the 2.0s deadline loop iterates fast
        _orig_recv = mt.receive_packet

        async def _fast_recv(timeout=5.0):
            return await _orig_recv(timeout=min(timeout, 0.02))

        mt.receive_packet = _fast_recv  # type: ignore[assignment]
        radio._ctrl_transport = mt
        port = await radio._control_phase._receive_civ_port()
        assert port == 0

    @pytest.mark.asyncio
    async def test_skips_non_status(self) -> None:
        radio = IcomRadio("192.168.1.100", timeout=1.0, model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        # Queue a non-status packet first, then status
        mt.queue_response(b"\x00" * 0x30)  # wrong size
        mt.queue_response(_build_status(50004))
        port = await radio._control_phase._receive_civ_port()
        assert port == 50004

    @pytest.mark.asyncio
    async def test_two_zero_status_packets_return_quickly(self) -> None:
        radio = IcomRadio("192.168.1.100", timeout=5.0, model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        mt.queue_response(_build_status(0, 50003))
        mt.queue_response(_build_status(0, 50003))

        start = time.monotonic()
        port = await radio._control_phase._receive_civ_port()
        elapsed = time.monotonic() - start

        assert port == 0
        assert radio._audio_port == 50003
        assert elapsed < 1.0

    @pytest.mark.asyncio
    async def test_status_rejection_error_is_recorded(self) -> None:
        radio = IcomRadio("192.168.1.100", timeout=1.0, model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        mt.queue_response(_build_status(0, 50003, error=0xFFFFFFFF))
        port = await radio._control_phase._receive_civ_port()
        assert port == 0
        assert getattr(radio, "_last_status_error", 0) == 0xFFFFFFFF

    @pytest.mark.asyncio
    async def test_fd_error_with_positive_port_returns_zero_and_records(self) -> None:
        """A foreign-holder reject must not accept the advertised port.

        Raw status error 0xFDFFFFFF with a positive advertised civ_port
        returns 0 and records the error for immediate busy
        classification — the port is never adopted.
        """
        radio = IcomRadio("192.168.1.100", timeout=1.0, model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        mt.queue_response(_build_status(50002, 50003, error=0xFDFFFFFF))
        port = await radio._control_phase._receive_civ_port()
        assert port == 0
        assert getattr(radio, "_last_status_error", 0) == 0xFDFFFFFF


class TestSendOpenClose:
    @pytest.mark.asyncio
    async def test_open(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        mt = ConnectMockTransport()
        radio._civ_transport = mt
        await radio._send_open_close(open_stream=True)
        assert len(mt.sent_packets) == 1
        pkt = mt.sent_packets[0]
        assert pkt[0x15] == 0x04  # open magic

    @pytest.mark.asyncio
    async def test_close(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        mt = ConnectMockTransport()
        radio._civ_transport = mt
        await radio._send_open_close(open_stream=False)
        assert len(mt.sent_packets) == 1
        pkt = mt.sent_packets[0]
        assert pkt[0x15] == 0x00  # close magic

    @pytest.mark.asyncio
    async def test_noop_without_transport(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        radio._civ_transport = None
        await radio._send_open_close(open_stream=True)  # no error


class TestWaitForPacket:
    @pytest.mark.asyncio
    async def test_returns_correct_size(self) -> None:
        radio = IcomRadio("192.168.1.100", timeout=1.0, model="IC-7610")
        mt = ConnectMockTransport()
        mt.queue_response(b"\x00" * 0x20)  # wrong size
        mt.queue_response(b"\x00" * 0x60)  # correct
        result = await radio._control_phase._wait_for_packet(
            mt, size=0x60, label="test"
        )
        assert len(result) == 0x60

    @pytest.mark.asyncio
    async def test_timeout(self) -> None:
        radio = IcomRadio("192.168.1.100", timeout=0.1, model="IC-7610")
        mt = ConnectMockTransport()
        # Cap receive_packet timeout so the 2.0s deadline is reached quickly
        _orig_recv = mt.receive_packet

        async def _fast_recv(timeout=5.0):
            return await _orig_recv(timeout=min(timeout, 0.02))

        mt.receive_packet = _fast_recv  # type: ignore[assignment]
        with pytest.raises(TimeoutError, match="test timed out"):
            await radio._control_phase._wait_for_packet(mt, size=0x60, label="test")

    @pytest.mark.asyncio
    async def test_skips_wrong_sizes(self) -> None:
        radio = IcomRadio("192.168.1.100", timeout=1.0, model="IC-7610")
        mt = ConnectMockTransport()
        for _ in range(5):
            mt.queue_response(b"\x00" * 0x10)
        mt.queue_response(b"\xff" * 0x60)
        result = await radio._control_phase._wait_for_packet(
            mt, size=0x60, label="test"
        )
        assert result == b"\xff" * 0x60


class TestFlushQueue:
    @pytest.mark.asyncio
    async def test_flush_empty(self) -> None:
        mt = ConnectMockTransport()
        count = await IcomRadio._flush_queue(mt)
        assert count == 0

    @pytest.mark.asyncio
    async def test_flush_drains(self) -> None:
        mt = ConnectMockTransport()
        for _ in range(10):
            mt.queue_response(b"\x00" * 16)
        count = await IcomRadio._flush_queue(mt)
        assert count == 10


class TestDisconnect:
    @pytest.mark.asyncio
    async def test_disconnect_cleans_up(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        radio._civ_transport = mt
        radio._connected = True
        await radio.disconnect()
        assert not radio.connected
        assert mt.disconnected

    @pytest.mark.asyncio
    async def test_disconnect_when_not_connected(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        await radio.disconnect()  # should not raise

    @pytest.mark.asyncio
    async def test_aexit(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        radio._civ_transport = mt
        radio._connected = True
        await radio.__aexit__(None, None, None)
        assert not radio.connected


class TestConnectReadiness:
    @pytest.mark.asyncio
    async def test_connect_raises_when_radio_never_becomes_ready(self) -> None:
        radio = IcomRadio(
            "192.168.1.100", username="u", password="p", timeout=0.2, model="IC-7610"
        )
        mt = ConnectMockTransport()
        mt._udp_transport = MagicMock()
        radio._ctrl_transport = mt

        fake_civ_transport = ConnectMockTransport()

        with (
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(radio._control_phase, "_send_conninfo", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(return_value=50002),
            ),
            patch.object(
                radio._control_phase, "_flush_queue", new=AsyncMock(return_value=0)
            ),
            patch.object(radio._control_phase, "_start_token_renewal"),
            patch.object(radio._control_phase, "_start_watchdog"),
            patch.object(radio._civ_runtime, "start_pump"),
            patch.object(radio._civ_runtime, "start_data_watchdog"),
            patch.object(radio._civ_runtime, "start_worker"),
            patch(
                "rigplane.transport.IcomCivTransport", return_value=fake_civ_transport
            ),
            patch("rigplane._control_phase.asyncio.sleep", new=AsyncMock()),
            patch.object(
                radio, "_read_lan_identity_payload", new=AsyncMock(return_value=b"\x98")
            ),
        ):
            radio._civ_ready_idle_timeout = 0.0
            with pytest.raises(ConnectionError, match="radio connect aborted"):
                await radio.connect()

        assert mt.disconnected is True


class _StubAudioTransport:
    """Audio endpoint stub: claims the pending socket without discovery.

    The background LAN-audio serve (MOR-6892) opens the audio transport
    through the production ``_ensure_audio_transport``; this stub stands
    in for the discovery handshake (no radio, no real socket use) while
    keeping the ownership transfer real: the pending socket is consumed
    and a transport plus stream are published.
    """

    def __init__(self) -> None:
        self.connect_calls: list[tuple[str, int, object]] = []
        self.consumed_sock: object | None = None
        self.disconnect_count = 0
        self.send_seq = 0
        self.my_id = 0x00010002
        self.remote_id = 0xDEADBEEF
        self._udp_transport: object | None = None
        self._discard_data_packets = False

    async def connect(
        self,
        host: str,
        port: int,
        *,
        local_host: str | None = None,
        local_port: int = 0,
        sock: object | None = None,
    ) -> None:
        self.connect_calls.append((host, port, sock))
        self.consumed_sock = sock
        self._udp_transport = object()

    async def send_tracked(self, data: bytes) -> None:
        self.send_seq += 1

    def discard_pending_audio(self) -> None:
        return None

    def start_ping_loop(self) -> None:
        pass

    def start_retransmit_loop(self) -> None:
        pass

    def start_idle_loop(self) -> None:
        pass

    async def disconnect(self) -> None:
        self.disconnect_count += 1
        self._udp_transport = None


class TestConnectSessionRejection:
    @pytest.mark.asyncio
    async def test_persistent_busy_rejection_raises_never_ready(self) -> None:
        """Persistent first-connect busy rejects end in the resident
        never-ready error (MOR-3391): each reject is released and the retry
        logs in again instead of spinning conninfo on the rejected token.

        The part-1b live-holder stop is disabled here (threshold ``None``):
        with the production wiring a persistent busy stops at the 90 s
        live-holder error first; this row pins the 600 s outer cap.
        """
        with patch.object(
            ControlPhaseRuntime, "STARTUP_BUSY_LIVE_HOLDER_AFTER_S", None
        ):
            radio = IcomRadio(
                "192.168.1.100", username="u", password="p", model="IC-7610"
            )
            mt = ConnectMockTransport()
            radio._ctrl_transport = mt
            clock = _VirtualMonotonic()
            logins = [_build_login_response(token=0x4000 + i) for i in range(40)]

            async def _reject_status() -> int:
                clock.advance(_REJECT_STEP_S)
                radio._last_status_error = 0xFFFFFFFF
                return 0

            with _busy_hold_patch_stack(
                radio,
                clock,
                login_responses=logins,
                status_flow=_reject_status,
                send_mock=AsyncMock(),
            ):
                with pytest.raises(ConnectionError, match="never became ready"):
                    await radio.connect()

        # More than one fresh login went out: the retry re-logs in instead
        # of re-sending conninfo on the rejected token.
        login_sends = sum(1 for p in mt.sent_packets if len(p) == 0x80)
        assert login_sends > 1
        assert mt.disconnected is True

    @pytest.mark.asyncio
    async def test_data_port_discovery_timeout_retries_and_closes_pending_sockets(
        self,
    ) -> None:
        radio = IcomRadio("192.168.1.100", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt

        class TimeoutCivTransport(ConnectMockTransport):
            async def connect(
                self,
                host: str,
                port: int,
                *,
                local_host: str | None = None,
                local_port: int = 0,
                sock: object | None = None,
            ) -> None:
                await super().connect(
                    host,
                    port,
                    local_host=local_host,
                    local_port=local_port,
                    sock=sock,
                )
                raise TimeoutError(
                    "Radio did not respond to discovery after 10 attempts"
                )

        first_civ_sock = _FakeSocket(("192.168.2.194", 50002))
        first_audio_sock = _FakeSocket(("192.168.2.194", 50003))
        second_civ_sock = _FakeSocket(("192.168.2.194", 50004))
        second_audio_sock = _FakeSocket(("192.168.2.194", 50005))
        timeout_civ_transport = TimeoutCivTransport()
        success_civ_transport = ConnectMockTransport()
        audio_transport = _StubAudioTransport()

        with (
            patch.object(
                radio._control_phase,
                "_resolve_local_bind_host",
                return_value="192.168.2.194",
            ),
            patch(
                "rigplane._control_phase._socket.socket",
                side_effect=[
                    first_civ_sock,
                    first_audio_sock,
                    second_civ_sock,
                    second_audio_sock,
                ],
            ),
            patch.object(
                radio._control_phase,
                "_STATUS_RETRY_PAUSE",
                0.0,
            ),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(side_effect=[50002, 50002]),
            ),
            patch.object(radio._control_phase, "_start_token_renewal"),
            patch.object(radio._control_phase, "_start_watchdog"),
            patch.object(radio._civ_runtime, "start_pump"),
            patch.object(radio._civ_runtime, "start_data_watchdog"),
            patch.object(radio._civ_runtime, "start_worker"),
            patch(
                "rigplane.transport.IcomCivTransport",
                side_effect=[timeout_civ_transport, success_civ_transport],
            ),
            # The background serve (MOR-6892) opens the audio endpoint once
            # the successful attempt is up; stub the handshake (no radio,
            # no real socket use) so the ownership transfer stays hermetic.
            # The real endpoint cannot run here: it calls setblocking()
            # on the pending socket, which these fakes do not have.
            patch(
                "rigplane.runtime._audio_runtime_mixin.IcomTransport",
                return_value=audio_transport,
            ),
            patch.object(radio, "_start_audio_watchdog"),
            patch(
                "rigplane.runtime._control_phase.wait_for_radio_startup_ready",
                new=AsyncMock(),
            ),
            patch("rigplane._control_phase.asyncio.sleep", new=AsyncMock()),
            patch.object(radio, "_fetch_initial_state", new=AsyncMock()),
            # The successful attempt's fake CI-V transport has no rx pump
            # (start_pump is stubbed above), so the MOR-3064 ``19 00``
            # identity read is answered directly with the IC-7610 token
            # 0x98 (rigs/ic7610.toml ``[identity]``); the gate verdict
            # stays real.
            patch.object(
                radio,
                "_read_lan_identity_payload",
                new=AsyncMock(return_value=b"\x98"),
            ),
        ):
            # Routed through the unified lifecycle (A3): a data-port discovery
            # timeout surfaces as SESSION_NOT_READY → the resident runner
            # RELEASES the partial attempt, then retries CONNECTING in-process.
            # The second attempt succeeds.
            await radio.connect()
            await await_until(
                lambda: radio._audio_serve_task is None,
                timeout=10.0,
                description="audio serve publishing the transport",
            )

        # Two control connects (one per CONNECTING attempt).
        assert mt.connect_count == 2
        # The timed-out attempt's CI-V transport was torn down by the data-port
        # cooldown cleanup.
        assert timeout_civ_transport.disconnect_count == 1
        # Sockets consumed by asyncio (civ) are not double-closed; the unused
        # audio socket from the timed-out attempt IS closed exactly once.
        assert first_civ_sock.close_count == 0
        assert first_audio_sock.close_count == 1
        # The successful attempt's sockets are not closed (still in use).
        assert second_civ_sock.close_count == 0
        assert second_audio_sock.close_count == 0
        assert radio._civ_transport is success_civ_transport
        assert radio._civ_sock_pending is None
        # New ownership (MOR-6892): the serve opened the audio endpoint on
        # the successful attempt, so the pending audio socket was
        # transferred to the audio transport instead of lingering for a
        # lazy start_rx/start_tx.
        assert len(audio_transport.connect_calls) == 1
        assert audio_transport.connect_calls[0][0] == "192.168.1.100"
        assert audio_transport.connect_calls[0][1] == radio._audio_port
        assert audio_transport.consumed_sock is second_audio_sock
        assert radio._audio_sock_pending is None
        assert radio._audio_transport is audio_transport
        assert radio._audio_stream is not None
        assert radio._audio_stream.state == AudioState.IDLE

        await radio.disconnect()
        assert audio_transport.disconnect_count == 1

    @pytest.mark.asyncio
    async def test_stereo_codec_fallback_succeeds(self) -> None:
        """Stereo rx_codec + 0xFFFFFFFF → retry with mono → connection succeeds."""
        radio = IcomRadio(
            "192.168.1.100",
            username="u",
            password="p",
            audio_codec=AudioCodec.PCM_2CH_16BIT,
            profile=_lan_profile_without_codec_preference(),
        )
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt

        civ_port_responses = [0, 50001]
        status_errors = [0xFFFFFFFF, 0]

        async def _status_flow() -> int:
            radio._last_status_error = status_errors.pop(0)
            return civ_port_responses.pop(0)

        codec_per_call: list[AudioCodec] = []

        async def _capture_codec(*_args: object, **_kwargs: object) -> None:
            codec_per_call.append(radio._audio_codec)

        with (
            patch.object(radio._control_phase, "_STATUS_RETRY_PAUSE", 0.0),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(
                radio._control_phase,
                "_send_conninfo",
                new=AsyncMock(side_effect=_capture_codec),
            ),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(side_effect=_status_flow),
            ),
            patch.object(
                radio._control_phase, "_flush_queue", new=AsyncMock(return_value=0)
            ),
            patch.object(radio._control_phase, "_start_token_renewal"),
            patch.object(radio._control_phase, "_start_watchdog"),
            patch.object(radio._civ_runtime, "start_pump"),
            patch.object(radio._civ_runtime, "start_data_watchdog"),
            patch.object(radio._civ_runtime, "start_worker"),
            patch(
                "rigplane.transport.IcomCivTransport",
                return_value=ConnectMockTransport(),
            ),
            patch("rigplane._control_phase.asyncio.sleep", new=AsyncMock()),
        ):
            radio._civ_ready_idle_timeout = 0.0
            # Not interested in the connect path after CIV transport; only
            # whether fallback downgraded the codec before the second conninfo.
            try:
                await radio.connect()
            except ConnectionError:
                pass

        assert codec_per_call == [
            AudioCodec.PCM_2CH_16BIT,
            AudioCodec.PCM_1CH_16BIT,
        ], "Second conninfo must be sent with mono codec, before any later mutation"
        assert radio.audio_stream_request.rx_codec == AudioCodec.PCM_2CH_16BIT
        assert radio.audio_stream_contract.rx_codec == AudioCodec.PCM_1CH_16BIT
        assert radio.audio_stream_contract.tx_codec == AudioCodec.PCM_1CH_16BIT
        assert radio.audio_stream_contract.rx_sample_rate_hz == 48000
        assert radio.audio_stream_contract.tx_sample_rate_hz == 48000
        assert radio.audio_stream_contract.rx_codec_source == AudioConfigSource.FALLBACK
        assert (
            radio.audio_stream_contract.fallback_reason == "conninfo-stereo-rx-rejected"
        )
        assert radio._audio_codec == AudioCodec.PCM_1CH_16BIT
        assert radio.audio_codec == AudioCodec.PCM_1CH_16BIT
        assert radio._civ_port == 50001
        await radio.disconnect()

    @pytest.mark.asyncio
    async def test_explicit_stereo_codec_rejection_does_not_fallback(self) -> None:
        """Explicit probe-style codec requests must preserve candidate evidence."""
        radio = IcomRadio(
            "192.168.1.100",
            username="u",
            password="p",
            audio_codec=AudioCodec.PCM_2CH_16BIT,
            audio_codec_explicit=True,
            model="IC-7610",
        )
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt

        async def _reject_status() -> int:
            radio._last_status_error = 0xFFFFFFFF
            return 0

        send_mock = AsyncMock()

        with (
            patch.object(radio._control_phase, "_STATUS_RETRY_PAUSE", 0.0),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(radio._control_phase, "_send_conninfo", new=send_mock),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(side_effect=_reject_status),
            ),
        ):
            with pytest.raises(ConnectionError, match="rejected session allocation"):
                await radio.connect()

        assert send_mock.await_count == 1
        assert radio.audio_stream_contract.rx_codec == AudioCodec.PCM_2CH_16BIT
        assert radio.audio_stream_contract.rx_codec_source == AudioConfigSource.EXPLICIT
        assert mt.disconnected is True

    @pytest.mark.asyncio
    async def test_profile_stereo_rejection_uses_busy_retry_not_mono_fallback(
        self,
    ) -> None:
        """Profile-selected stereo codecs are intentional; 0xFFFFFFFF is treated
        as a busy/held session rather than proof that stereo is unsupported.
        """
        radio = IcomRadio(
            "192.168.1.100",
            username="u",
            password="p",
            # Default profile is IC-7610, whose stereo codec is profile-selected.
            audio_codec=AudioCodec.PCM_2CH_16BIT,
            model="IC-7610",
        )
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt

        civ_port_responses = [0, 50001]
        status_errors = [0xFFFFFFFF, 0x00000000]

        async def _status_flow() -> int:
            radio._last_status_error = status_errors.pop(0)
            return civ_port_responses.pop(0)

        codec_per_call: list[AudioCodec] = []

        async def _capture_codec(*_args: object, **_kwargs: object) -> None:
            codec_per_call.append(radio._audio_codec)

        with (
            patch.object(radio._control_phase, "_STATUS_RETRY_PAUSE", 0.0),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(
                radio._control_phase,
                "_send_conninfo",
                new=AsyncMock(side_effect=_capture_codec),
            ),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(side_effect=_status_flow),
            ),
            patch.object(
                radio._control_phase, "_flush_queue", new=AsyncMock(return_value=0)
            ),
            patch.object(radio._control_phase, "_start_token_renewal"),
            patch.object(radio._control_phase, "_start_watchdog"),
            patch.object(radio._civ_runtime, "start_pump"),
            patch.object(radio._civ_runtime, "start_data_watchdog"),
            patch.object(radio._civ_runtime, "start_worker"),
            patch(
                "rigplane.transport.IcomCivTransport",
                return_value=ConnectMockTransport(),
            ),
            patch("rigplane._control_phase.asyncio.sleep", new=AsyncMock()),
        ):
            radio._civ_ready_idle_timeout = 0.0
            try:
                await radio.connect()
            except ConnectionError:
                pass

        assert codec_per_call == [
            AudioCodec.PCM_2CH_16BIT,
            AudioCodec.PCM_2CH_16BIT,
        ]
        assert radio.audio_stream_contract.rx_codec == AudioCodec.PCM_2CH_16BIT
        assert (
            radio.audio_stream_contract.rx_codec_source
            == AudioConfigSource.PROFILE_DEFAULT
        )
        assert radio._civ_port == 50001
        await radio.disconnect()

    @pytest.mark.asyncio
    async def test_reconnect_busy_reject_keeps_global_stereo(
        self,
    ) -> None:
        """An automatic reconnect never downgrades a codec that worked.

        MOR-6438: the global-default stereo codec already connected once, so
        0xFFFFFFFF is a held session: one conninfo with the unchanged codec,
        then the transient busy outcome. The stereo-to-mono fallback (#797)
        is a first-connect question.
        """
        radio = IcomRadio(
            "192.168.1.100",
            username="u",
            password="p",
            audio_codec=AudioCodec.PCM_2CH_16BIT,
            profile=_lan_profile_without_codec_preference(),
        )
        radio._has_connected_once = True
        radio._session_lifecycle._reconnect_loop_caller = True
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt

        async def _always_reject() -> int:
            radio._last_status_error = 0xFFFFFFFF
            return 0

        codec_per_call: list[AudioCodec] = []

        async def _capture_codec(*_args: object, **_kwargs: object) -> None:
            codec_per_call.append(radio._audio_codec)

        with (
            patch.object(radio._control_phase, "_STATUS_RETRY_PAUSE", 0.0),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(
                radio._control_phase,
                "_send_conninfo",
                new=AsyncMock(side_effect=_capture_codec),
            ),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(side_effect=_always_reject),
            ),
        ):
            # The low-level attempt leaves its partial claim for the
            # lifecycle caller to release; clean it here so no pending
            # sockets or token claim stay active.
            try:
                result = await radio._control_phase.connect_attempt()
            finally:
                await radio._control_phase.release()

        assert result.outcome is AttemptOutcome.SESSION_BUSY_REJECT
        assert codec_per_call == [AudioCodec.PCM_2CH_16BIT]
        assert radio._audio_codec == AudioCodec.PCM_2CH_16BIT
        assert (
            radio.audio_stream_contract.rx_codec_source
            == AudioConfigSource.GLOBAL_DEFAULT
        )
        assert mt.disconnected is True

    @pytest.mark.asyncio
    async def test_stereo_fallback_falls_into_busy_retry_when_mono_not_ready(
        self,
    ) -> None:
        """Stereo rejected (0xFFFFFFFF) → mono accepted but civ_port=0 with no
        error flag → enter busy-retry loop with mono; success on second try.

        Regression guard for Codex review finding on PR #802: the initial
        implementation of #797 treated any non-positive civ_port after the mono
        retry as a hard failure, bypassing the existing busy-session retry
        behaviour used when civ_port=0 without 0xFFFFFFFF.  That made real,
        recoverable connects deterministically fail on radios that need a few
        hundred ms of settle time after the conninfo downgrade.
        """
        radio = IcomRadio(
            "192.168.1.100",
            username="u",
            password="p",
            audio_codec=AudioCodec.PCM_2CH_16BIT,
            profile=_lan_profile_without_codec_preference(),
        )
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt

        # 1st call: stereo rejected (0xFFFFFFFF).
        # 2nd call: mono accepted but still warming (civ_port=0, error=0 — no flag).
        # 3rd call (busy-retry #1): now ready (civ_port > 0).
        civ_port_responses = [0, 0, 50001]
        status_errors = [0xFFFFFFFF, 0x00000000, 0x00000000]

        async def _status_flow() -> int:
            radio._last_status_error = status_errors.pop(0)
            return civ_port_responses.pop(0)

        send_mock = AsyncMock()

        with (
            patch.object(radio._control_phase, "_STATUS_RETRY_PAUSE", 0.0),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(radio._control_phase, "_send_conninfo", new=send_mock),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(side_effect=_status_flow),
            ),
            patch.object(
                radio._control_phase, "_flush_queue", new=AsyncMock(return_value=0)
            ),
            patch.object(radio._control_phase, "_start_token_renewal"),
            patch.object(radio._control_phase, "_start_watchdog"),
            patch.object(radio._civ_runtime, "start_pump"),
            patch.object(radio._civ_runtime, "start_data_watchdog"),
            patch.object(radio._civ_runtime, "start_worker"),
            patch(
                "rigplane.transport.IcomCivTransport",
                return_value=ConnectMockTransport(),
            ),
            patch("rigplane._control_phase.asyncio.sleep", new=AsyncMock()),
        ):
            radio._civ_ready_idle_timeout = 0.0
            try:
                await radio.connect()
            except ConnectionError:
                # Swallow downstream CIV transport failures — the test asserts
                # on the control-phase invariants before CIV transport setup.
                pass

        # 1 initial + 1 mono fallback + 1 busy-retry = 3 total conninfo sends.
        assert send_mock.await_count == 3, (
            "Expected 3 conninfo sends (initial + mono fallback + busy-retry #1)"
        )
        assert radio._audio_codec == AudioCodec.PCM_1CH_16BIT, (
            "Codec must stay on mono through busy-retry"
        )
        assert radio._civ_port == 50001
        await radio.disconnect()

    @pytest.mark.asyncio
    async def test_mono_codec_no_fallback_raises_immediately(self) -> None:
        """Operator-forced mono rx_codec + 0xFFFFFFFF → raise immediately.

        The mono codec here is user-forced (explicit flag), so the MOR-5490
        busy hold does not apply: the reject is reported at once, with no
        retry attempted.
        """
        radio = IcomRadio(
            "192.168.1.100",
            username="u",
            password="p",
            audio_codec=AudioCodec.PCM_1CH_16BIT,
            audio_codec_explicit=True,
            model="IC-7610",
        )
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt

        async def _reject_status() -> int:
            radio._last_status_error = 0xFFFFFFFF
            return 0

        send_mock = AsyncMock()

        with (
            patch.object(radio._control_phase, "_STATUS_RETRY_PAUSE", 0.0),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(radio._control_phase, "_send_conninfo", new=send_mock),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(side_effect=_reject_status),
            ),
        ):
            with pytest.raises(ConnectionError, match="rejected session allocation"):
                await radio.connect()

        assert send_mock.await_count == 1, "No retry for mono codec"
        assert mt.disconnected is True

    @pytest.mark.asyncio
    async def test_global_stereo_fallback_then_foreign_busy_is_busy_not_dual_failure(
        self,
    ) -> None:
        """Global-stereo fallback followed by 0xFDFFFFFF ends busy, not hard.

        The old 0xFFFFFFFF fallback runs once (stereo conninfo, then mono
        conninfo); a foreign-holder reject on the second status must take
        the transient busy outcome — never the dual-codec hard failure and
        never the conninfo retry loop. The once-performed codec selection
        stays mono.
        """
        radio = IcomRadio(
            "192.168.1.100",
            username="u",
            password="p",
            audio_codec=AudioCodec.PCM_2CH_16BIT,
            profile=_lan_profile_without_codec_preference(),
        )
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt

        civ_port_responses = [0, 0]
        status_errors = [0xFFFFFFFF, 0xFDFFFFFF]

        async def _status_flow() -> int:
            if civ_port_responses:
                radio._last_status_error = status_errors.pop(0)
                return civ_port_responses.pop(0)
            radio._last_status_error = 0xFDFFFFFF
            return 0

        codec_per_call: list[AudioCodec] = []

        async def _capture_codec(*_args: object, **_kwargs: object) -> None:
            codec_per_call.append(radio._audio_codec)

        with (
            patch.object(radio._control_phase, "_STATUS_RETRY_PAUSE", 0.0),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(
                radio._control_phase,
                "_send_conninfo",
                new=AsyncMock(side_effect=_capture_codec),
            ),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(side_effect=_status_flow),
            ),
            patch.object(
                radio._control_phase, "_flush_queue", new=AsyncMock(return_value=0)
            ),
            patch.object(radio._control_phase, "_start_token_renewal"),
            patch.object(radio._control_phase, "_start_watchdog"),
            patch.object(radio._civ_runtime, "start_pump"),
            patch.object(radio._civ_runtime, "start_data_watchdog"),
            patch.object(radio._civ_runtime, "start_worker"),
            patch(
                "rigplane.transport.IcomCivTransport",
                return_value=ConnectMockTransport(),
            ),
        ):
            # The low-level attempt leaves its partial claim for the
            # lifecycle caller to release; clean it here so no pending
            # sockets or token claim stay active.
            try:
                result = await radio._control_phase.connect_attempt()
            finally:
                await radio._control_phase.release()

        assert result.outcome is AttemptOutcome.SESSION_BUSY_REJECT
        # The fallback ran exactly once, then the busy path took over:
        # no conninfo retry loop on the busy-issued token.
        assert codec_per_call == [
            AudioCodec.PCM_2CH_16BIT,
            AudioCodec.PCM_1CH_16BIT,
        ]
        assert radio._audio_codec == AudioCodec.PCM_1CH_16BIT
        assert radio.audio_stream_contract.rx_codec_source == AudioConfigSource.FALLBACK

    @pytest.mark.asyncio
    async def test_not_ready_then_foreign_busy_is_busy_not_retry_loop(
        self,
    ) -> None:
        """A late 0xFDFFFFFF after a not-ready status ends busy, not retried.

        The first status is civ_port=0 with no error (warming radio), so
        the attempt enters the retry loop; the second status carries the
        foreign-holder reject. That late FD must take the transient busy
        outcome after exactly one retry conninfo — never two more
        retries and the generic hard failure. The codec is preserved.
        """
        radio = IcomRadio("192.168.1.100", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        codec_before = radio._audio_codec

        civ_port_responses = [0, 0]
        status_errors = [0x00000000, 0xFDFFFFFF]

        async def _status_flow() -> int:
            if civ_port_responses:
                radio._last_status_error = status_errors.pop(0)
                return civ_port_responses.pop(0)
            radio._last_status_error = 0xFDFFFFFF
            return 0

        send_mock = AsyncMock()
        with (
            patch.object(radio._control_phase, "_STATUS_RETRY_PAUSE", 0.0),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(radio._control_phase, "_send_conninfo", new=send_mock),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(side_effect=_status_flow),
            ),
            patch.object(
                radio._control_phase, "_flush_queue", new=AsyncMock(return_value=0)
            ),
            patch.object(radio._control_phase, "_start_token_renewal"),
            patch.object(radio._control_phase, "_start_watchdog"),
            patch.object(radio._civ_runtime, "start_pump"),
            patch.object(radio._civ_runtime, "start_data_watchdog"),
            patch.object(radio._civ_runtime, "start_worker"),
            patch(
                "rigplane.transport.IcomCivTransport",
                return_value=ConnectMockTransport(),
            ),
        ):
            # The low-level attempt leaves its partial claim for the
            # lifecycle caller to release; clean it here so no pending
            # sockets or token claim stay active.
            try:
                result = await radio._control_phase.connect_attempt()
            finally:
                await radio._control_phase.release()

        assert result.outcome is AttemptOutcome.SESSION_BUSY_REJECT
        assert send_mock.await_count == 2
        assert radio._audio_codec == codec_before

    @pytest.mark.asyncio
    async def test_fallback_then_not_ready_then_foreign_busy_is_busy(
        self,
    ) -> None:
        """Global-stereo fallback, a not-ready status, then 0xFDFFFFFF.

        Stereo conninfo, mono fallback conninfo, then a warming
        civ_port=0 without error enters the retry loop; the late
        foreign-holder reject on the next status must take the
        transient busy outcome — exactly three conninfos, the
        once-performed mono selection kept.
        """
        radio = IcomRadio(
            "192.168.1.100",
            username="u",
            password="p",
            audio_codec=AudioCodec.PCM_2CH_16BIT,
            profile=_lan_profile_without_codec_preference(),
        )
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt

        civ_port_responses = [0, 0, 0]
        status_errors = [0xFFFFFFFF, 0x00000000, 0xFDFFFFFF]

        async def _status_flow() -> int:
            if civ_port_responses:
                radio._last_status_error = status_errors.pop(0)
                return civ_port_responses.pop(0)
            radio._last_status_error = 0xFDFFFFFF
            return 0

        codec_per_call: list[AudioCodec] = []

        async def _capture_codec(*_args: object, **_kwargs: object) -> None:
            codec_per_call.append(radio._audio_codec)

        with (
            patch.object(radio._control_phase, "_STATUS_RETRY_PAUSE", 0.0),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(
                radio._control_phase,
                "_send_conninfo",
                new=AsyncMock(side_effect=_capture_codec),
            ),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(side_effect=_status_flow),
            ),
            patch.object(
                radio._control_phase, "_flush_queue", new=AsyncMock(return_value=0)
            ),
            patch.object(radio._control_phase, "_start_token_renewal"),
            patch.object(radio._control_phase, "_start_watchdog"),
            patch.object(radio._civ_runtime, "start_pump"),
            patch.object(radio._civ_runtime, "start_data_watchdog"),
            patch.object(radio._civ_runtime, "start_worker"),
            patch(
                "rigplane.transport.IcomCivTransport",
                return_value=ConnectMockTransport(),
            ),
        ):
            # The low-level attempt leaves its partial claim for the
            # lifecycle caller to release; clean it here so no pending
            # sockets or token claim stay active.
            try:
                result = await radio._control_phase.connect_attempt()
            finally:
                await radio._control_phase.release()

        assert result.outcome is AttemptOutcome.SESSION_BUSY_REJECT
        assert codec_per_call == [
            AudioCodec.PCM_2CH_16BIT,
            AudioCodec.PCM_1CH_16BIT,
            AudioCodec.PCM_1CH_16BIT,
        ]
        assert radio._audio_codec == AudioCodec.PCM_1CH_16BIT
        assert radio.audio_stream_contract.rx_codec_source == AudioConfigSource.FALLBACK


class TestConnectAudioServeEpoch:
    @pytest.mark.asyncio
    async def test_connect_paused_across_soft_disconnect_serves_no_audio(
        self,
    ) -> None:
        """A soft disconnect mid-connect must not be followed by audio.

        The connect marks the link CONNECTED before the CI-V readiness
        wait; a soft disconnect completing during that wait tears the
        session down (advancing the CI-V generation) while the old
        connect continues on the no-identity-reply path. The background
        serve is bound to the connect's epochs, so nothing is published:
        no audio transport, no stream, no serve task.
        """
        radio = IcomRadio("192.168.1.100", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        # The control session is established and is retained by the soft
        # disconnect below, so the resumed connect reads the no-answer
        # (rather than the link-moved-on) identity path.
        mt._udp_transport = object()
        civ_sock = _FakeSocket(("192.168.2.194", 50002))
        audio_sock = _FakeSocket(("192.168.2.194", 50003))
        entered_wait = asyncio.Event()
        release_wait = asyncio.Event()

        class GatedCivTransport(ConnectMockTransport):
            async def wait_for_ingress_ready(self, timeout: float = 5.0) -> bool:
                entered_wait.set()
                await release_wait.wait()
                return True

        civ_transport = GatedCivTransport()
        civ_transport._udp_transport = object()
        audio_endpoint = _StubAudioTransport()

        with (
            patch.object(
                radio._control_phase,
                "_resolve_local_bind_host",
                return_value="127.0.0.1",
            ),
            patch(
                "rigplane._control_phase._socket.socket",
                side_effect=[civ_sock, audio_sock],
            ),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(radio._control_phase, "_send_conninfo", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(return_value=50002),
            ),
            patch.object(
                radio._control_phase, "_flush_queue", new=AsyncMock(return_value=0)
            ),
            patch.object(radio._control_phase, "_start_token_renewal"),
            patch.object(radio._control_phase, "_start_watchdog"),
            patch.object(radio._civ_runtime, "start_pump"),
            patch.object(radio._civ_runtime, "start_data_watchdog"),
            patch.object(radio._civ_runtime, "start_worker"),
            patch(
                "rigplane.transport.IcomCivTransport",
                return_value=civ_transport,
            ),
            # The serve must never reach the audio endpoint here; stub it
            # so a launch would publish (and the test would fail) instead
            # of tripping on the fakes' missing setblocking().
            patch(
                "rigplane.runtime._audio_runtime_mixin.IcomTransport",
                return_value=audio_endpoint,
            ),
            patch.object(radio, "_start_audio_watchdog"),
            # The radio answers nothing on CI-V: the resumed connect takes
            # the no-identity-reply path to the serve launch.
            patch.object(
                radio,
                "_read_lan_identity_payload",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "rigplane.runtime._control_phase.wait_for_radio_startup_ready",
                new=AsyncMock(),
            ),
            patch("rigplane._control_phase.asyncio.sleep", new=AsyncMock()),
        ):
            connect_task = asyncio.create_task(radio._control_phase._connect_once())
            await asyncio.wait_for(entered_wait.wait(), timeout=10.0)
            await radio.soft_disconnect()
            release_wait.set()
            await asyncio.wait_for(connect_task, timeout=10.0)
            await await_until(
                lambda: radio._audio_serve_task is None,
                timeout=10.0,
                description="audio serve task settling",
            )

        assert audio_endpoint.connect_calls == []
        assert radio._audio_transport is None
        assert radio._audio_stream is None
        assert radio._audio_serve_task is None
        await radio.disconnect()


class TestStartupBusyHoldBudget:
    """MOR-3391: a start-up busy reject re-logs in with a FRESH token.

    A web server killed with ``kill -9`` leaves its LAN session held by
    the radio; a restart 1 s later is busy-rejected (``civ_port=0,
    error=0xFFFFFFFF``) until the hold expires. Bench (2026-10-12): a
    hold bounded at (70.7, 85.9] s with separate client ports; a token
    issued during the hold is unusable afterwards (conninfo and renewals
    on it get ``0xFFFFFFFF``), while a fresh login + conninfo after a
    release was granted in 0.85 s.
    So each busy reject RELEASES the busy-issued token and the retry logs
    in again — conninfo is never re-sent on the rejected token — until the
    live-holder stop (part 1b) or the 600 s start-up cap, after which
    start-up ends in the resident ConnectionError.
    """

    @pytest.mark.asyncio
    async def test_first_busy_releases_token_and_relogs_in_with_fresh_token(
        self,
    ) -> None:
        """Row 1: two busy rejects (~70 virtual seconds) then acceptance.

        The hold ends between attempts, before the part-1b live-holder
        stop. Each busy reject must RELEASE the busy-issued token
        (token-remove on the wire) and the next attempt must log in again:
        conninfo is sent exactly once per attempt, on that attempt's fresh
        token, never re-sent on a busy-rejected one.
        """
        radio = IcomRadio("192.168.1.100", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        clock = _VirtualMonotonic()
        tokens = [0x1000 + i for i in range(8)]
        logins = [_build_login_response(token=t) for t in tokens]
        busy_left = [2]
        conninfo_tokens: list[int] = []

        async def _status_flow() -> int:
            if busy_left[0] > 0:
                busy_left[0] -= 1
                clock.advance(_REJECT_STEP_S)
                radio._last_status_error = 0xFFFFFFFF
                return 0
            radio._last_status_error = 0
            return 50001

        async def _capture_conninfo(*_args: object, **_kwargs: object) -> None:
            conninfo_tokens.append(radio._token)

        send_mock = AsyncMock(side_effect=_capture_conninfo)
        with _busy_hold_patch_stack(
            radio,
            clock,
            login_responses=logins,
            status_flow=_status_flow,
            send_mock=send_mock,
        ):
            await radio.connect()

        assert radio._civ_port == 50001
        # Three attempts: one conninfo each, every one on a fresh token.
        assert conninfo_tokens == tokens[:3]
        # On the wire: login (0x80) / token-remove (0x40) strict alternation
        # ending with the granting login — every busy-issued token is
        # removed BEFORE the next login, none lingers beside it.
        kinds = ["login" if len(p) == 0x80 else "remove" for p in mt.sent_packets]
        assert kinds == ["login", "remove"] * 2 + ["login"]
        removes = _token_remove_tokens([p for p in mt.sent_packets if len(p) == 0x40])
        assert removes == tokens[:2]
        await radio.disconnect()

    @pytest.mark.asyncio
    async def test_first_busy_hold_beyond_the_cap_raises_never_ready(self) -> None:
        """Row 2: a hold that outlives the 600 s cap ends in the resident
        never-ready ConnectionError — not a spin, and not the old
        inline-loop "after retries" error. Every attempt's token is
        released, so no busy-issued token lingers.

        The part-1b live-holder stop is disabled here (threshold ``None``):
        with the production wiring a persistent busy stops at the 90 s
        live-holder error first, so the 600 s raise below pins the outer
        cap as the backstop for lifecycles constructed without it.
        """
        with patch.object(
            ControlPhaseRuntime, "STARTUP_BUSY_LIVE_HOLDER_AFTER_S", None
        ):
            radio = IcomRadio(
                "192.168.1.100", username="u", password="p", model="IC-7610"
            )
            mt = ConnectMockTransport()
            radio._ctrl_transport = mt
            clock = _VirtualMonotonic()
            tokens = [0x2000 + i for i in range(40)]
            logins = [_build_login_response(token=t) for t in tokens]
            conninfo_tokens: list[int] = []

            async def _reject_status() -> int:
                clock.advance(_REJECT_STEP_S)
                radio._last_status_error = 0xFFFFFFFF
                return 0

            async def _capture_conninfo(*_args: object, **_kwargs: object) -> None:
                conninfo_tokens.append(radio._token)

            send_mock = AsyncMock(side_effect=_capture_conninfo)
            with _busy_hold_patch_stack(
                radio,
                clock,
                login_responses=logins,
                status_flow=_reject_status,
                send_mock=send_mock,
            ):
                with pytest.raises(ConnectionError, match="never became ready"):
                    await radio.connect()

        # 35 s virtual steps from the first busy sample at +35 s against the
        # 600 s cap: attempts at 1035..1665, i.e. 19 fresh logins.
        assert conninfo_tokens == tokens[:19]
        assert len(conninfo_tokens) == len(set(conninfo_tokens))
        kinds = ["login" if len(p) == 0x80 else "remove" for p in mt.sent_packets]
        assert kinds == ["login", "remove"] * 19
        removes = _token_remove_tokens([p for p in mt.sent_packets if len(p) == 0x40])
        assert removes == tokens[:19]
        assert mt.disconnected is True

    def test_startup_busy_hold_budget_is_600_s(self) -> None:
        """Row 3: the first-connect busy cap is 600 s sizing the lifecycle's
        fresh-login retry loop (bench 2026-10-12: a hold bounded at
        (70.7, 85.9] s with separate client ports)."""
        assert ControlPhaseRuntime.STARTUP_BUSY_HOLD_BUDGET_S == 600.0

    @pytest.mark.asyncio
    async def test_busy_retry_logs_attempt_wait_and_cap(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Row 4: one status line per busy retry naming the attempt, the
        next wait and the 600 s cap."""
        radio = IcomRadio("192.168.1.100", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        clock = _VirtualMonotonic()
        tokens = [0x3000 + i for i in range(4)]
        logins = [_build_login_response(token=t) for t in tokens]
        busy_left = [2]

        async def _status_flow() -> int:
            if busy_left[0] > 0:
                busy_left[0] -= 1
                clock.advance(_REJECT_STEP_S)
                radio._last_status_error = 0xFFFFFFFF
                return 0
            radio._last_status_error = 0
            return 50001

        send_mock = AsyncMock()
        with _busy_hold_patch_stack(
            radio,
            clock,
            login_responses=logins,
            status_flow=_status_flow,
            send_mock=send_mock,
        ):
            with caplog.at_level(
                "WARNING", logger="rigplane.runtime.session_lifecycle"
            ):
                await radio.connect()

        lines = [
            rec
            for rec in caplog.records
            if rec.name == "rigplane.runtime.session_lifecycle"
            and "fresh login" in rec.getMessage()
        ]
        assert len(lines) == 2
        for i, rec in enumerate(lines, start=1):
            message = rec.getMessage()
            assert f"attempt {i}" in message
            assert "30" in message
            assert "600" in message
        await radio.disconnect()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "model",
        ["IC-705", "IC-7300", "IC-9700", "IC-905", "IC-7610"],
    )
    async def test_first_busy_hold_covers_profile_codec(self, model: str) -> None:
        """MOR-5490: one busy reject then the grant — every profile codec waits.

        Mono-codec profiles (IC-705/7300/9700/905) used to raise
        ConnectionError on the first 0xFFFFFFFF; now the shared hold
        releases the busy-issued token, logs in again, and connects.
        IC-7610 is the stereo control that already held.
        """
        radio = IcomRadio("192.168.1.100", username="u", password="p", model=model)
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        clock = _VirtualMonotonic()
        tokens = [0x5000 + i for i in range(4)]
        logins = [_build_login_response(token=t) for t in tokens]
        busy_left = [1]
        conninfo_tokens: list[int] = []

        async def _status_flow() -> int:
            if busy_left[0] > 0:
                busy_left[0] -= 1
                clock.advance(_REJECT_STEP_S)
                radio._last_status_error = 0xFFFFFFFF
                return 0
            radio._last_status_error = 0
            return 50001

        async def _capture_conninfo(*_args: object, **_kwargs: object) -> None:
            conninfo_tokens.append(radio._token)

        send_mock = AsyncMock(side_effect=_capture_conninfo)
        with _busy_hold_patch_stack(
            radio,
            clock,
            login_responses=logins,
            status_flow=_status_flow,
            send_mock=send_mock,
        ):
            await radio.connect()

        assert radio._civ_port == 50001
        # Two attempts: one conninfo each, the second on a fresh token.
        assert conninfo_tokens == tokens[:2]
        # On the wire: login / token-remove / granting login — the
        # busy-issued token is released before the next login.
        kinds = ["login" if len(p) == 0x80 else "remove" for p in mt.sent_packets]
        assert kinds == ["login", "remove", "login"]
        await radio.disconnect()

    @pytest.mark.asyncio
    async def test_mono_rejection_still_raises_immediately(self) -> None:
        """Row 3 (control): an operator-forced mono rejection never enters
        the budget loop (MOR-5490 holds only profile/default codecs)."""
        radio = IcomRadio(
            "192.168.1.100",
            username="u",
            password="p",
            audio_codec=AudioCodec.PCM_1CH_16BIT,
            audio_codec_explicit=True,
            model="IC-7610",
        )
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        clock = _VirtualMonotonic()
        send_mock = AsyncMock()

        async def _reject_status() -> int:
            radio._last_status_error = 0xFFFFFFFF
            return 0

        with (
            patch.object(radio._control_phase, "_STATUS_RETRY_PAUSE", 0.0),
            patch(
                "rigplane.runtime._control_phase.time.monotonic", new=clock.monotonic
            ),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(radio._control_phase, "_send_conninfo", new=send_mock),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(side_effect=_reject_status),
            ),
        ):
            with pytest.raises(ConnectionError, match="rejected session allocation"):
                await radio.connect()

        assert send_mock.await_count == 1
        assert mt.disconnected is True

    @pytest.mark.asyncio
    async def test_reconnect_busy_reject_relogs_in_with_fresh_token(self) -> None:
        """MOR-6378: the reconnect task waits out a busy radio, uncapped.

        A login refused as busy is never granted later (measured on a real
        IC-7610 and on the simulator), so the automatic reconnect no
        longer re-sends conninfo on the refused login: each busy reject
        RELEASES the busy-issued token and the retry logs in again, one
        busy cooldown (30 s) apart — conninfo exactly once per attempt,
        on that attempt's fresh token. Five busy passes cross the
        four-attempt cap without counting against it. Through every wait
        the radio reads RECONNECTING (never the release's DISCONNECTED),
        so the web guard refuses a user Connect instead of opening a
        second login loop on the same link, and the hold signal carries
        the retry countdown until the grant clears it.
        """
        from types import SimpleNamespace

        from rigplane.web.handlers.control import ControlHandler

        radio = IcomRadio("192.168.1.100", username="u", password="p", model="IC-7610")
        radio._has_connected_once = True
        radio._session_lifecycle._connected_once = True
        # The connect below runs "on the reconnect task": automatic recovery.
        radio._reconnect_task = asyncio.current_task()
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        clock = _VirtualMonotonic()
        tokens = [0x6000 + i for i in range(8)]
        logins = [_build_login_response(token=t) for t in tokens]
        busy_left = [5]
        conninfo_tokens: list[int] = []
        hold_samples: list[bool] = []
        wait_probes: list[tuple[RadioConnectionState, bool, float | None]] = []
        second_connect: asyncio.Task[None] | None = None

        async def _status_flow() -> int:
            hold_samples.append(radio.startup_busy_hold_event.is_set())
            if busy_left[0] > 0:
                busy_left[0] -= 1
                clock.advance(_REJECT_STEP_S)
                radio._last_status_error = 0xFFFFFFFF
                return 0
            radio._last_status_error = 0
            return 50001

        async def _capture_conninfo(*_args: object, **_kwargs: object) -> None:
            conninfo_tokens.append(radio._token)

        async def _wait_probe(seconds: float) -> None:
            nonlocal second_connect
            if seconds < 1:
                return  # the patch also catches the handshake's short sleeps
            stub = SimpleNamespace(_radio=radio)
            guard = ControlHandler._backend_recovering(stub)  # noqa: SLF001
            wait_probes.append(
                (
                    radio.conn_state,
                    guard,
                    radio.startup_busy_hold_retry_in_seconds,
                )
            )
            if second_connect is None:
                # A user Connect pressed during the wait does exactly what
                # the HTTP route does: the guard refuses it, so no second
                # login is ever sent on the link.
                if not guard:
                    second_connect = asyncio.ensure_future(radio.connect())

        send_mock = AsyncMock(side_effect=_capture_conninfo)
        with _busy_hold_patch_stack(
            radio,
            clock,
            login_responses=logins,
            status_flow=_status_flow,
            send_mock=send_mock,
        ):
            with patch(
                "rigplane.runtime.session_lifecycle.asyncio.sleep",
                new=AsyncMock(side_effect=_wait_probe),
            ) as pauses:
                await radio.connect()
        if second_connect is not None:
            # A regression of the guard let the user Connect through; it
            # parked on the connect lock behind the reconnect task and
            # must never have sent a login of its own.
            await second_connect

        assert radio._civ_port == 50001
        # Every refused login is followed by the busy cooldown before the
        # next one: fresh logins are never fired back to back, and the
        # five busy passes never counted against the four-attempt cap.
        assert [c.args[0] for c in pauses.await_args_list if c.args[0] >= 1] == [
            30.0
        ] * 5
        # Six attempts: one conninfo each, every one on a fresh token —
        # never a re-send on a refused login.
        assert conninfo_tokens == tokens[:6]
        assert hold_samples == [False] + [True] * 5
        # Through every wait the radio read RECONNECTING with the hold
        # countdown live, so the web guard refused the user Connect.
        assert wait_probes == [(RadioConnectionState.RECONNECTING, True, 30.0)] * 5
        # On the wire: login / token-remove alternation ending with the
        # granting login — every busy-issued token is removed BEFORE the
        # next login, and the refused user Connect added no login.
        kinds = ["login" if len(p) == 0x80 else "remove" for p in mt.sent_packets]
        assert kinds == ["login", "remove"] * 5 + ["login"]
        removes = _token_remove_tokens([p for p in mt.sent_packets if len(p) == 0x40])
        assert removes == tokens[:5]
        # The profile-selected stereo codec is preserved untouched.
        assert radio._audio_codec == AudioCodec.PCM_2CH_16BIT
        assert radio.conn_state is RadioConnectionState.CONNECTED
        assert radio.startup_busy_hold_event.is_set() is False
        await radio.disconnect()
        assert radio.startup_busy_hold_retry_in_seconds is None
        await radio.disconnect()

    @pytest.mark.asyncio
    async def test_user_connect_busy_reject_answers_at_once(self) -> None:
        """MOR-6440: a user Connect on a busy radio gets its reason at once.

        ONE login with ONE conninfo, given back, then the typed busy error.
        No fresh login, no busy cooldown, no hold signal — the
        release-and-fresh-login path is automatic-reconnect-only.
        """
        radio = IcomRadio("192.0.2.1", username="u", password="p", model="IC-7610")
        radio._has_connected_once = True
        radio._session_lifecycle._connected_once = True
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        clock = _VirtualMonotonic()
        tokens = [0x7000 + i for i in range(4)]
        logins = [_build_login_response(token=t) for t in tokens]
        conninfo_tokens: list[int] = []

        async def _always_busy() -> int:
            radio._last_status_error = 0xFFFFFFFF
            return 0

        async def _capture_conninfo(*_args: object, **_kwargs: object) -> None:
            conninfo_tokens.append(radio._token)

        send_mock = AsyncMock(side_effect=_capture_conninfo)
        with (
            _busy_hold_patch_stack(
                radio,
                clock,
                login_responses=logins,
                status_flow=_always_busy,
                send_mock=send_mock,
            ),
            patch(
                "rigplane.runtime.session_lifecycle.asyncio.sleep", new=AsyncMock()
            ) as pauses,
        ):
            with pytest.raises(RadioSessionBusyError, match="in use"):
                await radio.connect()

        assert conninfo_tokens == tokens[:1]
        assert [c.args[0] for c in pauses.await_args_list if c.args[0]] == []
        logins_sent = [p for p in mt.sent_packets if len(p) == 0x80]
        assert len(logins_sent) == 1
        await radio.disconnect()
        removes = _token_remove_tokens([p for p in mt.sent_packets if len(p) == 0x40])
        assert removes == tokens[:1]
        # The profile-selected stereo codec is preserved untouched.
        assert radio._audio_codec == AudioCodec.PCM_2CH_16BIT
        assert radio.startup_busy_hold_event.is_set() is False
        assert mt.disconnected is True


class TestSoftReconnectFullConnectBusy:
    """MOR-6378: the soft-reconnect full-connect route on a busy refusal.

    ``soft_reconnect``'s "control session not established" branch calls
    ``_connect_once`` directly, not through ``connect_attempt``. A busy
    refusal there raises the private ``_StatusBusyReject``; the route must
    release the refused login, sockets and token and fail the attempt
    with the busy-reject error — never leak the private signal and never
    hold the refused login. The lifecycle's recovery loop then paces each
    fresh login with the busy cooldown, the radio reads RECONNECTING
    through the wait, and the hold signal carries the retry countdown.
    """

    @pytest.mark.asyncio
    async def test_busy_reject_releases_token_and_retries_with_fresh_login(
        self,
    ) -> None:
        from types import SimpleNamespace

        from rigplane.web.handlers.control import ControlHandler

        radio = IcomRadio("192.0.2.1", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        clock = _VirtualMonotonic()
        tokens = [0xA000 + i for i in range(8)]
        logins = [_build_login_response(token=t) for t in tokens]
        granted = [False]
        conninfo_tokens: list[int] = []
        wait_probes: list[tuple[RadioConnectionState, bool, float | None]] = []
        second_connect: asyncio.Task[None] | None = None

        async def _status_flow() -> int:
            if not granted[0]:
                # The initial connect is granted; every recovery attempt
                # below is busy-rejected.
                granted[0] = True
                radio._last_status_error = 0
                return 50001
            clock.advance(_REJECT_STEP_S)
            radio._last_status_error = 0xFFFFFFFF
            return 0

        async def _capture_conninfo(*_args: object, **_kwargs: object) -> None:
            conninfo_tokens.append(radio._token)

        async def _wait_probe(_seconds: float) -> None:
            nonlocal second_connect
            stub = SimpleNamespace(_radio=radio)
            guard = ControlHandler._backend_recovering(stub)  # noqa: SLF001
            wait_probes.append(
                (
                    radio.conn_state,
                    guard,
                    radio.startup_busy_hold_retry_in_seconds,
                )
            )
            if second_connect is None and not guard:
                # A user Connect pressed during the wait does exactly what
                # the HTTP route does when the guard does not refuse: it
                # opens a second login loop on the same link.
                second_connect = asyncio.ensure_future(radio.connect())

        send_mock = AsyncMock(side_effect=_capture_conninfo)
        with _busy_hold_patch_stack(
            radio,
            clock,
            login_responses=logins,
            status_flow=_status_flow,
            send_mock=send_mock,
        ):
            await radio.connect()
            assert radio._has_connected_once is True
            # The control session is gone and there is no CI-V transport:
            # soft_reconnect takes the full-connect route.
            mt.state = ConnectionState.DISCONNECTED
            radio._civ_transport = None
            with patch(
                "rigplane.runtime.session_lifecycle.asyncio.sleep",
                new=AsyncMock(side_effect=_wait_probe),
            ) as pauses:
                with pytest.raises(ConnectionError, match="Soft reconnect exhausted"):
                    await radio.soft_reconnect()
        if second_connect is not None:
            await second_connect

        # Three recovery attempts, each a fresh login busy-rejected once:
        # conninfo is sent exactly once per attempt, on that attempt's
        # fresh token — never re-sent on a refused login.
        assert conninfo_tokens == tokens[:4]
        # Every busy pass waited the busy cooldown — never the recovery
        # backoff — with the radio reading RECONNECTING and the hold
        # countdown live, so the web guard refused a user Connect instead
        # of opening a second login loop.
        assert [c.args[0] for c in pauses.await_args_list] == [30.0] * 3
        assert wait_probes == [(RadioConnectionState.RECONNECTING, True, 30.0)] * 3
        # Every refused login is released: a token-remove for each of the
        # three recovery attempts' tokens went out before the next login.
        removes = _token_remove_tokens([p for p in mt.sent_packets if len(p) == 0x40])
        assert removes[:3] == tokens[1:4]
        logins_sent = [p for p in mt.sent_packets if len(p) == 0x80]
        assert len(logins_sent) == 4
        assert mt.disconnected is True
        assert radio.conn_state is RadioConnectionState.DISCONNECTED
        assert radio.startup_busy_hold_event.is_set() is False
        assert radio.startup_busy_hold_retry_in_seconds is None
        await radio.disconnect()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("auth_error", "waits"),
        [(0xFFFFFFFF, [30.0] * 3), (0xFEFFFFFF, [0.0] * 2)],
        ids=["busy", "credentials"],
    )
    async def test_login_stage_refusal_waits_only_when_busy(
        self, auth_error: int, waits: list[float]
    ) -> None:
        """MOR-6439: a busy answer to the login itself waits like any busy one.

        A credential refusal (0xFEFFFFFF) is not a busy radio and keeps the
        plain recovery backoff.
        """
        radio = IcomRadio("192.168.1.100", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        refused = bytearray(_build_login_response())
        struct.pack_into("<I", refused, 0x30, auth_error)
        states: list[RadioConnectionState] = []

        async def _granted() -> int:
            return 50001

        async def _record_wait(_seconds: float) -> None:
            states.append(radio.conn_state)

        with _busy_hold_patch_stack(
            radio,
            _VirtualMonotonic(),
            login_responses=[_build_login_response(), *[bytes(refused)] * 3],
            status_flow=_granted,
            send_mock=AsyncMock(),
        ):
            await radio.connect()
            mt.state = ConnectionState.DISCONNECTED
            radio._civ_transport = None
            with patch(
                "rigplane.runtime.session_lifecycle.asyncio.sleep",
                new=AsyncMock(side_effect=_record_wait),
            ) as pauses:
                with pytest.raises(ConnectionError, match="Soft reconnect exhausted"):
                    await radio.soft_reconnect()

        assert [c.args[0] for c in pauses.await_args_list] == waits
        if auth_error == 0xFFFFFFFF:
            assert states == [RadioConnectionState.RECONNECTING] * 3
        assert len([p for p in mt.sent_packets if len(p) == 0x80]) == 4
        await radio.disconnect()


class TestSoftReconnectControlGate:
    """MOR-6385: the soft-reconnect no-op requires a live control session.

    A CI-V transport that is open with data flowing used to make the
    no-op report the radio CONNECTED without looking at the control
    session. With the control transport closed (or never marked
    CONNECTED) the radio then sat "connected" with no control session and
    nothing repaired it. The no-op now requires a live control session
    too; otherwise the stalled teardown (with
    ``release_managed_tx_before_retirement``) and the full connect run.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("control_loss", ["socket-closed", "not-connected"])
    async def test_noop_requires_live_control_session(self, control_loss: str) -> None:
        radio = IcomRadio("192.0.2.1", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        clock = _VirtualMonotonic()
        tokens = [0xB000 + i for i in range(4)]
        logins = [_build_login_response(token=t) for t in tokens]
        conninfo_tokens: list[int] = []

        async def _grant_status() -> int:
            radio._last_status_error = 0
            return 50001

        async def _capture_conninfo(*_args: object, **_kwargs: object) -> None:
            conninfo_tokens.append(radio._token)

        send_mock = AsyncMock(side_effect=_capture_conninfo)
        with _busy_hold_patch_stack(
            radio,
            clock,
            login_responses=logins,
            status_flow=_grant_status,
            send_mock=send_mock,
        ):
            await radio.connect()
            civ_before = radio._civ_transport
            assert civ_before is not None
            # The CI-V transport looks healthy — open and receiving — but
            # the control session is gone: its socket is closed while the
            # state still reads CONNECTED (``IcomTransport.disconnect``
            # drops the socket first), or it is not CONNECTED at all.
            civ_before._udp_transport = object()  # type: ignore[attr-defined]
            radio._last_civ_data_received = clock.monotonic()
            if control_loss == "socket-closed":
                mt.state = ConnectionState.CONNECTED
                mt._udp_transport = None  # type: ignore[attr-defined]
            else:
                mt._udp_transport = object()  # type: ignore[attr-defined]
                mt.state = ConnectionState.DISCONNECTED
            with (
                patch.object(radio, "_start_identity_read"),
                patch.object(radio, "rearm_managed_tx", new=AsyncMock()),
                patch.object(radio, "_ensure_audio_transport", new=AsyncMock()),
                # A transport of its own, so the rebuild is observable.
                patch(
                    "rigplane.transport.IcomCivTransport",
                    return_value=ConnectMockTransport(),
                ),
            ):
                await radio.soft_reconnect()

        # No no-op: the stalled CI-V transport was torn down and the full
        # connect ran — a reconnect on the control transport, a fresh
        # login, a new CI-V transport, and the radio back to CONNECTED.
        assert civ_before.disconnected is True
        assert getattr(mt, "reconnect_args", None) is not None
        assert radio._civ_transport is not civ_before
        assert radio.conn_state is RadioConnectionState.CONNECTED
        assert conninfo_tokens == tokens[:2]
        await radio.disconnect()


class TestStartupBusyForeignHold:
    """Foreign-holder 0xFDFFFFFF rides the resident busy hold (same
    cadence and budget as 0xFFFFFFFF), never stereo fallback.
    Scripted fakes through the production path.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("radio_kwargs", "expected_codec"),
        [
            pytest.param(
                {"model": "IC-7610"},
                AudioCodec.PCM_2CH_16BIT,
                id="default-ic7610-profile-stereo",
            ),
            pytest.param(
                {
                    "audio_codec": AudioCodec.PCM_2CH_16BIT,
                    "profile": _lan_profile_without_codec_preference(),
                },
                AudioCodec.PCM_2CH_16BIT,
                id="global-stereo",
            ),
            pytest.param(
                {
                    "audio_codec": AudioCodec.PCM_2CH_16BIT,
                    "audio_codec_explicit": True,
                    "model": "IC-7610",
                },
                AudioCodec.PCM_2CH_16BIT,
                id="explicit-stereo",
            ),
            pytest.param(
                {"audio_codec": AudioCodec.PCM_1CH_16BIT, "model": "IC-7610"},
                AudioCodec.PCM_1CH_16BIT,
                id="mono",
            ),
        ],
    )
    async def test_persistent_foreign_busy_uses_resident_hold(
        self,
        radio_kwargs: dict[str, object],
        expected_codec: AudioCodec,
    ) -> None:
        """Persistent 0xFDFFFFFF stops at the live-holder error, not a hard
        failure: each reject releases its token and the retry logs in
        again, so the wire shows strict login/remove alternation with one
        conninfo per fresh claim — never a conninfo retry on a
        busy-issued token and never a generic ConnectionError. The
        requested codec is preserved untouched on every row.
        """
        from rigplane.core.exceptions import RadioSessionHeldError

        radio = IcomRadio(
            "192.168.1.100",
            username="u",
            password="p",
            **radio_kwargs,  # type: ignore[arg-type]
        )
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        clock = _VirtualMonotonic()
        tokens = [0x7000 + i for i in range(8)]
        logins = [_build_login_response(token=t) for t in tokens]
        codec_before = radio._audio_codec
        send_mock = AsyncMock()

        async def _reject_status() -> int:
            clock.advance(_REJECT_STEP_S)
            radio._last_status_error = 0xFDFFFFFF
            return 0

        with _busy_hold_patch_stack(
            radio,
            clock,
            login_responses=logins,
            status_flow=_reject_status,
            send_mock=send_mock,
        ):
            with pytest.raises(
                RadioSessionHeldError, match="another client holds the session"
            ) as excinfo:
                await radio.connect()

        message = str(excinfo.value)
        assert "Check for another active radio client before retrying." in message
        assert "this computer" not in message
        assert "runs here" not in message
        assert "stop one of them" not in message
        # The held-subclass error stayed reachable; the codec was never
        # downgraded.
        assert radio._audio_codec == expected_codec == codec_before
        # Four attempts (virtual +0/+35/+70/+105 s, stop at the 90 s
        # threshold): one conninfo per attempt, each on a fresh claim.
        assert send_mock.await_count == 4
        kinds = ["login" if len(p) == 0x80 else "remove" for p in mt.sent_packets]
        # Every attempt's token is released, including the stopping
        # fourth — no leak.
        assert kinds == ["login", "remove"] * 4
        removes = _token_remove_tokens([p for p in mt.sent_packets if len(p) == 0x40])
        assert removes == tokens[:4]
        assert mt.disconnected is True

    @pytest.mark.asyncio
    async def test_foreign_busy_hold_beyond_the_cap_raises_never_ready(self) -> None:
        """Foreign-holder hold outliving the 600 s cap: resident never-ready.

        Same backstop as the same-computer cap row, with the neutral
        terminal wording and every pass released.
        """
        with patch.object(
            ControlPhaseRuntime, "STARTUP_BUSY_LIVE_HOLDER_AFTER_S", None
        ):
            radio = IcomRadio(
                "192.168.1.100", username="u", password="p", model="IC-7610"
            )
            mt = ConnectMockTransport()
            radio._ctrl_transport = mt
            clock = _VirtualMonotonic()
            tokens = [0x8000 + i for i in range(40)]
            logins = [_build_login_response(token=t) for t in tokens]

            async def _reject_status() -> int:
                clock.advance(_REJECT_STEP_S)
                radio._last_status_error = 0xFDFFFFFF
                return 0

            send_mock = AsyncMock()
            with _busy_hold_patch_stack(
                radio,
                clock,
                login_responses=logins,
                status_flow=_reject_status,
                send_mock=send_mock,
            ):
                with pytest.raises(ConnectionError) as excinfo:
                    await radio.connect()

            message = str(excinfo.value)
            assert "never became ready" in message
            assert "Check for another active radio client before retrying." in message
            assert "this computer" not in message
            assert "runs here" not in message
            assert "stop one of them" not in message

        assert send_mock.await_count == 19
        kinds = ["login" if len(p) == 0x80 else "remove" for p in mt.sent_packets]
        assert kinds == ["login", "remove"] * 19
        removes = _token_remove_tokens([p for p in mt.sent_packets if len(p) == 0x40])
        assert removes == tokens[:19]
        assert mt.disconnected is True


class TestStartupBusyLiveHolder:
    """MOR-3391 part 1b: stop the start-up busy retry on a proven LIVE holder.

    Production path: two real ``IcomRadio`` clients against
    ``MockIcomRadio`` in single-owner mode, with the 90 s threshold / 30 s
    cadence scaled to 1.5 s / 0.5 s — the 3:1 ratio is what the rule pins,
    so attempts start at about +0/+0.5/+1.0/+1.5 s after the first busy.
    """

    @staticmethod
    def _client_args(sim: MockIcomRadio) -> dict[str, object]:
        return {
            "host": "127.0.0.1",
            "port": sim.control_port,
            "username": "testuser",
            "password": "testpass",
            "timeout": 2.0,
            "model": "IC-7610",
        }

    @staticmethod
    def _silence_owner(owner: IcomRadio) -> None:
        """Stop the owner's keepalive senders without releasing its session.

        One final ping fixes the hold expiry to now, then cancelling the
        control ping loop, token renewal and watchdog leaves the radio
        holding the owner's session until the simulator's keepalive timer
        expires — a dead client that went silent.
        """
        owner._ctrl_transport._send_ping()
        ping_task = owner._ctrl_transport._ping_task
        if ping_task is not None and not ping_task.done():
            ping_task.cancel()
        owner._control_phase._stop_token_renewal()
        owner._control_phase._stop_watchdog()

    @pytest.mark.asyncio
    async def test_live_owner_second_client_stops_after_four_logins(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A live owner: busy at +0/+0.5/+1.0, then the +1.5 s attempt stops.

        The second client raises the honest error after exactly four logins
        and never logs in again; the owner still holds its session.
        """
        sim = MockIcomRadio(single_owner=True, keepalive_hold_s=30.0)
        await sim.start()
        owner = IcomRadio(**self._client_args(sim))  # type: ignore[arg-type]
        second: IcomRadio | None = None
        try:
            with fast_connect():
                await owner.connect()
            assert sim.session_held
            first_owner = sim.owner
            logins_before = sim.login_count
            busy_before = sim.busy_rejects
            # The live-holder rule compares attempt start times, and on the
            # wall clock a slow login (a loaded host) pushes the third start
            # past +1.5 s. The lifecycle module's own clock and cooldown sleep
            # run on the shared virtual clock, which moves only by the
            # cooldowns, so the starts are exactly +0/+0.5/+1.0/+1.5 s; the
            # sockets stay real.
            VirtualClock(start=1_000.0).scope_to(monkeypatch, session_lifecycle_module)
            with (
                patch.object(ControlPhaseRuntime, "_STATUS_REJECT_COOLDOWN", 0.5),
                patch.object(
                    ControlPhaseRuntime, "STARTUP_BUSY_LIVE_HOLDER_AFTER_S", 1.5
                ),
            ):
                second = IcomRadio(**self._client_args(sim))  # type: ignore[arg-type]
                with fast_connect():
                    with pytest.raises(ConnectionError) as excinfo:
                        await second.connect()

            message = str(excinfo.value)
            assert "radio busy: another client holds the session" in message
            assert "Check for another active radio client before retrying." in message
            assert "this computer" not in message
            assert "runs here" not in message
            assert "stop one of them" not in message
            assert sim.login_count - logins_before == 4
            assert sim.busy_rejects - busy_before == 4
            # None after the stop: past one scaled cooldown, counts frozen.
            await asyncio.sleep(0.6)
            assert sim.login_count - logins_before == 4
            assert sim.busy_rejects - busy_before == 4
            assert sim.session_held
            assert sim.owner == first_owner
            assert owner.connected
        finally:
            with contextlib.suppress(Exception):
                await owner.disconnect()
            if second is not None:
                with contextlib.suppress(Exception):
                    await second.disconnect()
            await sim.stop()

    @pytest.mark.asyncio
    async def test_dead_hold_expiry_grants_before_the_threshold(self) -> None:
        """A silent dead client: busy once, then the hold expires and grants.

        The owner's hold (0.5 s from its last ping) expires between the
        second client's attempts (0.5 s cadence, 1.5 s threshold), so the
        second attempt is granted and the client connects under a new owner.
        """
        sim = MockIcomRadio(single_owner=True, keepalive_hold_s=0.5)
        await sim.start()
        owner = IcomRadio(**self._client_args(sim))  # type: ignore[arg-type]
        second: IcomRadio | None = None
        try:
            with fast_connect():
                await owner.connect()
            assert sim.session_held
            self._silence_owner(owner)
            logins_before = sim.login_count
            claims_before = sim.session_claims
            busy_before = sim.busy_rejects
            with (
                patch.object(ControlPhaseRuntime, "_STATUS_REJECT_COOLDOWN", 0.5),
                patch.object(
                    ControlPhaseRuntime, "STARTUP_BUSY_LIVE_HOLDER_AFTER_S", 1.5
                ),
            ):
                second = IcomRadio(**self._client_args(sim))  # type: ignore[arg-type]
                with fast_connect():
                    await second.connect()

            assert second.connected
            assert sim.login_count - logins_before == 2
            assert sim.busy_rejects - busy_before == 1
            assert sim.session_held
            # The second client holds a fresh claim, not the dead owner's
            # session: owner identity cannot prove freshness (a reconnecting
            # client may legitimately reuse its UDP source port and my_id,
            # MOR-4214), the claim counter does.
            assert sim.session_claims - claims_before == 1
            assert sim.owner is not None
        finally:
            with contextlib.suppress(Exception):
                await owner.disconnect()
            if second is not None:
                with contextlib.suppress(Exception):
                    await second.disconnect()
            await sim.stop()


class TestSessionRejectHint:
    """MOR-2630: rejection messages must say what the error code means."""

    def test_same_computer_hint(self) -> None:
        hint = _session_reject_hint(0xFFFFFFFF)
        assert "from this computer" in hint
        assert "One RigPlane server per radio" in hint

    def test_other_computer_hint(self) -> None:
        hint = _session_reject_hint(0xFDFFFFFF)
        assert "another computer" in hint

    def test_unknown_error_hint_is_generic(self) -> None:
        hint = _session_reject_hint(0x00000000)
        assert "this computer" not in hint
        assert "another computer" not in hint

    @pytest.mark.asyncio
    async def test_mono_rejection_message_names_same_computer(self) -> None:
        """Operator-forced mono rx_codec + 0xFFFFFFFF → the raised message
        explains the code (no busy hold for a user-forced codec)."""
        radio = IcomRadio(
            "192.168.1.100",
            username="u",
            password="p",
            audio_codec=AudioCodec.PCM_1CH_16BIT,
            audio_codec_explicit=True,
            model="IC-7610",
        )
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        clock = _VirtualMonotonic()

        async def _reject_status() -> int:
            clock.advance(_REJECT_STEP_S)
            radio._last_status_error = 0xFFFFFFFF
            return 0

        with (
            patch.object(radio._control_phase, "_STATUS_RETRY_PAUSE", 0.0),
            patch(
                "rigplane.runtime._control_phase.time.monotonic", new=clock.monotonic
            ),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(radio._control_phase, "_send_conninfo", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(side_effect=_reject_status),
            ),
        ):
            with pytest.raises(ConnectionError) as excinfo:
                await radio.connect()

        message = str(excinfo.value)
        assert message.startswith("Radio rejected session allocation")
        assert "from this computer" in message
        assert "Wait 30-60s" not in message
        assert mt.disconnected is True

    @pytest.mark.asyncio
    async def test_persistent_busy_stops_with_live_holder_message(self) -> None:
        """DEFAULT codec + persistent 0xFFFFFFFF → the part-1b live-holder
        stop: attempts start at +0/+35/+70/+105 virtual seconds, so the
        fourth (at or after first-busy + 90 s) raises the honest error
        instead of retrying into the 600 s budget. The terminal wording
        stays neutral about which computer holds the session."""
        radio = IcomRadio("192.168.1.100", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        clock = _VirtualMonotonic()
        tokens = [0x4000 + i for i in range(40)]
        logins = [_build_login_response(token=t) for t in tokens]
        send_mock = AsyncMock()

        async def _reject_status() -> int:
            clock.advance(_REJECT_STEP_S)
            radio._last_status_error = 0xFFFFFFFF
            return 0

        with _busy_hold_patch_stack(
            radio,
            clock,
            login_responses=logins,
            status_flow=_reject_status,
            send_mock=send_mock,
        ):
            with pytest.raises(ConnectionError) as excinfo:
                await radio.connect()

        message = str(excinfo.value)
        assert "another client holds the session" in message
        assert "Check for another active radio client before retrying." in message
        assert "this computer" not in message
        assert "runs here" not in message
        assert "stop one of them" not in message
        # Exactly four logins — one conninfo per attempt, none after the stop.
        assert send_mock.await_count == 4

        assert mt.disconnected is True


class TestStartupBusyHoldSignal:
    """MOR-3391 part 2: the public busy-hold surface on the radio.

    The start-up gate in ``cli`` and the web wire read the hold through
    ``startup_busy_hold_event`` / ``startup_busy_hold_retry_in_seconds``
    instead of the private session lifecycle: the signal is set while a
    first-connect busy cooldown owns the loop, never on a reconnect, and
    clears when the grant lands.
    """

    @pytest.mark.asyncio
    async def test_busy_signal_set_during_first_connect_hold(self) -> None:
        """Two busy rejects then acceptance: the signal owns the hold."""

        radio = IcomRadio("192.168.1.100", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        clock = _VirtualMonotonic()
        tokens = [0x5000 + i for i in range(4)]
        logins = [_build_login_response(token=t) for t in tokens]
        busy_left = [2]
        observed: list[tuple[bool, object]] = []

        async def _status_flow() -> int:
            observed.append(
                (
                    radio.startup_busy_hold_event.is_set(),
                    radio.startup_busy_hold_retry_in_seconds,
                )
            )
            if busy_left[0] > 0:
                busy_left[0] -= 1
                clock.advance(_REJECT_STEP_S)
                radio._last_status_error = 0xFFFFFFFF
                return 0
            radio._last_status_error = 0
            return 50001

        send_mock = AsyncMock()
        with _busy_hold_patch_stack(
            radio,
            clock,
            login_responses=logins,
            status_flow=_status_flow,
            send_mock=send_mock,
        ):
            await radio.connect()

        assert radio._civ_port == 50001
        # The first sample runs before any reject (no hold yet); every
        # sample after a reject runs during the next attempt, inside the
        # hold between passes.
        assert observed[0] == (False, None)
        assert len(observed) == 3
        for held, retry in observed[1:]:
            assert held is True
            assert isinstance(retry, (int, float)) and not isinstance(retry, bool)
            assert retry >= 0
        # The grant clears the signal and the retry number with it.
        assert radio.startup_busy_hold_event.is_set() is False
        assert radio.startup_busy_hold_retry_in_seconds is None
        await radio.disconnect()

    @pytest.mark.asyncio
    async def test_user_reconnect_busy_reject_never_sets_the_busy_signal(self) -> None:
        """A user's later Connect fails on the first busy answer: no hold signal."""

        mech = FakeMechanism()
        lifecycle = CoreRadioSessionLifecycle(
            mech,
            reject_cooldown_s=0.0,
            not_ready_cooldown_s=0.0,
            max_connect_attempts=3,
            first_connect_busy_cooldown_s=30.0,
            first_connect_busy_budget_s=600.0,
        )
        lifecycle._connected_once = True
        mech.queue_busy_reject()
        # Sampled at each attempt's start: the terminal DISCONNECTED
        # clears the event, so only per-attempt samples prove the
        # reconnect path never raised it mid-loop.
        seen: list[bool] = []
        original_attempt = mech.connect_attempt

        async def _probing_attempt() -> AttemptResult:
            seen.append(lifecycle.startup_busy_hold_event.is_set())
            return await original_attempt()

        mech.connect_attempt = _probing_attempt  # type: ignore[method-assign]
        with pytest.raises(RadioSessionBusyError):
            await lifecycle.connect()

        assert mech.connect_calls == 1
        assert mech.release_calls == 1
        assert seen == [False]
        assert lifecycle.startup_busy_hold_event.is_set() is False
        assert lifecycle.startup_busy_hold_retry_in_seconds is None

    @pytest.mark.asyncio
    async def test_not_ready_between_busy_passes_keeps_the_hold_retry_number(
        self,
    ) -> None:
        """A NOT_READY pass mid-hold keeps serving the hold's retry number.

        Pin for the served wire: after a busy pass, a SESSION_NOT_READY
        attempt must not clear the hold's cooldown total while the hold
        event is still set — ``startup_busy_hold_retry_in_seconds`` keeps
        reporting the hold's cooldown (never null, which ``/readyz``
        would serve as 0.0) until the grant lands.
        """

        mech = FakeMechanism()
        busy_cooldown = 0.05
        lifecycle = CoreRadioSessionLifecycle(
            mech,
            reject_cooldown_s=30.0,
            not_ready_cooldown_s=0.07,
            max_connect_attempts=5,
            first_connect_busy_cooldown_s=busy_cooldown,
            first_connect_busy_budget_s=600.0,
        )
        mech.queue_busy_reject()
        mech.queue_not_ready()
        mech.queue_busy_reject()
        mech.queue_ok()
        samples: list[float | None] = []
        original_attempt = mech.connect_attempt

        async def _probing_attempt() -> AttemptResult:
            samples.append(lifecycle.startup_busy_hold_retry_in_seconds)
            return await original_attempt()

        mech.connect_attempt = _probing_attempt  # type: ignore[method-assign]
        await lifecycle.connect()

        assert samples == [None, busy_cooldown, busy_cooldown, busy_cooldown]
        assert lifecycle.startup_busy_hold_event.is_set() is False
        assert lifecycle.startup_busy_hold_retry_in_seconds is None

    @pytest.mark.asyncio
    async def test_busy_retry_number_inside_cooldown_is_the_live_remainder(
        self,
    ) -> None:
        """Inside the busy COOLDOWN sleep the number is the live remainder.

        Sampled from within the cooldown wait itself: it equals the
        lifecycle's remaining time and is already less than the hold's
        total — the value ``/readyz`` serves as ``retryInSeconds`` while
        a re-login waits.
        """

        radio = IcomRadio("192.168.1.100", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        clock = _VirtualMonotonic()
        tokens = [0x6000 + i for i in range(3)]
        logins = [_build_login_response(token=t) for t in tokens]
        busy_left = [1]
        samples: list[tuple[float | None, float | None, float | None]] = []

        async def _status_flow() -> int:
            if busy_left[0] > 0:
                busy_left[0] -= 1
                clock.advance(_REJECT_STEP_S)
                radio._last_status_error = 0xFFFFFFFF
                return 0
            radio._last_status_error = 0
            return 50001

        async def _sampling_sleep(delay: float) -> None:
            lifecycle = radio._session_lifecycle
            if lifecycle.status.cooldown_remaining_s is None:
                # Not a cooldown wait (the connect's own pacing sleeps):
                # pass through as a no-op like the stack's sleep double.
                return
            # Half the cooldown elapses "during" the wait, so the live
            # remainder is strictly below the hold's total when sampled.
            clock.advance(delay / 2)
            samples.append(
                (
                    radio.startup_busy_hold_retry_in_seconds,
                    lifecycle.status.cooldown_remaining_s,
                    lifecycle.status.cooldown_total_s,
                )
            )

        send_mock = AsyncMock()
        with _busy_hold_patch_stack(
            radio,
            clock,
            login_responses=logins,
            status_flow=_status_flow,
            send_mock=send_mock,
        ):
            with patch(
                "rigplane.runtime.session_lifecycle.asyncio.sleep",
                new=_sampling_sleep,
            ):
                await radio.connect()

        assert radio._civ_port == 50001
        assert len(samples) == 1
        retry, remaining, total = samples[0]
        assert isinstance(retry, float)
        assert isinstance(remaining, float)
        assert isinstance(total, float)
        assert retry == remaining
        assert retry < total
        assert radio.startup_busy_hold_event.is_set() is False
        assert radio.startup_busy_hold_retry_in_seconds is None
        await radio.disconnect()

    @pytest.mark.asyncio
    async def test_discovery_pass_reports_the_busy_hold_like_a_busy_reject(
        self,
    ) -> None:
        """A discovery-timeout pass holds the same busy signal as a reject.

        MOR-3391 part 2 round 3: after one busy reject an unanswered
        discovery counts as a busy pass, so the hold event stays set and
        the retry number keeps reporting the cooldown until the grant
        clears both. The live-holder stop is off here (``None``) to reach
        the grant; the stop's own clearing is pinned below.
        """

        mech = FakeMechanism()
        busy_cooldown = 0.05
        lifecycle = CoreRadioSessionLifecycle(
            mech,
            reject_cooldown_s=30.0,
            not_ready_cooldown_s=0.07,
            max_connect_attempts=5,
            first_connect_busy_cooldown_s=busy_cooldown,
            first_connect_busy_budget_s=600.0,
            first_connect_busy_live_holder_after_s=None,
        )
        mech.queue_busy_reject()
        mech.queue_discovery_timeout()
        mech.queue_ok()
        samples: list[tuple[bool, float | None]] = []
        original_attempt = mech.connect_attempt

        async def _probing_attempt() -> AttemptResult:
            samples.append(
                (
                    lifecycle.startup_busy_hold_event.is_set(),
                    lifecycle.startup_busy_hold_retry_in_seconds,
                )
            )
            return await original_attempt()

        mech.connect_attempt = _probing_attempt  # type: ignore[method-assign]
        await lifecycle.connect()

        assert samples == [
            (False, None),
            (True, busy_cooldown),
            (True, busy_cooldown),
        ]
        assert lifecycle.startup_busy_hold_event.is_set() is False
        assert lifecycle.startup_busy_hold_retry_in_seconds is None

    @pytest.mark.asyncio
    async def test_live_holder_stop_after_a_discovery_pass_clears_the_signal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The stop clears the hold even when a discovery pass triggers it.

        MOR-3391 part 2 round 3: the first attempt busy-rejects (one real
        cooldown, so the second attempt starts past the compressed
        threshold) and the second — a discovery timeout — already proves
        a live holder, so the loop raises the honest busy error (never
        the discovery message) and the hold clears with the stop. The
        production 90 s cadence is pinned by part 1b's own rows.
        """

        mech = FakeMechanism()
        lifecycle = CoreRadioSessionLifecycle(
            mech,
            reject_cooldown_s=30.0,
            not_ready_cooldown_s=0.07,
            max_connect_attempts=5,
            first_connect_busy_cooldown_s=0.05,
            first_connect_busy_budget_s=600.0,
            first_connect_busy_live_holder_after_s=0.01,
        )
        mech.queue_busy_reject()
        mech.queue_discovery_timeout()
        samples: list[tuple[bool, float | None]] = []
        real_sleep = asyncio.sleep

        async def _recording_sleep(delay: float) -> None:
            samples.append(
                (
                    lifecycle.startup_busy_hold_event.is_set(),
                    lifecycle.startup_busy_hold_retry_in_seconds,
                )
            )
            await real_sleep(delay)

        monkeypatch.setattr(
            "rigplane.runtime.session_lifecycle.asyncio.sleep", _recording_sleep
        )

        with pytest.raises(ConnectionError) as excinfo:
            await lifecycle.connect()

        message = str(excinfo.value)
        assert "another client holds the session" in message
        assert "did not respond to discovery" not in message
        assert mech.connect_calls == 2
        # The single pass set the hold before the stop cleared it.
        assert len(samples) == 1
        assert samples[0][0] is True
        assert isinstance(samples[0][1], float)
        assert lifecycle.state is LifecycleState.DISCONNECTED
        assert lifecycle.startup_busy_hold_event.is_set() is False
        assert lifecycle.startup_busy_hold_retry_in_seconds is None


class _FakeSocket:
    def __init__(self, sockname: tuple[str, int]) -> None:
        self.sockname = sockname
        self.bound: tuple[str, int] | None = None
        self.connected: tuple[str, int] | None = None
        self.close_count = 0

    def connect(self, addr: tuple[str, int]) -> None:
        self.connected = addr

    def bind(self, addr: tuple[str, int]) -> None:
        self.bound = addr

    def getsockname(self) -> tuple[str, int]:
        return self.sockname

    def close(self) -> None:
        self.close_count += 1


class TestWifiBindBehavior:
    @pytest.mark.asyncio
    async def test_connect_uses_routed_local_bind_host_for_control_and_civ(
        self,
    ) -> None:
        radio = IcomRadio("192.168.2.1", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt

        probe_sock = _FakeSocket(("192.168.2.194", 40000))
        civ_sock = _FakeSocket(("192.168.2.194", 50002))
        audio_sock = _FakeSocket(("192.168.2.194", 50003))

        fake_civ_transport = ConnectMockTransport()
        mt._udp_transport = object()
        fake_civ_transport._udp_transport = object()

        async def _mark_ready(_transport: object) -> int:
            radio._civ_stream_ready = True
            radio._last_civ_data_received = time.monotonic()
            return 0

        with (
            patch(
                "rigplane._control_phase._socket.socket",
                side_effect=[probe_sock, civ_sock, audio_sock],
            ),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(radio._control_phase, "_send_conninfo", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(return_value=50002),
            ),
            patch.object(radio._control_phase, "_start_token_renewal"),
            patch.object(radio._control_phase, "_start_watchdog"),
            patch.object(radio._control_phase, "_send_open_close", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_flush_queue",
                new=AsyncMock(side_effect=_mark_ready),
            ),
            patch.object(radio._civ_runtime, "start_pump"),
            patch.object(radio._civ_runtime, "start_data_watchdog"),
            patch.object(radio._civ_runtime, "start_worker"),
            patch(
                "rigplane.transport.IcomCivTransport", return_value=fake_civ_transport
            ),
            patch.object(radio, "_fetch_initial_state", new=AsyncMock()),
            # Same MOR-3064 seam as the discovery-retry test: the fake CI-V
            # transport runs no rx pump here either.
            patch.object(
                radio,
                "_read_lan_identity_payload",
                new=AsyncMock(return_value=b"\x98"),
            ),
        ):
            await radio.connect()

        assert probe_sock.connected == ("192.168.2.1", 50001)
        assert civ_sock.bound == ("192.168.2.194", 0)
        assert audio_sock.bound == ("192.168.2.194", 0)
        assert mt.connect_args["local_host"] == "192.168.2.194"
        assert fake_civ_transport.connect_args == {
            "host": "192.168.2.1",
            "port": 50002,
            "local_host": "192.168.2.194",
            "local_port": 50002,
        }
        await radio.disconnect()

    @pytest.mark.asyncio
    async def test_connect_raises_on_persistent_civ_port_zero_without_error_flag(
        self,
    ) -> None:
        """civ_port=0 after all retries (no 0xFFFFFFFF flag) also raises ConnectionError."""
        radio = IcomRadio("192.168.1.100", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt

        async def _zero_status() -> int:
            # No error flag — just persistent civ_port=0
            radio._last_status_error = 0
            return 0

        with (
            patch.object(radio._control_phase, "_STATUS_RETRY_PAUSE", 0.0),
            patch.object(
                radio._control_phase,
                "_wait_for_packet",
                new=AsyncMock(return_value=_build_login_response()),
            ),
            patch.object(radio._control_phase, "_send_token_ack", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_guid",
                new=AsyncMock(return_value=b"\x00" * 16),
            ),
            patch.object(radio._control_phase, "_send_conninfo", new=AsyncMock()),
            patch.object(
                radio._control_phase,
                "_receive_civ_port",
                new=AsyncMock(side_effect=_zero_status),
            ),
        ):
            with pytest.raises(ConnectionError, match="rejected session allocation"):
                await radio.connect()

        assert mt.disconnected is True


class TestAuthTokenLogRedaction:
    @pytest.mark.asyncio
    async def test_authenticated_info_omits_token(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The auth success INFO names the endpoint without the session token.

        Drives the production ``_connect_once`` auth path with a fake
        login response; the GUID/status steps reuse ``_ConnectOnceStubs``.
        """
        synthetic_token = 0x1A2B3C4D
        radio = IcomRadio("192.168.1.100", username="u", password="p", model="IC-7610")
        mt = ConnectMockTransport()
        radio._ctrl_transport = mt
        mt.queue_response(_build_conninfo())
        with _ConnectOnceStubs(radio):
            radio._control_phase._wait_for_packet = AsyncMock(  # type: ignore[method-assign]
                return_value=_build_login_response(token=synthetic_token)
            )
            with caplog.at_level("INFO", logger="rigplane.runtime._control_phase"):
                try:
                    await radio._control_phase._connect_once()
                    # Token state remains assigned; control behavior untouched.
                    assert radio._token == synthetic_token
                    assert radio._civ_port == 50002
                    auth_records = [
                        rec
                        for rec in caplog.records
                        if rec.name == "rigplane.runtime._control_phase"
                        and rec.levelname == "INFO"
                        and rec.getMessage().startswith("Authenticated with")
                    ]
                    assert len(auth_records) == 1
                    rec = auth_records[0]
                    rendered = rec.getMessage()
                    # Successful-auth context/endpoint remains.
                    assert "192.168.1.100" in rendered
                    assert str(radio._port) in rendered
                    # Token absent from both the rendered INFO and the record args.
                    token_hex = f"{synthetic_token:08X}"
                    assert token_hex not in rendered
                    assert token_hex.lower() not in rendered
                    assert rec.args is not None
                    assert isinstance(rec.args, tuple)
                    assert synthetic_token not in rec.args
                    assert token_hex not in " ".join(str(arg) for arg in rec.args)
                    assert token_hex.lower() not in " ".join(
                        str(arg) for arg in rec.args
                    )
                finally:
                    try:
                        await radio.disconnect()
                    finally:
                        radio._control_phase._close_pending_sockets()
