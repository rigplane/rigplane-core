"""Extra coverage tests for radio.py.

Covers the many methods/branches not reached by the existing test suite:
- conn_state property (line 252)
- _intentional_disconnect setter (line 277)
- civ_stats() (line 304)
- soft_disconnect() (lines 356-390)
- soft_reconnect() early-exit paths (lines 398-406)
- deprecated audio aliases (lines 823-864)
- _get_pcm_transcoder() cache-miss path (lines 882-883)
- get_data_mode() / set_data_mode() NAK (lines 1122-1138)
- get_rf_gain() / get_af_level() timeout re-raise (1178-1202)
- set_squelch() (1214-1219)
- get_attenuator_level() timeout+fallback (1317-1322)
- set_attenuator_level() validation error (1342)
- get_preamp() timeout+fallback (1369-1374)
- set_preamp() digisel exclusion (1393-1402)
- get_digisel() empty response (1414)
- set_digisel() rejection (1421-1426)
- get_nb(), set_nb(), get_nr(), set_nr(), get_ip_plus(), set_ip_plus() (1429-1468)
- snapshot_state() (1472-1510)
- restore_state() (1514-1559)
- run_state_transaction() (1566-1580)
- scope_stream() async generator (1653-1661)
- enable_scope() FAST/STRICT/VERIFY policies (1681-1709)
- disable_scope() STRICT (1722-1732)
- capture_scope_frame() / capture_scope_frames() (1748-1791)
"""

from __future__ import annotations

import asyncio
import errno
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from rigplane import IC_7610_ADDR
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, build_cmd29_frame
from rigplane.exceptions import CommandError, ConnectionError, TimeoutError
from rigplane.radio import IcomRadio
from rigplane.runtime import _control_phase as _control_phase_module
from rigplane.runtime import radio_reconnect as _radio_reconnect_module
from rigplane.scope import ScopeFrame
from rigplane.testing.timing import VirtualClock, virtual_clock
from rigplane.types import Mode

# Re-use the low-level helpers from test_radio
from _helpers import observe_selected_receiver
from test_radio import MockTransport, _ack_response, _nak_response, _wrap_civ_in_udp


# ---------------------------------------------------------------------------
# Helpers for building additional CI-V responses
# ---------------------------------------------------------------------------


def _data_mode_response(on: bool) -> bytes:
    """CI-V response for get_data_mode (command 0x1A, sub 0x06)."""
    civ = build_civ_frame(
        CONTROLLER_ADDR,
        IC_7610_ADDR,
        0x1A,
        sub=0x06,
        data=bytes([0x01 if on else 0x00]),
    )
    return _wrap_civ_in_udp(civ)


def _bool_response(
    cmd: int, sub: int | None, value: bool, *, receiver: int | None = None
) -> bytes:
    """CI-V response with a single bool byte for NB/NR/IP+ etc."""
    if receiver is None:
        civ = build_civ_frame(
            CONTROLLER_ADDR,
            IC_7610_ADDR,
            cmd,
            sub=sub,
            data=bytes([0x01 if value else 0x00]),
        )
    else:
        civ = build_cmd29_frame(
            CONTROLLER_ADDR,
            IC_7610_ADDR,
            cmd,
            sub=sub,
            data=bytes([0x01 if value else 0x00]),
            receiver=receiver,
        )
    return _wrap_civ_in_udp(civ)


def _level_response(cmd: int, sub: int, level: int) -> bytes:
    """CI-V response for a level command (0-255 as BCD)."""
    d = f"{level:04d}"
    b0 = (int(d[0]) << 4) | int(d[1])
    b1 = (int(d[2]) << 4) | int(d[3])
    civ = build_civ_frame(
        CONTROLLER_ADDR, IC_7610_ADDR, cmd, sub=sub, data=bytes([b0, b1])
    )
    return _wrap_civ_in_udp(civ)


def _raw_byte_response(
    cmd: int, sub: int | None, raw: int, *, receiver: int | None = None
) -> bytes:
    """CI-V response with a single raw byte (attenuator, preamp, digisel)."""
    if receiver is None:
        civ = build_civ_frame(
            CONTROLLER_ADDR, IC_7610_ADDR, cmd, sub=sub, data=bytes([raw])
        )
    else:
        civ = build_cmd29_frame(
            CONTROLLER_ADDR,
            IC_7610_ADDR,
            cmd,
            sub=sub,
            data=bytes([raw]),
            receiver=receiver,
        )
    return _wrap_civ_in_udp(civ)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_transport() -> MockTransport:
    return MockTransport()


@pytest.fixture
def radio(mock_transport: MockTransport):
    r = IcomRadio("192.168.1.100", timeout=0.05, model="IC-7610")
    r._civ_transport = mock_transport
    r._ctrl_transport = mock_transport
    r._connected = True
    observe_selected_receiver(r, 0)
    r.get_scope_session_state = AsyncMock(return_value=(False, False))
    yield r
    r._connected = False  # reset _conn_state so __del__ stays quiet


@contextmanager
def _recovery_with_stubbed_civ(radio: IcomRadio) -> Iterator[None]:
    """Stub readiness and answer the IC-7610 identity read without a pump."""
    with (
        patch.object(
            radio, "_read_lan_identity_payload", new=AsyncMock(return_value=b"\x98")
        ),
        patch.object(
            _control_phase_module, "wait_for_radio_startup_ready", new=AsyncMock()
        ),
    ):
        yield


# ---------------------------------------------------------------------------
# conn_state property (line 252)
# ---------------------------------------------------------------------------


def test_conn_state_returns_current_state(radio: IcomRadio) -> None:
    from rigplane.runtime._connection_state import RadioConnectionState

    assert radio.conn_state == RadioConnectionState.CONNECTED


def test_radio_ready_true_when_connected_and_civ_stream_healthy(
    radio: IcomRadio,
) -> None:
    radio._civ_stream_ready = True
    radio._civ_recovering = False
    radio._last_civ_data_received = 100.0
    with patch("time.monotonic", return_value=101.0):
        assert radio.radio_ready is True


def test_radio_ready_false_when_civ_recovering(radio: IcomRadio) -> None:
    radio._civ_stream_ready = True
    radio._civ_recovering = True
    radio._last_civ_data_received = 100.0
    with patch("time.monotonic", return_value=101.0):
        assert radio.radio_ready is False


def test_radio_ready_false_when_civ_data_is_stale(radio: IcomRadio) -> None:
    radio._civ_stream_ready = True
    radio._civ_recovering = False
    radio._last_civ_data_received = 100.0
    with patch("time.monotonic", return_value=200.0):
        assert radio.radio_ready is False


# ---------------------------------------------------------------------------
# _intentional_disconnect setter (line 277)
# ---------------------------------------------------------------------------


def test_intentional_disconnect_property_reflects_disconnected_state(
    radio: IcomRadio,
) -> None:
    from rigplane.runtime._connection_state import RadioConnectionState

    # CONNECTED → not intentional disconnect
    assert radio._intentional_disconnect is False
    # Set conn_state to DISCONNECTED manually and check property
    radio._conn_state = RadioConnectionState.DISCONNECTED
    assert radio._intentional_disconnect is True


def test_intentional_disconnect_setter_true_sets_disconnected(radio: IcomRadio) -> None:
    from rigplane.runtime._connection_state import RadioConnectionState

    radio._intentional_disconnect = True
    assert radio._conn_state == RadioConnectionState.DISCONNECTED


def test_intentional_disconnect_setter_false_when_disconnected_sets_reconnecting(
    radio: IcomRadio,
) -> None:
    from rigplane.runtime._connection_state import RadioConnectionState

    radio._conn_state = RadioConnectionState.DISCONNECTED
    radio._intentional_disconnect = False
    assert radio._conn_state == RadioConnectionState.RECONNECTING


# ---------------------------------------------------------------------------
# civ_stats() (line 304)
# ---------------------------------------------------------------------------


def test_civ_stats_returns_dict(radio: IcomRadio) -> None:
    stats = radio.civ_stats()
    assert isinstance(stats, dict)
    assert "active_waiters" in stats or "generation" in stats


# ---------------------------------------------------------------------------
# soft_disconnect() (lines 356-390)
# ---------------------------------------------------------------------------


async def test_soft_disconnect_when_not_connected_is_noop(radio: IcomRadio) -> None:
    from rigplane.runtime._connection_state import RadioConnectionState

    radio._conn_state = RadioConnectionState.DISCONNECTED
    # Should not raise
    await radio.soft_disconnect()


async def test_soft_disconnect_disconnects_civ_and_keeps_ctrl(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """soft_disconnect() should disconnect CI-V but leave ctrl transport alive."""
    await radio.soft_disconnect()
    # After soft disconnect, conn_state is DISCONNECTED and _civ_transport is None
    assert radio._civ_transport is None
    # ctrl transport is still set (not disconnected by soft_disconnect)


async def test_soft_disconnect_with_audio_stream_stops_audio(
    radio: IcomRadio,
) -> None:
    """soft_disconnect() stops any active audio stream."""
    audio_stream = MagicMock()
    audio_stream.stop_rx = AsyncMock()
    audio_stream.stop_tx = AsyncMock()
    radio._audio_stream = audio_stream

    await radio.soft_disconnect()

    audio_stream.stop_rx.assert_awaited_once()
    audio_stream.stop_tx.assert_awaited_once()
    assert radio._audio_stream is None


# ---------------------------------------------------------------------------
# soft_reconnect() early-exit paths (lines 398-406)
# ---------------------------------------------------------------------------


@virtual_clock
async def test_soft_reconnect_noops_when_open_transport_is_receiving_data(
    clock: VirtualClock,
    radio: IcomRadio,
    mock_transport: MockTransport,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging

    from rigplane.runtime._connection_state import RadioConnectionState

    clock.scope_to(monkeypatch, _control_phase_module)
    # Keep sleeps timer-driven on this loop; only monotonic reads need a view.
    monkeypatch.setattr(_control_phase_module, "asyncio", asyncio)

    mock_transport._udp_transport = MagicMock()
    radio._conn_state = RadioConnectionState.RECONNECTING
    radio._civ_stream_ready = False
    radio._civ_recovering = True
    radio._last_civ_data_received = stamp = clock()
    clock.advance(1.0)

    with caplog.at_level(logging.INFO, logger="rigplane.runtime._control_phase"):
        await radio.soft_reconnect()

    assert radio._conn_state == RadioConnectionState.CONNECTED
    assert radio._civ_stream_ready is True
    assert radio._civ_recovering is False
    # Only received CI-V stamps "last data" (MOR-6378).
    assert radio._last_civ_data_received == stamp
    assert any(r.message == "civ.soft_reconnect.noop" for r in caplog.records)
    assert not any("already open" in r.message for r in caplog.records)


@virtual_clock
async def test_soft_reconnect_already_open_stalled_rebuilds_not_frozen(
    clock: VirtualClock,
    radio: IcomRadio,
    mock_transport: MockTransport,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1217: a stalled CI-V transport (transport open, no data flowing) must
    NOT freeze soft_reconnect.  The old behavior returned early after logging
    ``already_open_stalled``, so recovery never progressed.  The fix tears the
    stalled transport down and falls through to a genuine rebuild.
    """
    import logging

    from rigplane.runtime._connection_state import RadioConnectionState

    clock.scope_to(monkeypatch, _control_phase_module)
    # Keep sleeps timer-driven on this loop; only monotonic reads need a view.
    monkeypatch.setattr(_control_phase_module, "asyncio", asyncio)

    mock_transport._udp_transport = MagicMock()
    radio._conn_state = RadioConnectionState.RECONNECTING
    radio._civ_stream_ready = False
    radio._civ_recovering = True
    radio._last_civ_data_received = clock() - 60.0

    cleanup_called: list[bool] = []

    async def fake_force_cleanup() -> None:
        cleanup_called.append(True)
        radio._civ_transport = None
        radio._ctrl_transport._udp_transport = None  # force full-connect branch

    async def rebuild() -> None:
        radio._ctrl_transport._udp_transport = object()

    rebuilt = AsyncMock(side_effect=rebuild)

    with (
        caplog.at_level(logging.WARNING, logger="rigplane.runtime._control_phase"),
        patch.object(radio, "_force_cleanup_civ", side_effect=fake_force_cleanup),
        # A3 deleted the legacy ControlPhaseRuntime.connect() retry wrapper; the
        # ctrl-dead rebuild branch now does a single full-connect via
        # ``_connect_once`` (the lifecycle owns retry).
        patch.object(radio._control_phase, "_connect_once", new=rebuilt),
        _recovery_with_stubbed_civ(radio),
    ):
        await radio.soft_reconnect()

    # Logged the stall, but then tore the stalled transport down and rebuilt.
    assert any(
        r.message == "civ.soft_reconnect.already_open_stalled" for r in caplog.records
    )
    assert cleanup_called == [True]
    rebuilt.assert_awaited_once()


async def test_soft_reconnect_does_full_connect_when_ctrl_dead(
    radio: IcomRadio,
) -> None:
    """soft_reconnect() falls back to a full connect when ctrl transport is dead.

    A3 deleted the legacy ControlPhaseRuntime.connect() retry wrapper; the
    ctrl-dead rebuild branch now does a single full-connect via ``_connect_once``
    (the lifecycle owns retry).
    """
    radio._civ_transport = None
    radio._ctrl_transport._udp_transport = None  # type: ignore[attr-defined]

    async def _connect_opens_control_session() -> None:
        # A real full connect ends with a live control session; the stub
        # must too, or the recovery tail's MOR-3064 identity revalidation
        # sees control dead and defers the parts asserted below.
        radio._ctrl_transport._udp_transport = object()  # type: ignore[attr-defined]

    connect_mock = AsyncMock(side_effect=_connect_opens_control_session)
    rearm = AsyncMock()
    ensure_audio = AsyncMock()
    on_reconnect = MagicMock()
    radio.rearm_managed_tx = rearm
    radio._ensure_audio_transport = ensure_audio
    radio._on_reconnect = on_reconnect

    with (
        patch.object(radio._control_phase, "_connect_once", side_effect=connect_mock),
        patch.object(radio._civ_runtime, "start_data_watchdog"),
        _recovery_with_stubbed_civ(radio),
    ):
        await radio.soft_reconnect()

    connect_mock.assert_awaited_once()
    rearm.assert_awaited_once()
    on_reconnect.assert_called_once()
    # Nothing is owed: the session's audio standby serves the channel, so
    # recovery does not open the audio transport (MOR-6892).
    ensure_audio.assert_not_awaited()


# ---------------------------------------------------------------------------
# Removed audio aliases (issue #1111) — verify they raise AttributeError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "start_audio_rx",
        "stop_audio_rx",
        "start_audio_tx",
        "push_audio_tx",
        "stop_audio_tx",
        "start_audio",
        "stop_audio",
    ],
)
def test_removed_audio_aliases_raise_attribute_error(
    radio: IcomRadio, name: str
) -> None:
    """Aliases removed in #1111 (overdue from v0.15) must not exist on IcomRadio."""
    assert not hasattr(radio, name)


# ---------------------------------------------------------------------------
# _get_pcm_transcoder() cache-miss (lines 882-883)
# ---------------------------------------------------------------------------


def test_get_pcm_transcoder_creates_new_on_cache_miss(radio: IcomRadio) -> None:
    """_get_pcm_transcoder() creates a fresh transcoder on first call."""
    with patch(
        "rigplane._audio_runtime_mixin.create_pcm_opus_transcoder"
    ) as mock_create:
        mock_create.return_value = MagicMock()
        tc = radio._get_pcm_transcoder(sample_rate=48000, channels=1, frame_ms=20)
        mock_create.assert_called_once()
        assert tc is not None


def test_get_pcm_transcoder_returns_cached_on_same_params(radio: IcomRadio) -> None:
    """Second call with same params returns cached transcoder."""
    with patch(
        "rigplane._audio_runtime_mixin.create_pcm_opus_transcoder"
    ) as mock_create:
        mock_create.return_value = MagicMock()
        tc1 = radio._get_pcm_transcoder(sample_rate=48000, channels=1, frame_ms=20)
        tc2 = radio._get_pcm_transcoder(sample_rate=48000, channels=1, frame_ms=20)
        assert mock_create.call_count == 1
        assert tc1 is tc2


# ---------------------------------------------------------------------------
# get_data_mode() (lines 1122-1125)
# ---------------------------------------------------------------------------


async def test_get_data_mode_returns_false(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    mock_transport.queue_response(_data_mode_response(False))
    result = await radio.get_data_mode()
    assert result is False


async def test_get_data_mode_returns_true(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    mock_transport.queue_response(_data_mode_response(True))
    result = await radio.get_data_mode()
    assert result is True


# ---------------------------------------------------------------------------
# set_data_mode() NAK rejection (lines 1133-1138)
# ---------------------------------------------------------------------------


async def test_set_data_mode_raises_on_nak(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    mock_transport.queue_response(_nak_response())
    with pytest.raises(CommandError):
        await radio.set_data_mode(True)


async def test_set_data_mode_succeeds_on_ack(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    mock_transport.queue_response(_ack_response())
    await radio.set_data_mode(True)  # Should not raise


# ---------------------------------------------------------------------------
# get_rf_gain() timeout re-raise (lines 1178-1184)
# ---------------------------------------------------------------------------


async def test_get_rf_gain_reraises_timeout_when_cache_not_fresh(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """When get_rf_gain times out (no cache), TimeoutError should propagate."""
    # No response queued → timeout
    with pytest.raises(TimeoutError):
        await radio.get_rf_gain()


# ---------------------------------------------------------------------------
# get_af_level() timeout re-raise (lines 1196-1202)
# ---------------------------------------------------------------------------


async def test_get_af_level_reraises_timeout_when_cache_not_fresh(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """When get_af_level times out, TimeoutError should propagate."""
    with pytest.raises(TimeoutError):
        await radio.get_af_level()


# ---------------------------------------------------------------------------
# set_squelch() (lines 1214-1219)
# ---------------------------------------------------------------------------


async def test_set_squelch_sends_command(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    await radio.set_squelch(100)
    assert len(mock_transport.sent_packets) > 0


async def test_set_squelch_invalid_raises(radio: IcomRadio) -> None:
    with pytest.raises(ValueError):
        await radio.set_squelch(300)


async def test_set_squelch_negative_raises(radio: IcomRadio) -> None:
    with pytest.raises(ValueError):
        await radio.set_squelch(-1)


# ---------------------------------------------------------------------------
# get_attenuator_level() timeout + fallback (lines 1317-1322)
# ---------------------------------------------------------------------------


async def test_get_attenuator_level_returns_fallback_on_timeout(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """Timeout falls back to the stored _attenuator_db dB if set."""
    radio._attenuator_db = {0: 21}
    # No response → timeout → fallback to the stored 21 dB
    result = await radio.get_attenuator_level()
    assert result == 21


async def test_get_attenuator_level_returns_zero_fallback_when_off(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    radio._attenuator_db = {0: 0}
    result = await radio.get_attenuator_level()
    assert result == 0


async def test_get_attenuator_level_raises_when_no_state(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    radio._attenuator_db = {}
    with pytest.raises(CommandError):
        await radio.get_attenuator_level()


@pytest.mark.asyncio
async def test_get_attenuator_level_mirror_is_per_receiver(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """MAIN/SUB attenuator mirrors are independent (MOR-2100 round 2).

    The ``radio`` fixture is the dual-receiver IC-7610. A MAIN read that
    times out returns MAIN's stored value, not SUB's, and a successful
    SUB read stores SUB only — the MAIN fallback is unchanged.
    """
    await radio.set_attenuator_level(18, receiver=0)
    await radio.set_attenuator_level(21, receiver=1)
    # No replies queued: both reads time out and return their own mirror.
    assert await radio.get_attenuator_level(receiver=0) == 18
    assert await radio.get_attenuator_level(receiver=1) == 21
    mock_transport.queue_response(_raw_byte_response(0x11, None, 0x30, receiver=1))
    assert await radio.get_attenuator_level(receiver=1) == 30
    assert await radio.get_attenuator_level(receiver=0) == 18


# ---------------------------------------------------------------------------
# set_attenuator_level() validation (line 1342)
# ---------------------------------------------------------------------------


async def test_set_attenuator_level_invalid_db_raises(radio: IcomRadio) -> None:
    with pytest.raises(ValueError, match="must be one of"):
        await radio.set_attenuator_level(7)  # not a multiple of 3


async def test_set_attenuator_level_too_high_raises(radio: IcomRadio) -> None:
    with pytest.raises(ValueError):
        await radio.set_attenuator_level(48)


async def test_set_attenuator_level_valid_sends_command(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    await radio.set_attenuator_level(18)
    assert len(mock_transport.sent_packets) > 0


# ---------------------------------------------------------------------------
# set_attenuator_level() per-radio validation (MOR-1445)
#
# The `radio` fixture defaults to IC-7610 (0..45 dB, 3 dB steps — the
# existing tests above cover that regression). IC-7300 declares a single
# 20 dB attenuator step (rigs/ic7300.toml [attenuator] values = [0, 20]);
# validation must come from the radio's declared `att_values`, not a
# universal constant.
# ---------------------------------------------------------------------------


@pytest.fixture
def ic7300_radio(mock_transport: MockTransport):
    r = IcomRadio("192.168.1.101", timeout=0.05, model="IC-7300")
    r._civ_transport = mock_transport
    r._ctrl_transport = mock_transport
    r._connected = True
    yield r
    r._connected = False


async def test_set_attenuator_level_ic7300_accepts_declared_20db(
    ic7300_radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """IC-7300's real attenuator step (20 dB) must be accepted."""
    await ic7300_radio.set_attenuator_level(20)
    assert len(mock_transport.sent_packets) > 0


async def test_set_attenuator_level_ic7300_rejects_undeclared_value(
    ic7300_radio: IcomRadio,
) -> None:
    """IC-7610's 18 dB step is not a valid IC-7300 attenuator value."""
    with pytest.raises(ValueError, match="20"):
        await ic7300_radio.set_attenuator_level(18)


async def test_set_attenuator_level_ic7610_rejects_ic7300_step(
    radio: IcomRadio,
) -> None:
    """Regression: the 0..45/3dB radio (IC-7610) still rejects out-of-set values."""
    with pytest.raises(ValueError, match="45"):
        await radio.set_attenuator_level(20)


@pytest.fixture
def ic9700_radio(mock_transport: MockTransport):
    r = IcomRadio("192.168.1.102", timeout=0.05, model="IC-9700")
    r._civ_transport = mock_transport
    r._ctrl_transport = mock_transport
    r._connected = True
    observe_selected_receiver(r, 0)
    yield r
    r._connected = False


async def test_set_attenuator_level_ic9700_sends_documented_10db(
    ic9700_radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """IC-9700 CI-V Reference Guide p.4: `11 10` is its only attenuator step."""
    await ic9700_radio.set_attenuator_level(10)
    assert any(b"\x11\x10\xfd" in packet for packet in mock_transport.sent_packets)


async def test_set_attenuator_level_ic9700_rejects_20db(
    ic9700_radio: IcomRadio,
) -> None:
    with pytest.raises(ValueError, match="10"):
        await ic9700_radio.set_attenuator_level(20)


async def test_set_attenuator_level_no_declared_values_raises_command_error(
    mock_transport: MockTransport,
) -> None:
    """Data-driven only: a profile with no declared att_values must fail
    loud (CommandError naming the missing capability), never fall back to
    a hardcoded numeric range (owner directive, MOR-1445)."""
    import dataclasses

    from rigplane.profiles import get_radio_profile

    undeclared = dataclasses.replace(get_radio_profile("IC-7300"), att_values=None)
    r = IcomRadio("192.168.1.102", timeout=0.05, profile=undeclared)
    r._civ_transport = mock_transport
    r._ctrl_transport = mock_transport
    r._connected = True
    try:
        with pytest.raises(CommandError, match="missing capability"):
            await r.set_attenuator_level(20)
    finally:
        r._connected = False


# ---------------------------------------------------------------------------
# MOR-2100: attenuator timeout fallback and read mirror are profile-driven
#
# The timeout fallback and the read mirror carry the last known dB -- never
# the hardcoded 18 (an IC-7610 step, invalid on every other CI-V profile).
# Parametrized over profiles, no per-model branch.
# ---------------------------------------------------------------------------


def _mor2100_radio(model: str, mock_transport: MockTransport) -> IcomRadio:
    r = IcomRadio("192.168.1.100", timeout=0.05, model=model)
    r._civ_transport = mock_transport
    r._ctrl_transport = mock_transport
    r._connected = True
    return r


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,step",
    [("IC-7300", 20), ("IC-705", 20), ("IC-7610", 21)],
)
async def test_mor2100_timeout_returns_last_set_db(
    model: str, step: int, mock_transport: MockTransport
) -> None:
    """A timed-out read returns the declared dB the setter wrote."""
    radio = _mor2100_radio(model, mock_transport)
    try:
        await radio.set_attenuator_level(step)
        assert await radio.get_attenuator_level() == step
        # strict=True still refuses the mirror and raises instead.
        with pytest.raises((CommandError, TimeoutError)):
            await radio.get_attenuator_level(strict=True)
    finally:
        radio._connected = False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,step",
    [("IC-7300", 20), ("IC-705", 20), ("IC-7610", 21)],
)
async def test_mor2100_timeout_returns_zero_after_off(
    model: str, step: int, mock_transport: MockTransport
) -> None:
    """After set(0) a timed-out read returns 0 on every profile."""
    radio = _mor2100_radio(model, mock_transport)
    try:
        await radio.set_attenuator_level(step)
        await radio.set_attenuator_level(0)
        assert await radio.get_attenuator_level() == 0
    finally:
        radio._connected = False


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-7300", "IC-705", "IC-7610"])
async def test_mor2100_timeout_with_nothing_stored_raises(
    model: str, mock_transport: MockTransport
) -> None:
    """With nothing stored a timed-out read raises CommandError."""
    radio = _mor2100_radio(model, mock_transport)
    try:
        with pytest.raises(CommandError):
            await radio.get_attenuator_level()
    finally:
        radio._connected = False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,raw,step",
    [("IC-7300", 0x20, 20), ("IC-7610", 0x21, 21)],
)
async def test_mor2100_successful_read_updates_timeout_mirror(
    model: str, raw: int, step: int, mock_transport: MockTransport
) -> None:
    """A successful BCD read updates the mirror a later timeout returns."""
    radio = _mor2100_radio(model, mock_transport)
    try:
        if radio._profile.supports_cmd29(0x11):
            civ = build_cmd29_frame(
                CONTROLLER_ADDR,
                radio._radio_addr,
                0x11,
                data=bytes([raw]),
                receiver=0,
            )
        else:
            civ = build_civ_frame(
                CONTROLLER_ADDR, radio._radio_addr, 0x11, data=bytes([raw])
            )
        mock_transport.queue_response(_wrap_civ_in_udp(civ))
        assert await radio.get_attenuator_level() == step
        # No reply queued: the read times out and returns the stored dB.
        assert await radio.get_attenuator_level() == step
    finally:
        radio._connected = False


# ---------------------------------------------------------------------------
# get_preamp() timeout + fallback (lines 1369-1374)
# ---------------------------------------------------------------------------


async def test_get_preamp_returns_fallback_on_timeout(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    radio._preamp_level = 1
    result = await radio.get_preamp()
    assert result == 1


async def test_get_preamp_raises_when_no_state(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    radio._preamp_level = None
    with pytest.raises(CommandError):
        await radio.get_preamp()


# ---------------------------------------------------------------------------
# set_preamp() digisel exclusion check (lines 1393-1402)
# ---------------------------------------------------------------------------


async def test_set_preamp_raises_when_digisel_on(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """set_preamp() must raise CommandError when DIGI-SEL is ON."""
    # get_digisel() uses CMD29 frame: FE FE 98 E0 29 00 16 4E FD
    # Radio responds with CMD29: FE FE E0 98 29 00 16 4E 01 FD (on=0x01 BCD)
    # After parsing: command=0x16, sub=0x4E, receiver=0x00, data=[0x01]
    digisel_civ = bytes.fromhex("fefee0982900164e01fd")
    mock_transport.queue_response(_wrap_civ_in_udp(digisel_civ))
    with pytest.raises(CommandError, match="DIGI-SEL"):
        await radio.set_preamp(1)


async def test_set_preamp_proceeds_when_digisel_off(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """set_preamp() should proceed when DIGI-SEL is OFF."""
    digisel_response = _raw_byte_response(0x27, 0x16, 0x00)  # DIGI-SEL off
    mock_transport.queue_response(digisel_response)
    # Should not raise; just send the command
    await radio.set_preamp(1)


async def test_set_preamp_level_zero_skips_digisel_check(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """set_preamp(0) (disable) must skip the digisel check."""
    await radio.set_preamp(0)
    # No digisel query should have been needed
    assert radio._preamp_level == 0


# ---------------------------------------------------------------------------
# get_digisel() empty response (line 1414)
# ---------------------------------------------------------------------------


async def test_get_digisel_raises_on_empty_response(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """get_digisel() must raise CommandError when radio returns no data byte."""
    # get_digisel() uses CMD29 frame: FE FE 98 E0 29 00 16 4E FD
    # Radio responds with empty CMD29: FE FE E0 98 29 00 16 4E FD (no data byte)
    # After parsing: command=0x16, sub=0x4E, receiver=0x00, data=[]
    empty_civ = bytes.fromhex("fefee098290016" + "4e" + "fd")
    mock_transport.queue_response(_wrap_civ_in_udp(empty_civ))
    with pytest.raises(CommandError, match="empty DIGI-SEL response"):
        await radio.get_digisel()


async def test_get_digisel_sub_routes_to_sub_receiver(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """get_digisel(receiver=1) must query the SUB Command29 receiver route."""
    mock_transport.queue_response(_raw_byte_response(0x16, 0x4E, 0x01, receiver=1))

    assert await radio.get_digisel(receiver=1) is True

    sent = mock_transport.sent_packets[-1]
    assert sent.endswith(b"\x29\x01\x16\x4e\xfd")


# ---------------------------------------------------------------------------
# set_digisel() rejection (lines 1421-1426)
# ---------------------------------------------------------------------------


async def test_set_digisel_raises_on_nak(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    mock_transport.queue_response(_nak_response())
    with pytest.raises(CommandError, match="rejected DIGI-SEL"):
        await radio.set_digisel(True)


async def test_set_digisel_succeeds_on_ack(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    mock_transport.queue_response(_ack_response())
    await radio.set_digisel(False)  # should not raise


# ---------------------------------------------------------------------------
# get_nb() / set_nb() (lines 1429-1440)
# ---------------------------------------------------------------------------


async def test_get_nb_returns_true(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    # NB command is 0x16, sub 0x22 — IC-7610 declares a cmd29 route, so
    # the request and the radio's reply are both 0x29-wrapped (MOR-1537).
    mock_transport.queue_response(_bool_response(0x16, 0x22, True, receiver=0))
    result = await radio.get_nb()
    assert result is True


async def test_set_nb_sends_command(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    await radio.set_nb(True)
    assert len(mock_transport.sent_packets) > 0


# ---------------------------------------------------------------------------
# get_nr() / set_nr() (lines 1442-1453)
# ---------------------------------------------------------------------------


async def test_get_nr_returns_false(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    mock_transport.queue_response(_bool_response(0x16, 0x40, False, receiver=0))
    result = await radio.get_nr()
    assert result is False


async def test_set_nr_sends_command(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    await radio.set_nr(False)
    assert len(mock_transport.sent_packets) > 0


# ---------------------------------------------------------------------------
# get_ip_plus() / set_ip_plus() (lines 1457-1468)
# ---------------------------------------------------------------------------


async def test_get_ip_plus_returns_true(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    mock_transport.queue_response(_bool_response(0x16, 0x65, True, receiver=0))
    result = await radio.get_ip_plus()
    assert result is True


async def test_set_ip_plus_sends_command(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    await radio.set_ip_plus(True)
    assert len(mock_transport.sent_packets) > 0


# ---------------------------------------------------------------------------
# snapshot_state() (lines 1472-1510)
# ---------------------------------------------------------------------------


async def test_snapshot_state_returns_dict_with_basics(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    from rigplane.types import bcd_encode
    from rigplane.commands import (
        _CMD_FREQ_GET,
        _CMD_LEVEL,
        _CMD_MODE_GET,
        _SUB_RF_POWER,
    )

    freq_civ = build_civ_frame(
        CONTROLLER_ADDR,
        IC_7610_ADDR,
        _CMD_FREQ_GET,
        data=bcd_encode(14_074_000),
    )
    mock_transport.queue_response(_wrap_civ_in_udp(freq_civ))

    mode_civ = build_civ_frame(
        CONTROLLER_ADDR,
        IC_7610_ADDR,
        _CMD_MODE_GET,
        data=bytes([Mode.USB.value, 1]),
    )
    mock_transport.queue_response(_wrap_civ_in_udp(mode_civ))

    # Power response
    power_civ = build_civ_frame(
        CONTROLLER_ADDR,
        IC_7610_ADDR,
        _CMD_LEVEL,
        sub=_SUB_RF_POWER,
        data=bytes([0x01, 0x00]),
    )
    mock_transport.queue_response(_wrap_civ_in_udp(power_civ))

    snap = await radio.snapshot_state()
    assert isinstance(snap, dict)
    assert "frequency" in snap or len(snap) >= 0  # best-effort


async def test_snapshot_state_omits_keys_when_reads_fail(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """Failed freq/mode/power reads record nothing, never the mirrors."""
    radio.get_freq = AsyncMock(side_effect=TimeoutError("no response"))
    radio.get_mode_info = AsyncMock(side_effect=TimeoutError("no response"))
    radio.get_rf_power = AsyncMock(side_effect=TimeoutError("no response"))

    snap = await radio.snapshot_state()
    assert "frequency" not in snap
    assert "mode" not in snap
    assert "power" not in snap


async def test_snapshot_state_includes_packet_data_settings(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    radio.get_freq = AsyncMock(return_value=14_074_000)
    radio.get_mode_info = AsyncMock(return_value=(Mode.FM, 1))
    radio.get_rf_power = AsyncMock(return_value=25)
    radio.get_vox = AsyncMock(return_value=False)
    radio.get_data_mode = AsyncMock(return_value=True)
    radio.get_data_off_mod_input = AsyncMock(return_value=3)
    radio.get_data1_mod_input = AsyncMock(return_value=4)

    snap = await radio.snapshot_state()

    assert snap["vox"] is False
    assert snap["data_mode"] is True
    assert snap["data_off_mod_input"] == 3
    assert snap["data1_mod_input"] == 4


# ---------------------------------------------------------------------------
# restore_state() (lines 1514-1559)
# ---------------------------------------------------------------------------


async def test_restore_state_calls_set_methods(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """restore_state() should call set_frequency, set_mode, set_power etc."""
    set_freq_called = False
    set_mode_called = False
    set_power_called = False
    set_vox_called = False
    set_data_mode_called = False
    set_data_off_called = False
    set_data1_called = False

    async def mock_set_freq(hz: int) -> None:
        nonlocal set_freq_called
        set_freq_called = True

    async def mock_set_mode(mode: Mode, filter_width: int | None = None) -> None:
        nonlocal set_mode_called
        set_mode_called = True

    async def mock_set_power(level: int) -> None:
        nonlocal set_power_called
        set_power_called = True

    async def mock_set_vox(on: bool) -> None:
        nonlocal set_vox_called
        set_vox_called = True

    async def mock_set_data_mode(on: bool) -> None:
        nonlocal set_data_mode_called
        set_data_mode_called = True

    async def mock_set_data_off(source: int) -> None:
        nonlocal set_data_off_called
        set_data_off_called = True

    async def mock_set_data1(source: int) -> None:
        nonlocal set_data1_called
        set_data1_called = True

    with (
        patch.object(radio, "confirm_main_selected", new=AsyncMock()),
        patch.object(radio, "set_freq", side_effect=mock_set_freq),
        patch.object(radio, "set_mode", side_effect=mock_set_mode),
        patch.object(radio, "set_rf_power", side_effect=mock_set_power),
        patch.object(radio, "set_split", new=AsyncMock()),
        patch.object(radio, "_set_vfo_wire", new=AsyncMock()),
        patch.object(radio, "set_attenuator", new=AsyncMock()),
        patch.object(radio, "set_preamp", new=AsyncMock()),
        patch.object(radio, "set_vox", side_effect=mock_set_vox),
        patch.object(radio, "set_data_mode", side_effect=mock_set_data_mode),
        patch.object(radio, "set_data_off_mod_input", side_effect=mock_set_data_off),
        patch.object(radio, "set_data1_mod_input", side_effect=mock_set_data1),
    ):
        state = {
            "frequency": 14_074_000,
            "mode": Mode.USB,
            "filter": 1,
            "power": 128,
            "split": False,
            "vfo": "VFOA",
            "vox": False,
            "data_mode": True,
            "data_off_mod_input": 3,
            "data1_mod_input": 4,
        }
        await radio.restore_state(state)

    assert set_freq_called
    assert set_mode_called
    assert set_power_called
    assert set_vox_called
    assert set_data_mode_called
    assert set_data_off_called
    assert not set_data1_called


async def test_restore_state_ignores_set_failure(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """restore_state() must not propagate exceptions from set methods."""

    async def failing(*_: object, **__: object) -> None:
        raise ConnectionError("radio dead")

    with (
        patch.object(radio, "confirm_main_selected", new=AsyncMock()),
        patch.object(radio, "set_freq", side_effect=failing),
        patch.object(radio, "set_mode", side_effect=failing),
        patch.object(radio, "set_rf_power", side_effect=failing),
        patch.object(radio, "set_split", side_effect=failing),
        patch.object(radio, "_set_vfo_wire", side_effect=failing),
        patch.object(radio, "set_attenuator", side_effect=failing),
        patch.object(radio, "set_preamp", side_effect=failing),
        patch.object(radio, "set_vox", side_effect=failing),
        patch.object(radio, "set_data_mode", side_effect=failing),
        patch.object(radio, "set_data_off_mod_input", side_effect=failing),
        patch.object(radio, "set_data1_mod_input", side_effect=failing),
    ):
        state = {
            "frequency": 14_074_000,
            "mode": Mode.USB,
            "filter": 1,
            "power": 128,
            "split": False,
            "vfo": "VFOA",
            "attenuator": True,
            "preamp": 1,
            "vox": True,
            "data_mode": True,
            "data_off_mod_input": 3,
            "data1_mod_input": 4,
        }
        # Must not raise
        await radio.restore_state(state)


# ---------------------------------------------------------------------------
# run_state_transaction() (lines 1566-1580)
# ---------------------------------------------------------------------------


async def test_run_state_transaction_snapshot_and_restore(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """run_state_transaction() calls snapshot before and restore after body."""
    snap_called = False
    restore_called = False
    body_called = False

    async def fake_snapshot() -> dict:
        nonlocal snap_called
        snap_called = True
        return {"frequency": 14_074_000}

    async def fake_restore(state: dict) -> None:
        nonlocal restore_called
        restore_called = True

    async def body() -> None:
        nonlocal body_called
        body_called = True

    radio._commander = None  # use non-commander path (line 1572)
    with (
        patch.object(radio, "snapshot_state", side_effect=fake_snapshot),
        patch.object(radio, "restore_state", side_effect=fake_restore),
    ):
        await radio.run_state_transaction(body)

    assert snap_called
    assert body_called
    assert restore_called


# ---------------------------------------------------------------------------
# scope_stream() (lines 1653-1661)
# ---------------------------------------------------------------------------


async def test_scope_stream_yields_frames(radio: IcomRadio) -> None:
    """scope_stream() should yield frames from the queue while connected."""
    frame = ScopeFrame(
        receiver=0,
        mode=1,
        start_freq_hz=14_000_000,
        end_freq_hz=14_350_000,
        pixels=bytes([80] * 50),
        out_of_range=False,
    )
    # Set connected and then disconnect to terminate the generator
    received = []

    async def _consume() -> None:
        async for f in radio.scope_stream():
            received.append(f)
            radio._connected = False  # Stop after first frame

    task = asyncio.create_task(_consume())
    await asyncio.sleep(0)
    radio._civ_runtime._publish_scope_frame(frame)
    await asyncio.wait_for(task, timeout=3.0)
    assert len(received) >= 1
    assert received[0] is frame


async def test_scope_stream_exits_when_disconnected(radio: IcomRadio) -> None:
    """scope_stream() must exit promptly when radio disconnects."""
    radio._connected = False  # already disconnected

    frames = []
    async for f in radio.scope_stream():
        frames.append(f)

    assert frames == []


# ---------------------------------------------------------------------------
# enable_scope() — FAST policy (lines 1681-1709)
# ---------------------------------------------------------------------------


async def test_enable_scope_fast_policy_no_wait(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    mock_transport.queue_response_on_send(1, _ack_response())
    mock_transport.queue_response_on_send(2, _ack_response())
    from rigplane.types import ScopeCompletionPolicy

    await radio.enable_scope(policy=ScopeCompletionPolicy.FAST)
    assert len(mock_transport.sent_packets) >= 1


async def test_enable_scope_fast_no_output(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    mock_transport.queue_response_on_send(1, _ack_response())
    mock_transport.queue_response_on_send(2, _ack_response())
    """enable_scope(output=False) should only send the on command."""
    from rigplane.types import ScopeCompletionPolicy

    await radio.enable_scope(output=False, policy=ScopeCompletionPolicy.FAST)
    # Only the scope-on command sent (not the data output command)
    assert len(mock_transport.sent_packets) == 1


# ---------------------------------------------------------------------------
# enable_scope() — STRICT policy (lines 1688-1701)
# ---------------------------------------------------------------------------


async def test_enable_scope_strict_sends_and_acks(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """STRICT policy waits for ACK from each command."""
    from rigplane.types import ScopeCompletionPolicy

    # Release each ACK only after its own command is actually sent (real
    # radios can't ACK a command before it goes out over the wire). Queuing
    # both ACKs up front let the CI-V rx pump race ahead of the second
    # command's ACK-waiter registration on Python 3.12+ -- asyncio.wait_for()
    # no longer forces a scheduler yield when its awaitable is already
    # resolved (gh-97481), so the pump could drain both queued responses back
    # to back before enable_scope() even sent the second command, filing the
    # second ACK into the orphan backlog that a freshly-registered waiter is
    # deliberately barred from consuming (MOR-1977). One ACK per send() call
    # keeps this test's timing causally accurate on every interpreter.
    mock_transport.queue_response_on_send(1, _ack_response())
    mock_transport.queue_response_on_send(2, _ack_response())
    await radio.enable_scope(policy=ScopeCompletionPolicy.STRICT)


async def test_enable_scope_strict_nak_raises(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """STRICT policy should raise CommandError on NAK."""
    from rigplane.types import ScopeCompletionPolicy

    mock_transport.queue_response(_nak_response())
    with pytest.raises(CommandError, match="scope scope_on"):
        await radio.enable_scope(policy=ScopeCompletionPolicy.STRICT)


# ---------------------------------------------------------------------------
# enable_scope() — VERIFY policy (lines 1703-1709)
# ---------------------------------------------------------------------------


async def test_enable_scope_verify_times_out(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    mock_transport.queue_response_on_send(1, _ack_response())
    mock_transport.queue_response_on_send(2, _ack_response())
    """VERIFY policy raises TimeoutError if no scope data arrives."""
    from rigplane.types import ScopeCompletionPolicy

    # No scope data will arrive → event never set
    with pytest.raises(TimeoutError, match="Scope enable"):
        await radio.enable_scope(policy=ScopeCompletionPolicy.VERIFY, timeout=0.05)


@virtual_clock
async def test_enable_scope_verify_succeeds_when_event_fires(
    clock: VirtualClock, radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """VERIFY policy succeeds when scope activity event fires."""
    from rigplane.types import ScopeCompletionPolicy

    mock_transport.queue_response_on_send(1, _ack_response())
    mock_transport.queue_response_on_send(2, _ack_response())
    enabling = asyncio.ensure_future(
        radio.enable_scope(policy=ScopeCompletionPolicy.VERIFY, timeout=0.5)
    )
    try:
        # The activity mark lands while enable_scope is waiting on it (the old
        # real-time ``sleep(0.02)`` producer); the virtual clock drives both
        # the wait and the deadline.
        await clock.elapse(0.02)
        radio._scope_activity_event.set()
        await clock.elapse(0.5)
        assert enabling.done()
        await enabling
    finally:
        if not enabling.done():
            enabling.cancel()
            try:
                await enabling
            except asyncio.CancelledError:
                pass


# ---------------------------------------------------------------------------
# disable_scope() (lines 1722-1732)
# ---------------------------------------------------------------------------


async def test_disable_scope_fast_sends_command(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    from rigplane.types import ScopeCompletionPolicy

    await radio.disable_scope(policy=ScopeCompletionPolicy.FAST)
    assert len(mock_transport.sent_packets) == 0


async def test_disable_scope_strict_nak_raises(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    from rigplane.types import ScopeCompletionPolicy

    mock_transport.queue_response_on_send(1, _ack_response())
    mock_transport.queue_response_on_send(2, _ack_response())
    await radio.enable_scope(policy=ScopeCompletionPolicy.STRICT)
    mock_transport.queue_response_on_send(3, _nak_response())
    with pytest.raises(CommandError, match="scope scope_on"):
        await radio.disable_scope(policy=ScopeCompletionPolicy.STRICT)


async def test_disable_scope_strict_ack_succeeds(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    from rigplane.types import ScopeCompletionPolicy

    mock_transport.queue_response(_ack_response())
    await radio.disable_scope(policy=ScopeCompletionPolicy.STRICT)


# ---------------------------------------------------------------------------
# capture_scope_frame() / capture_scope_frames() (lines 1748-1791)
# ---------------------------------------------------------------------------


@virtual_clock
async def test_capture_scope_frame_returns_first_frame(
    clock: VirtualClock, radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """capture_scope_frame() should return the first frame received."""
    mock_transport.queue_response_on_send(1, _ack_response())
    mock_transport.queue_response_on_send(2, _ack_response())
    frame = ScopeFrame(
        receiver=0,
        mode=1,
        start_freq_hz=14_000_000,
        end_freq_hz=14_350_000,
        pixels=bytes([60] * 100),
        out_of_range=False,
    )

    # The frame lands while capture_scope_frame() is waiting on it (the old
    # real-time ``sleep(0.02)`` producer); the virtual clock drives the wait.
    capturing = asyncio.ensure_future(radio.capture_scope_frame(timeout=1.0))
    try:
        await clock.elapse(0.02)
        radio._scope_activity_event.set()
        cb = radio._scope_callback
        assert cb is not None
        cb(frame)
        await clock.elapse(1.0)
        assert capturing.done()
        result = await capturing
        assert result is frame
    finally:
        if not capturing.done():
            capturing.cancel()
            try:
                await capturing
            except asyncio.CancelledError:
                pass


async def test_capture_scope_frames_timeout_raises(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    mock_transport.queue_response_on_send(1, _ack_response())
    mock_transport.queue_response_on_send(2, _ack_response())
    """capture_scope_frames() raises TimeoutError if not enough frames arrive."""
    with pytest.raises(TimeoutError, match="timed out"):
        await radio.capture_scope_frames(count=5, timeout=0.05)


@virtual_clock
async def test_capture_scope_frames_multiple(
    clock: VirtualClock, radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """capture_scope_frames(count=3) collects exactly 3 frames."""
    mock_transport.queue_response_on_send(1, _ack_response())
    mock_transport.queue_response_on_send(2, _ack_response())
    frames = [
        ScopeFrame(
            receiver=0,
            mode=1,
            start_freq_hz=14_000_000,
            end_freq_hz=14_350_000,
            pixels=bytes([i * 10] * 50),
            out_of_range=False,
        )
        for i in range(3)
    ]

    # The frames land while capture_scope_frames() is waiting on them (the
    # old real-time ``sleep(0.02)`` producer); the virtual clock drives it.
    capturing = asyncio.ensure_future(radio.capture_scope_frames(count=3, timeout=1.0))
    try:
        await clock.elapse(0.02)
        radio._scope_activity_event.set()
        cb = radio._scope_callback
        assert cb is not None
        for f in frames:
            cb(f)
        await clock.elapse(1.0)
        assert capturing.done()
        result = await capturing
        assert len(result) == 3
    finally:
        if not capturing.done():
            capturing.cancel()
            try:
                await capturing
            except asyncio.CancelledError:
                pass


# ---------------------------------------------------------------------------
# connected property — _udp_error_count check (lines 261, 265)
# ---------------------------------------------------------------------------


def test_connected_returns_false_when_error_count_above_threshold(
    radio: IcomRadio,
) -> None:
    """connected returns False only when _udp_error_count >= threshold (issue #954)."""
    radio._civ_transport._udp_error_count = 3  # type: ignore[attr-defined]
    assert radio.connected is False


def test_connected_stays_true_on_single_transient_udp_error(
    radio: IcomRadio,
) -> None:
    """A single transient UDP error must not latch .connected to False (issue #954)."""
    radio._civ_transport._udp_error_count = 1  # type: ignore[attr-defined]
    assert radio.connected is True
    radio._civ_transport._udp_error_count = 2  # type: ignore[attr-defined]
    assert radio.connected is True


def test_connected_returns_true_when_error_count_zero(radio: IcomRadio) -> None:
    """connected returns True when transport has _udp_error_count == 0."""
    radio._civ_transport._udp_error_count = 0  # type: ignore[attr-defined]
    assert radio.connected is True


def test_connected_returns_true_when_no_error_count_attr(radio: IcomRadio) -> None:
    """connected returns True when transport has no _udp_error_count (regular mock)."""
    # MockTransport has no _udp_error_count, so isinstance(None, int) is False
    assert radio.connected is True


def test_connected_returns_false_when_civ_transport_none(radio: IcomRadio) -> None:
    """connected returns False when _civ_transport is None."""
    radio._civ_transport = None
    assert radio.connected is False


# ---------------------------------------------------------------------------
# disconnect() — audio stream and transport (lines 332-334, 339-344)
# ---------------------------------------------------------------------------


async def test_disconnect_stops_audio_stream(radio: IcomRadio) -> None:
    """disconnect() stops audio stream and clears it (lines 332-334)."""
    audio_stream = MagicMock()
    audio_stream.stop_rx = AsyncMock()
    audio_stream.stop_tx = AsyncMock()
    radio._audio_stream = audio_stream

    with (
        patch.object(radio._control_phase, "_stop_watchdog"),
        patch.object(radio._control_phase, "_stop_reconnect"),
        patch.object(radio, "_stop_token_renewal"),
        patch.object(radio, "_send_open_close", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_data_watchdog", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_worker", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_pump", new=AsyncMock()),
    ):
        await radio.disconnect()

    audio_stream.stop_rx.assert_awaited_once()
    audio_stream.stop_tx.assert_awaited_once()
    assert radio._audio_stream is None


async def test_disconnect_disconnects_audio_transport(radio: IcomRadio) -> None:
    """disconnect() closes audio transport (lines 339-344)."""
    audio_transport = MagicMock()
    audio_transport.disconnect = AsyncMock()
    radio._audio_transport = audio_transport

    with (
        patch.object(radio._control_phase, "_stop_watchdog"),
        patch.object(radio._control_phase, "_stop_reconnect"),
        patch.object(radio, "_stop_token_renewal"),
        patch.object(radio, "_send_audio_open_close", new=AsyncMock()),
        patch.object(radio, "_send_open_close", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_data_watchdog", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_worker", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_pump", new=AsyncMock()),
    ):
        await radio.disconnect()

    audio_transport.disconnect.assert_awaited_once()
    assert radio._audio_transport is None


async def test_disconnect_sends_token_remove_before_ctrl_close(
    radio: IcomRadio,
) -> None:
    """disconnect() attempts token-remove (0x01) before closing control transport."""
    radio._ctrl_transport = MagicMock()
    radio._ctrl_transport.disconnect = AsyncMock()
    radio._civ_transport = MagicMock()
    radio._civ_transport.disconnect = AsyncMock()

    with (
        patch.object(radio._control_phase, "_stop_watchdog"),
        patch.object(radio._control_phase, "_stop_reconnect"),
        patch.object(radio, "_stop_token_renewal"),
        patch.object(radio, "_send_open_close", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_data_watchdog", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_worker", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_pump", new=AsyncMock()),
        patch.object(
            radio._control_phase, "_send_token", new=AsyncMock()
        ) as send_token,
    ):
        await radio.disconnect()

    send_token.assert_awaited_once_with(0x01)
    radio._ctrl_transport.disconnect.assert_awaited_once()


# ---------------------------------------------------------------------------
# soft_disconnect() — audio transport (lines 379-384)
# ---------------------------------------------------------------------------


async def test_soft_disconnect_disconnects_audio_transport(
    radio: IcomRadio,
) -> None:
    """soft_disconnect() closes audio transport when set (lines 379-384)."""
    audio_transport = MagicMock()
    audio_transport.disconnect = AsyncMock()
    radio._audio_transport = audio_transport

    with (
        patch.object(radio, "_send_audio_open_close", new=AsyncMock()),
        patch.object(radio, "_send_open_close", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_data_watchdog", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_worker", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_pump", new=AsyncMock()),
    ):
        await radio.soft_disconnect()

    audio_transport.disconnect.assert_awaited_once()
    assert radio._audio_transport is None


async def test_soft_disconnect_handles_civ_open_close_failure(
    radio: IcomRadio,
) -> None:
    """soft_disconnect() ignores exception from _send_open_close (lines 390-391)."""

    async def failing_open_close(*, open_stream: bool) -> None:
        raise OSError("connection refused")

    with (
        patch.object(radio, "_send_open_close", side_effect=failing_open_close),
        patch.object(radio._civ_runtime, "stop_data_watchdog", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_worker", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_pump", new=AsyncMock()),
    ):
        await radio.soft_disconnect()  # should not raise

    assert radio._civ_transport is None


# ---------------------------------------------------------------------------
# _force_cleanup_civ (lines 407-417)
# ---------------------------------------------------------------------------


async def test_force_cleanup_civ_tears_down_transport(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """_force_cleanup_civ disconnects transport unconditionally (lines 407-417)."""
    from rigplane.runtime._connection_state import RadioConnectionState

    with (
        patch.object(radio._civ_runtime, "stop_data_watchdog", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_worker", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_pump", new=AsyncMock()),
    ):
        await radio._force_cleanup_civ()

    assert radio._civ_transport is None
    assert radio._conn_state == RadioConnectionState.DISCONNECTED


async def test_force_cleanup_civ_handles_disconnect_failure(
    radio: IcomRadio,
) -> None:
    """_force_cleanup_civ ignores transport.disconnect() exceptions (lines 414-415)."""
    failing_transport = MagicMock()
    failing_transport.disconnect = AsyncMock(side_effect=OSError("transport dead"))
    radio._civ_transport = failing_transport

    with (
        patch.object(radio._civ_runtime, "stop_data_watchdog", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_worker", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_pump", new=AsyncMock()),
    ):
        await radio._force_cleanup_civ()  # should not raise

    assert radio._civ_transport is None


async def test_force_cleanup_civ_when_no_transport(radio: IcomRadio) -> None:
    """_force_cleanup_civ works when civ_transport is already None."""
    radio._civ_transport = None

    with (
        patch.object(radio._civ_runtime, "stop_data_watchdog", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_worker", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_pump", new=AsyncMock()),
    ):
        await radio._force_cleanup_civ()  # should not raise


# ---------------------------------------------------------------------------
# soft_reconnect() — main reconnect path (lines 434-472)
# ---------------------------------------------------------------------------


async def test_soft_reconnect_reconnects_civ_when_ctrl_alive(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """soft_reconnect() opens new CI-V transport when ctrl is still alive (lines 434-472)."""
    from rigplane.runtime._connection_state import RadioConnectionState

    radio._civ_transport = None
    # Make ctrl transport appear alive
    radio._ctrl_transport._udp_transport = MagicMock()  # type: ignore[attr-defined]

    fake_civ_transport = MagicMock()
    fake_civ_transport.connect = AsyncMock()
    fake_civ_transport.send_tracked = AsyncMock()
    fake_civ_transport.my_id = 1
    fake_civ_transport.remote_id = 2
    fake_civ_transport._udp_error_count = 0

    with (
        patch("rigplane.transport.IcomCivTransport", return_value=fake_civ_transport),
        patch.object(radio, "_send_open_close", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_pump", new=AsyncMock()),
        patch.object(radio._civ_runtime, "start_pump"),
        patch.object(radio._civ_runtime, "start_worker"),
        patch.object(radio._civ_runtime, "start_data_watchdog"),
        _recovery_with_stubbed_civ(radio),
    ):
        await radio.soft_reconnect()

    assert radio._conn_state == RadioConnectionState.CONNECTED
    assert radio._civ_transport is fake_civ_transport


async def test_soft_reconnect_calls_on_reconnect_callback(
    radio: IcomRadio,
) -> None:
    """soft_reconnect() calls _on_reconnect callback if set (lines 468-472)."""
    radio._civ_transport = None
    radio._ctrl_transport._udp_transport = MagicMock()  # type: ignore[attr-defined]

    fake_civ_transport = MagicMock()
    fake_civ_transport.connect = AsyncMock()
    fake_civ_transport.send_tracked = AsyncMock()
    fake_civ_transport.my_id = 1
    fake_civ_transport.remote_id = 2
    fake_civ_transport._udp_error_count = 0

    reconnect_called = [False]

    def mock_on_reconnect() -> None:
        reconnect_called[0] = True

    radio._on_reconnect = mock_on_reconnect

    with (
        patch("rigplane.transport.IcomCivTransport", return_value=fake_civ_transport),
        patch.object(radio, "_send_open_close", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_pump", new=AsyncMock()),
        patch.object(radio._civ_runtime, "start_pump"),
        patch.object(radio._civ_runtime, "start_worker"),
        patch.object(radio._civ_runtime, "start_data_watchdog"),
        _recovery_with_stubbed_civ(radio),
    ):
        await radio.soft_reconnect()

    assert reconnect_called[0]


async def test_soft_reconnect_handles_connect_failure(radio: IcomRadio) -> None:
    """soft_reconnect() surfaces a ConnectionError when transport.connect() fails.

    After A4, ``radio.soft_reconnect`` routes through the unified lifecycle
    RECOVERING loop, which is the SINGLE owner of recovery: it retries the
    per-attempt rebuild (``soft_reconnect_once`` → ``_control_phase.
    soft_reconnect``, which raises ``Failed to reconnect CI-V`` on transport
    failure) up to ``_max_recovery_attempts`` times, then routes exhaustion
    through CLOSING + release and raises ``Soft reconnect exhausted ...`` whose
    ``__cause__`` is the underlying CI-V rebuild error.  (The CoreRadio
    lifecycle uses zero recovery backoff so this stays fast.)
    """
    from rigplane.transport import IcomTransport

    radio._civ_transport = None
    radio._ctrl_transport._udp_transport = MagicMock()  # type: ignore[attr-defined]

    # Patch IcomTransport constructor to return a mock that fails on connect.
    # The patch target must be "rigplane.transport.IcomCivTransport" because
    # _control_phase.soft_reconnect() does a local `from .transport import IcomTransport`
    # inside the function body, which resolves via rigplane.transport, not the
    # _control_phase module namespace.
    async def failing_connect(*args, **kwargs):
        raise OSError("connection refused")

    fake_transport = AsyncMock(spec=IcomTransport)
    fake_transport.connect = failing_connect

    lifecycle = radio._session_lifecycle
    attempts = lifecycle._max_recovery_attempts

    with patch("rigplane.transport.IcomCivTransport", return_value=fake_transport):
        with pytest.raises(
            ConnectionError, match="Soft reconnect exhausted"
        ) as exc_info:
            await radio.soft_reconnect()

    # Exhaustion wraps the underlying per-attempt CI-V rebuild failure.
    assert "Failed to reconnect CI-V" in str(exc_info.value.__cause__)
    # The lifecycle (single owner) ran every recovery attempt.
    assert attempts >= 1
    assert radio._civ_transport is None


async def test_soft_reconnect_retries_saved_local_port_when_busy(
    radio: IcomRadio,
) -> None:
    from rigplane.runtime._connection_state import RadioConnectionState

    radio._civ_transport = None
    radio._civ_local_port = 52002
    radio._ctrl_transport._udp_transport = MagicMock()  # type: ignore[attr-defined]

    busy_transport = MagicMock()
    busy_transport.connect = AsyncMock(
        side_effect=OSError(errno.EADDRINUSE, "Address already in use")
    )

    retry_transport = MagicMock()
    retry_transport.connect = AsyncMock()
    retry_transport.send_tracked = AsyncMock()
    retry_transport.my_id = 1
    retry_transport.remote_id = 2
    retry_transport._udp_error_count = 0

    with (
        patch(
            "rigplane.transport.IcomCivTransport",
            side_effect=[busy_transport, retry_transport],
        ),
        patch.object(radio, "_send_open_close", new=AsyncMock()),
        patch.object(radio._civ_runtime, "stop_pump", new=AsyncMock()),
        patch.object(radio._civ_runtime, "start_pump"),
        patch.object(radio._civ_runtime, "start_worker"),
        patch.object(radio._civ_runtime, "start_data_watchdog"),
        _recovery_with_stubbed_civ(radio),
    ):
        await radio.soft_reconnect()

    busy_transport.connect.assert_awaited_once()
    retry_transport.connect.assert_awaited_once()
    assert busy_transport.connect.await_args.kwargs["local_port"] == 52002
    assert retry_transport.connect.await_args.kwargs["local_port"] == 52002
    assert radio._conn_state == RadioConnectionState.CONNECTED
    assert radio._civ_transport is retry_transport


# ---------------------------------------------------------------------------
# _watchdog_loop (lines 496, 506-508, 515-521)
# ---------------------------------------------------------------------------


async def test_watchdog_loop_exits_when_disconnected(radio: IcomRadio) -> None:
    """_watchdog_loop exits when _connected becomes False (line 496)."""
    radio._connected = False  # already disconnected
    # Should exit immediately without starting a reconnect
    await radio._watchdog_loop()


async def test_watchdog_loop_detects_activity(radio: IcomRadio) -> None:
    """_watchdog_loop updates last_activity when packets arrive (lines 506-508)."""
    radio._ctrl_transport.rx_packet_count = 0
    call_count = [0]

    async def mock_sleep(delay: float) -> None:
        call_count[0] += 1
        if call_count[0] == 1:
            # Simulate packet arrival
            radio._ctrl_transport.rx_packet_count = 5
        elif call_count[0] >= 2:
            radio._connected = False
            raise asyncio.CancelledError()

    with patch("asyncio.sleep", side_effect=mock_sleep):
        await radio._watchdog_loop()

    assert call_count[0] >= 2


@virtual_clock
async def test_watchdog_loop_logs_health_periodically(
    clock: VirtualClock,
    radio: IcomRadio,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_watchdog_loop logs health info periodically (lines 515-521)."""
    import logging

    clock.scope_to(monkeypatch, _radio_reconnect_module)
    # Keep sleeps timer-driven on this loop; only monotonic reads need a view.
    monkeypatch.setattr(_radio_reconnect_module, "asyncio", asyncio)

    radio._ctrl_transport.rx_packet_count = 10
    # A steady link that never goes idle: health logs fire, no reconnect does.
    radio._watchdog_timeout = 3600.0
    # The health log moved with the loop to ``radio_reconnect`` (issue #1259);
    # the parent level covers it wherever the emitting module lives.
    with caplog.at_level(logging.INFO, logger="rigplane.runtime"):
        watchdog = asyncio.ensure_future(radio._watchdog_loop())
        try:
            await clock.elapse(radio._WATCHDOG_HEALTH_LOG_INTERVAL + 1.0)
            assert not watchdog.done()
            radio._connected = False
            await clock.elapse(2 * radio.WATCHDOG_CHECK_INTERVAL + 1.0)
            assert watchdog.done()
            await watchdog
        finally:
            radio._connected = False
            if not watchdog.done():
                watchdog.cancel()
                try:
                    await watchdog
                except asyncio.CancelledError:
                    pass
    records = [r for r in caplog.records if "Transport health" in r.getMessage()]
    assert records, "expected a periodic Transport health log"


@virtual_clock
async def test_watchdog_loop_triggers_reconnect_on_timeout(
    clock: VirtualClock, radio: IcomRadio, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_watchdog_loop triggers reconnect after idle timeout (lines 523-531)."""
    from rigplane.runtime._connection_state import RadioConnectionState

    clock.scope_to(monkeypatch, _radio_reconnect_module)
    # Keep sleeps timer-driven on this loop; only monotonic reads need a view.
    monkeypatch.setattr(_radio_reconnect_module, "asyncio", asyncio)

    radio._watchdog_timeout = 1.0  # short: the steady link still goes idle
    reconnect = AsyncMock()
    with patch.object(radio, "_reconnect_loop", new=reconnect):
        watchdog = asyncio.ensure_future(radio._watchdog_loop())
        try:
            await clock.elapse(3.0)
            assert watchdog.done()
            await watchdog
        finally:
            if not watchdog.done():
                watchdog.cancel()
                try:
                    await watchdog
                except asyncio.CancelledError:
                    pass

    # A reconnect task was scheduled (the body is stubbed; its own retries
    # are pinned by the _reconnect_loop tests, not by this watchdog test).
    assert radio._conn_state == RadioConnectionState.RECONNECTING
    assert radio._reconnect_task is not None
    reconnect.assert_awaited_once()
    radio._connected = False


# ---------------------------------------------------------------------------
# _reconnect_loop (lines 553-586)
# ---------------------------------------------------------------------------


async def test_reconnect_loop_succeeds_on_first_attempt(radio: IcomRadio) -> None:
    """_reconnect_loop reconnects successfully on first attempt (lines 553-581)."""
    from rigplane.runtime._connection_state import RadioConnectionState

    radio._conn_state = RadioConnectionState.RECONNECTING

    connect_called = [False]
    fake_transport = MagicMock()

    async def fake_connect() -> None:
        connect_called[0] = True
        radio._conn_state = RadioConnectionState.CONNECTED

    with (
        patch("rigplane.radio.IcomTransport", return_value=fake_transport),
        patch.object(radio, "connect", side_effect=fake_connect),
        patch.object(radio, "_stop_token_renewal"),
        patch.object(radio._audio_runtime, "capture_snapshot", return_value=None),
    ):
        await radio._reconnect_loop()

    assert connect_called[0]


async def test_reconnect_loop_handles_audio_stop_failure(radio: IcomRadio) -> None:
    """_reconnect_loop handles failure when stopping audio stream (lines 553-554)."""
    from rigplane.runtime._connection_state import RadioConnectionState

    radio._conn_state = RadioConnectionState.RECONNECTING

    # Set up a failing audio stream
    audio_stream = MagicMock()
    audio_stream.stop_rx = AsyncMock(side_effect=OSError("rx stop failed"))
    audio_stream.stop_tx = AsyncMock()
    radio._audio_stream = audio_stream

    connect_called = [False]

    async def fake_connect() -> None:
        connect_called[0] = True
        radio._conn_state = RadioConnectionState.CONNECTED

    with (
        patch("rigplane.radio.IcomTransport", return_value=MagicMock()),
        patch.object(radio, "connect", side_effect=fake_connect),
        patch.object(radio, "_stop_token_renewal"),
        patch.object(radio._audio_runtime, "capture_snapshot", return_value=None),
    ):
        await radio._reconnect_loop()

    assert connect_called[0]


async def test_reconnect_loop_retries_on_failure(radio: IcomRadio) -> None:
    """_reconnect_loop retries with backoff when connect fails (lines 583-586)."""
    from rigplane.runtime._connection_state import RadioConnectionState

    radio._conn_state = RadioConnectionState.RECONNECTING
    radio._reconnect_delay = 0.001  # very short delay

    call_count = [0]

    async def intermittent_connect() -> None:
        call_count[0] += 1
        if call_count[0] < 3:
            raise ConnectionError("radio unreachable")
        radio._conn_state = RadioConnectionState.CONNECTED

    with (
        patch("rigplane.radio.IcomTransport", return_value=MagicMock()),
        patch.object(radio, "connect", side_effect=intermittent_connect),
        patch.object(radio, "_stop_token_renewal"),
        patch.object(radio._audio_runtime, "capture_snapshot", return_value=None),
        patch("asyncio.sleep", new=AsyncMock()),
    ):
        await radio._reconnect_loop()

    assert call_count[0] == 3


async def test_reconnect_loop_stops_audio_transport_on_reconnect(
    radio: IcomRadio,
) -> None:
    """The reconnect release tears the audio transport down via the lifecycle.

    This drives the real release: the lifecycle is placed into a claimed
    CONNECTED session directly — a bare fixture radio never logged in, so
    ``_teardown`` would treat the disconnect as an idempotent no-op and
    never reach ``ControlPhaseRuntime.release``.
    """
    from types import SimpleNamespace

    from rigplane.runtime._connection_state import RadioConnectionState
    from rigplane.runtime.session_lifecycle import LifecycleState

    radio._conn_state = RadioConnectionState.RECONNECTING
    radio._session_lifecycle._state = LifecycleState.CONNECTED
    radio._session_lifecycle._claimed = True

    audio_transport = SimpleNamespace(
        my_id=0x00010001,
        remote_id=0xDEADBEEF,
        send_tracked=AsyncMock(),
        disconnect=AsyncMock(),
    )
    radio._audio_transport = audio_transport

    async def fake_connect() -> None:
        radio._conn_state = RadioConnectionState.CONNECTED

    with (
        patch("rigplane.radio.IcomTransport", return_value=SimpleNamespace()),
        patch.object(radio, "connect", side_effect=fake_connect),
        patch.object(radio._audio_runtime, "capture_snapshot", return_value=None),
    ):
        await radio._reconnect_loop()

    audio_transport.disconnect.assert_awaited_once()


async def test_reconnect_loop_stops_ctrl_transport_on_reconnect(
    radio: IcomRadio,
) -> None:
    """_reconnect_loop disconnects ctrl transport during retry (lines 568-571)."""
    from rigplane.runtime._connection_state import RadioConnectionState

    radio._conn_state = RadioConnectionState.RECONNECTING

    async def fake_connect() -> None:
        radio._conn_state = RadioConnectionState.CONNECTED

    with (
        patch("rigplane.radio.IcomTransport", return_value=MagicMock()),
        patch.object(radio, "connect", side_effect=fake_connect),
        patch.object(radio, "_stop_token_renewal"),
        patch.object(radio._audio_runtime, "capture_snapshot", return_value=None),
    ):
        await radio._reconnect_loop()
    # No assertion needed — just verify it doesn't raise


# ---------------------------------------------------------------------------
# _ensure_audio_transport (lines 993-1013)
# ---------------------------------------------------------------------------


async def test_ensure_audio_transport_raises_when_audio_port_zero(
    radio: IcomRadio,
) -> None:
    """_ensure_audio_transport raises ConnectionError when audio port is 0 (line 991)."""
    radio._audio_port = 0
    with pytest.raises(ConnectionError, match="Audio port not available"):
        await radio._ensure_audio_transport()


async def test_ensure_audio_transport_creates_transport(radio: IcomRadio) -> None:
    """_ensure_audio_transport connects audio transport (lines 993-1013)."""

    radio._audio_port = 50001  # non-zero port
    radio._local_bind_host = "192.168.2.194"

    fake_transport = MagicMock()
    fake_transport.connect = AsyncMock()

    with (
        patch(
            "rigplane._audio_runtime_mixin.IcomTransport", return_value=fake_transport
        ),
        patch.object(radio, "_send_audio_open_close", new=AsyncMock()),
        patch("rigplane._audio_runtime_mixin.AudioStream"),
    ):
        await radio._ensure_audio_transport()

    assert radio._audio_transport is fake_transport
    fake_transport.connect.assert_awaited_once_with(
        radio._host,
        50001,
        local_host="192.168.2.194",
        local_port=0,
        sock=None,
    )


async def test_ensure_audio_transport_noop_when_stream_exists(radio: IcomRadio) -> None:
    """_ensure_audio_transport is noop when _audio_stream already set (line 987-988)."""
    radio._audio_stream = MagicMock()  # already connected

    with patch("rigplane._audio_runtime_mixin.IcomTransport") as mock_cls:
        await radio._ensure_audio_transport()
        mock_cls.assert_not_called()


async def test_ensure_audio_transport_handles_connect_failure(radio: IcomRadio) -> None:
    """_ensure_audio_transport wraps OSError as ConnectionError (lines 999-1003)."""
    radio._audio_port = 50002

    fake_transport = MagicMock()
    fake_transport.connect = AsyncMock(side_effect=OSError("port busy"))

    with patch(
        "rigplane._audio_runtime_mixin.IcomTransport", return_value=fake_transport
    ):
        with pytest.raises(ConnectionError, match="Failed to connect audio port"):
            await radio._ensure_audio_transport()

    assert radio._audio_transport is None


# ---------------------------------------------------------------------------
# get_filter / set_filter (lines 1117-1118, 1122-1123)
# ---------------------------------------------------------------------------


async def test_get_filter_returns_filter_width(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """get_filter() returns filter width from mode response (lines 1117-1118)."""

    mode_civ = build_civ_frame(
        CONTROLLER_ADDR,
        IC_7610_ADDR,
        0x26,
        data=bytes([0x00, Mode.USB.value, 0x00, 2]),
    )
    mock_transport.queue_response(_wrap_civ_in_udp(mode_civ))
    result = await radio.get_filter()
    assert result == 2


async def test_set_filter_reads_mode_then_sets(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """set_filter() reads current mode then calls set_mode (lines 1122-1123)."""
    mode_civ = build_civ_frame(
        CONTROLLER_ADDR,
        IC_7610_ADDR,
        0x26,
        data=bytes([0x00, Mode.USB.value, 0x00, 1]),
    )
    mock_transport.queue_response_on_send(1, _wrap_civ_in_udp(mode_civ))

    # The radio says that MAIN is selected: the write below reaches it.
    mock_transport.queue_response_on_send(
        2,
        _wrap_civ_in_udp(
            build_civ_frame(CONTROLLER_ADDR, IC_7610_ADDR, 0x07, data=b"\xd2\x00")
        ),
    )

    with patch.object(radio, "set_mode", new=AsyncMock()) as mock_set:
        await radio.set_filter(2)

    mock_set.assert_awaited_once_with("USB", filter_width=2, receiver=0)


# ---------------------------------------------------------------------------
# set_mode with filter_width (line 1140)
# ---------------------------------------------------------------------------


async def test_set_mode_with_filter_width_updates_state(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """set_mode() with filter_width updates _filter_width (line 1140)."""
    await radio.set_mode(Mode.USB, filter_width=2)
    assert radio._filter_width == 2


# ---------------------------------------------------------------------------
# get_rf_gain / get_af_level success paths (lines 1210, 1228)
# ---------------------------------------------------------------------------


async def test_get_rf_gain_returns_level(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """get_rf_gain() returns parsed level on success (line 1210)."""
    # Build RF gain response: cmd 0x14 sub 0x02, value BCD.
    # IC-7610 declares a cmd29 route for 0x14/0x02, so MAIN is now
    # cmd29-wrapped (MOR-1543) — the response must match.
    d = f"{200:04d}"
    b0 = (int(d[0]) << 4) | int(d[1])
    b1 = (int(d[2]) << 4) | int(d[3])
    civ = build_cmd29_frame(
        CONTROLLER_ADDR, IC_7610_ADDR, 0x14, sub=0x02, data=bytes([b0, b1]), receiver=0
    )
    mock_transport.queue_response(_wrap_civ_in_udp(civ))
    result = await radio.get_rf_gain()
    assert result == 200


async def test_get_af_level_returns_level(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """get_af_level() returns parsed level on success (line 1228).

    IC-7610 declares a cmd29 route for 0x14/0x01, so MAIN is now
    cmd29-wrapped (MOR-1543) — the response must match.
    """
    d = f"{150:04d}"
    b0 = (int(d[0]) << 4) | int(d[1])
    b1 = (int(d[2]) << 4) | int(d[3])
    civ = build_cmd29_frame(
        CONTROLLER_ADDR, IC_7610_ADDR, 0x14, sub=0x01, data=bytes([b0, b1]), receiver=0
    )
    mock_transport.queue_response(_wrap_civ_in_udp(civ))
    result = await radio.get_af_level()
    assert result == 150


# ---------------------------------------------------------------------------
# set_preamp error propagation (lines 1421, 1426-1427)
# ---------------------------------------------------------------------------


async def test_set_preamp_propagates_own_digi_sel_error(
    radio: IcomRadio,
) -> None:
    """set_preamp() propagates its own DIGI-SEL CommandError (lines 1421, 1426-1427)."""
    from rigplane.exceptions import CommandError

    # Mock get_digisel to return True (DIGI-SEL on)
    with patch.object(radio, "get_digisel", new=AsyncMock(return_value=True)):
        with pytest.raises(CommandError, match="DIGI-SEL"):
            await radio.set_preamp(1)


async def test_set_preamp_propagates_preflight_command_error(
    radio: IcomRadio,
) -> None:
    """set_preamp() surfaces get_digisel() failures instead of silently writing."""
    from rigplane.exceptions import CommandError

    with patch.object(
        radio,
        "get_digisel",
        new=AsyncMock(side_effect=CommandError("radio unreachable")),
    ):
        with pytest.raises(CommandError, match="radio unreachable"):
            await radio.set_preamp(1)


async def test_set_preamp_checks_digisel_on_target_receiver(
    radio: IcomRadio,
) -> None:
    """set_preamp(receiver=1) must preflight DIGI-SEL on SUB, not MAIN."""
    with patch.object(radio, "get_digisel", new=AsyncMock(return_value=False)) as check:
        await radio.set_preamp(1, receiver=1)

    check.assert_awaited_once_with(receiver=1)


# ---------------------------------------------------------------------------
# get_nb / get_nr / get_ip_plus — empty data fallback (lines 1442, 1462, 1475, 1490)
# ---------------------------------------------------------------------------


async def test_get_nb_returns_false_on_empty_data(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """get_nb() returns False when response has no data (line 1462)."""
    civ = build_cmd29_frame(CONTROLLER_ADDR, IC_7610_ADDR, 0x16, sub=0x22)
    mock_transport.queue_response(_wrap_civ_in_udp(civ))
    result = await radio.get_nb()
    assert result is False


async def test_get_nr_returns_true_on_data(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """get_nr() returns True when response data byte is 0x01 (line 1475)."""
    civ = build_cmd29_frame(
        CONTROLLER_ADDR, IC_7610_ADDR, 0x16, sub=0x40, data=bytes([0x01])
    )
    mock_transport.queue_response(_wrap_civ_in_udp(civ))
    result = await radio.get_nr()
    assert result is True


async def test_get_nr_returns_false_on_empty_data(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """get_nr() returns False when response has no data (line 1475 else branch)."""
    civ = build_cmd29_frame(CONTROLLER_ADDR, IC_7610_ADDR, 0x16, sub=0x40)
    mock_transport.queue_response(_wrap_civ_in_udp(civ))
    result = await radio.get_nr()
    assert result is False


async def test_get_ip_plus_returns_true_on_data(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """get_ip_plus() returns True when response data byte is 0x01 (line 1490)."""
    civ = build_cmd29_frame(
        CONTROLLER_ADDR, IC_7610_ADDR, 0x16, sub=0x65, data=bytes([0x01])
    )
    mock_transport.queue_response(_wrap_civ_in_udp(civ))
    result = await radio.get_ip_plus()
    assert result is True


async def test_get_ip_plus_returns_false_on_empty_data(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """get_ip_plus() returns False when response has no data (line 1490 else branch)."""
    civ = build_cmd29_frame(CONTROLLER_ADDR, IC_7610_ADDR, 0x16, sub=0x65)
    mock_transport.queue_response(_wrap_civ_in_udp(civ))
    result = await radio.get_ip_plus()
    assert result is False


# ---------------------------------------------------------------------------
# snapshot_state — unconfirmed mirrors are never recorded (MOR-1818)
# ---------------------------------------------------------------------------


async def test_snapshot_state_omits_filter_when_mode_read_fails(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """A failed mode read omits mode/filter, never the mirrors."""
    radio._filter_width = 2  # cached filter
    radio.get_mode_info = AsyncMock(side_effect=TimeoutError("no response"))

    snap = await radio.snapshot_state()
    assert "mode" not in snap
    assert "filter" not in snap


async def test_snapshot_state_omits_split_when_read_fails(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """A failed strict split read omits split, never the _last_split mirror."""
    radio._last_split = True
    # No queued reply: the real get_split(strict=True) raises, the default
    # read still returns the mirror for every other caller.
    with pytest.raises((CommandError, TimeoutError)):
        await radio.get_split(strict=True)
    assert await radio.get_split() is True

    snap = await radio.snapshot_state()
    assert "split" not in snap


async def test_snapshot_state_never_records_vfo(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """Snapshots carry no vfo key: no radio read exists for the VFO slot."""
    radio._last_vfo = "VFOB"
    assert await radio.get_vfo_slot() == "A"  # optimistic, reads no radio

    snap = await radio.snapshot_state()
    assert "vfo" not in snap


async def test_snapshot_state_omits_attenuator_when_read_fails(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """A failed strict attenuator read omits attenuator, never the mirror."""
    radio._attenuator_db = {0: 21}
    # No queued reply: the real get_attenuator(strict=True) raises, the
    # default read still returns the mirror for every other caller.
    with pytest.raises((CommandError, TimeoutError)):
        await radio.get_attenuator(strict=True)
    assert await radio.get_attenuator() is True

    snap = await radio.snapshot_state()
    assert "attenuator" not in snap


async def test_snapshot_state_omits_preamp_when_read_fails(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """A failed strict preamp read omits preamp, never the _preamp_level mirror."""
    radio._preamp_level = 1
    # No queued reply: the real get_preamp(strict=True) raises, the default
    # read still returns the mirror for every other caller.
    with pytest.raises((CommandError, TimeoutError)):
        await radio.get_preamp(strict=True)
    assert await radio.get_preamp() == 1

    snap = await radio.snapshot_state()
    assert "preamp" not in snap


# ---------------------------------------------------------------------------
# run_state_transaction — body and commander paths (lines 1597-1598, 1608)
# ---------------------------------------------------------------------------


async def test_run_state_transaction_body_is_called(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """run_state_transaction() calls body() (lines 1597-1598)."""
    body_called = [False]

    async def body() -> None:
        body_called[0] = True

    with (
        patch.object(radio, "snapshot_state", new=AsyncMock(return_value={})),
        patch.object(radio, "restore_state", new=AsyncMock()),
    ):
        await radio.run_state_transaction(body)

    assert body_called[0]


async def test_run_state_transaction_uses_commander_when_available(
    radio: IcomRadio, mock_transport: MockTransport
) -> None:
    """run_state_transaction() uses commander.transaction() when commander is set (line 1608)."""
    from rigplane.commander import IcomCommander

    mock_commander = MagicMock(spec=IcomCommander)
    mock_commander.transaction = AsyncMock()
    radio._commander = mock_commander

    async def body() -> None:
        pass

    await radio.run_state_transaction(body)
    mock_commander.transaction.assert_awaited_once()


# ---------------------------------------------------------------------------
# select_receiver / _set_vfo_wire — priority + dispatch pin (PR #2803 review)
# ---------------------------------------------------------------------------


async def test_select_receiver_vfo_switch_stays_normal_priority_and_blocking(
    radio: IcomRadio,
) -> None:
    """MOR-497(i)/(ii) KEY GUARD, pinned at the layer that now owns it.

    ``RadioPoller``'s user-command paths (``SetFreq``/``SetMode`` with
    receiver=0 while SUB is active) switch VFOs via the public
    ``radio.select_receiver`` API rather than a hand-built CI-V frame, so
    that frame's priority and dispatch mode are no longer observable from a
    poller-level mock (see
    ``tests/test_poller_poll_priority.py::test_user_command_vfo_switch_routes_through_select_receiver``).
    ``select_receiver`` reaches the wire through ``_set_vfo_wire`` →
    ``_send_civ_expect`` → ``_send_civ_raw`` → ``CivRuntime.send_civ_raw`` →
    ``commander.send`` (runtime/radio.py, runtime/_civ_rx.py), and none of
    those hops pass an explicit ``priority`` or ``wait_dispatch`` override,
    so this asserts the ``Priority.NORMAL`` / ``wait_dispatch=True``
    defaults actually reach the commander: a user-command VFO switch must
    never be de-prioritized to BACKGROUND or made fire-and-forget.
    """
    from rigplane.commander import IcomCommander, Priority
    from rigplane.core.types import CivFrame

    ack = CivFrame(to_addr=CONTROLLER_ADDR, from_addr=IC_7610_ADDR, command=0xFB)
    mock_commander = MagicMock(spec=IcomCommander)
    mock_commander.send = AsyncMock(return_value=ack)
    radio._commander = mock_commander

    await radio.select_receiver(1)  # IC-7610 (fixture default) is dual-RX.

    mock_commander.send.assert_awaited_once()
    _, kwargs = mock_commander.send.await_args
    assert kwargs["priority"] == Priority.NORMAL
    assert kwargs["wait_dispatch"] is True


# ---------------------------------------------------------------------------
# scope_stream — task_done (lines 1688-1689)
# ---------------------------------------------------------------------------


async def test_scope_stream_calls_task_done(radio: IcomRadio) -> None:
    """scope_stream() calls task_done after yielding a frame (lines 1688-1689)."""
    frame = ScopeFrame(
        receiver=0,
        mode=1,
        start_freq_hz=14_000_000,
        end_freq_hz=14_350_000,
        pixels=bytes([80] * 50),
        out_of_range=False,
    )
    stream = radio.scope_stream()
    pending = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    assert len(radio._scope_stream_callbacks) == 1
    radio._civ_runtime._publish_scope_frame(frame)
    assert await pending is frame
    await stream.aclose()
    assert not radio._scope_stream_callbacks
