"""Tests for IcomRadio high-level API."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from typing import ClassVar

import pytest

from rigplane.core.transport import IcomCivTransport
from rigplane import IC_7610_ADDR
from rigplane.backends.icom7610.drivers import serial_session as serial
from rigplane.commands import (
    _CMD_ACK,
    _CMD_FREQ_GET,
    _CMD_MODE_GET,
    _CMD_LEVEL,
    _CMD_METER,
    _CMD_PTT,
    _SUB_ALC_METER,
    _SUB_POWER_METER,
    _SUB_PTT,
    _SUB_RF_POWER,
    _SUB_S_METER,
    _SUB_SWR_METER,
    CONTROLLER_ADDR,
    build_civ_frame,
    build_cmd29_frame,
    parse_civ_frame,
)
from rigplane.commander import Priority
from rigplane.exceptions import (
    CommandError,
    CommandRejectedError,
    ConnectionError,
    ReceiverNotSelectedError,
    TimeoutError,
)
from rigplane.core import tx_safety as tx
from rigplane.core.civ import (
    CivEvent,
    CivEventType,
    CivRequestTracker,
    read_identity_from_frame,
)
from rigplane.radio import IcomRadio
from rigplane.runtime import _civ_rx
from rigplane.types import (
    AgcMode,
    AudioCodec,
    AudioPeakFilter,
    BreakInMode,
    CivFrame,
    FilterShape,
    Mode,
    SsbTxBandwidth,
    bcd_encode,
)

from _helpers import ack_response as _ack_response
from _helpers import freq_response as _freq_response
from _helpers import mode_response as _mode_response
from _helpers import observe_selected_receiver
from _helpers import wrap_civ_in_udp as _wrap_civ_in_udp
from rigplane.testing.timing import VirtualClock, await_until
from rigplane_testkit.leaked_radio_guard import fake_connected

# MOR-1884: this suite drives ``RadioPoller._execute`` directly to exercise
# dispatch bodies; the interlock seat now lives at its head, so the RF
# premise is stated once here (see the fixture docstring in conftest.py).
pytestmark = pytest.mark.usefixtures("observed_rx_dispatch_premise")

# ---------------------------------------------------------------------------
# Helpers — build fake radio responses as UDP packets wrapping CI-V frames
# ---------------------------------------------------------------------------


def _meter_response(sub: int, value: int) -> bytes:
    """Build a CI-V meter response wrapped in UDP."""
    # BCD encode the value (0-255 as 4-digit BCD in 2 bytes)
    d = f"{value:04d}"
    b0 = (int(d[0]) << 4) | int(d[1])
    b1 = (int(d[2]) << 4) | int(d[3])
    civ = build_civ_frame(
        CONTROLLER_ADDR, IC_7610_ADDR, _CMD_METER, sub=sub, data=bytes([b0, b1])
    )
    return _wrap_civ_in_udp(civ)


def _nak_response() -> bytes:
    """Build a CI-V NAK wrapped in UDP."""
    civ = build_civ_frame(CONTROLLER_ADDR, IC_7610_ADDR, 0xFA)
    return _wrap_civ_in_udp(civ)


def _power_response(level: int) -> bytes:
    """Build a CI-V power level response wrapped in UDP."""
    d = f"{level:04d}"
    b0 = (int(d[0]) << 4) | int(d[1])
    b1 = (int(d[2]) << 4) | int(d[3])
    civ = build_civ_frame(
        CONTROLLER_ADDR,
        IC_7610_ADDR,
        _CMD_LEVEL,
        sub=_SUB_RF_POWER,
        data=bytes([b0, b1]),
    )
    return _wrap_civ_in_udp(civ)


def _ptt_response(on: bool, *, seq: int = 1) -> bytes:
    """Build a CI-V PTT status response wrapped in UDP."""
    civ = build_civ_frame(
        CONTROLLER_ADDR,
        IC_7610_ADDR,
        _CMD_PTT,
        sub=_SUB_PTT,
        data=bytes([0x01 if on else 0x00]),
    )
    return _wrap_civ_in_udp(civ, seq=seq)


async def _route_ptt(
    radio: IcomRadio,
    data: bytes,
    *,
    to_addr: int = CONTROLLER_ADDR,
    from_addr: int = IC_7610_ADDR,
) -> None:
    await radio._civ_runtime._route_civ_frame(
        CivFrame(to_addr, from_addr, 0x1C, sub=0x00, data=data),
        generation=radio._civ_epoch,
    )


def _bcd_bytes(value: int, digits: int = 4) -> bytes:
    """Build packed BCD bytes for small CI-V register payloads."""
    text = f"{value:0{digits}d}"
    if len(text) % 2 != 0:
        text = f"0{text}"
    return bytes(
        (int(text[index]) << 4) | int(text[index + 1])
        for index in range(0, len(text), 2)
    )


def _level_response(sub: int, value: int, *, receiver: int | None = None) -> bytes:
    """Build a CI-V level response, optionally cmd29-wrapped."""
    if receiver is None:
        civ = build_civ_frame(
            CONTROLLER_ADDR,
            IC_7610_ADDR,
            _CMD_LEVEL,
            sub=sub,
            data=_bcd_bytes(value),
        )
    else:
        civ = build_cmd29_frame(
            CONTROLLER_ADDR,
            IC_7610_ADDR,
            _CMD_LEVEL,
            sub=sub,
            data=_bcd_bytes(value),
            receiver=receiver,
        )
    return _wrap_civ_in_udp(civ)


def _ctl_mem_response(
    sub: int,
    payload: bytes,
    *,
    prefix: bytes = b"",
    receiver: int | None = None,
) -> bytes:
    """Build a CI-V 0x1A response, optionally cmd29-wrapped."""
    if receiver is None:
        civ = build_civ_frame(
            CONTROLLER_ADDR,
            IC_7610_ADDR,
            0x1A,
            sub=sub,
            data=prefix + payload,
        )
    else:
        civ = build_cmd29_frame(
            CONTROLLER_ADDR,
            IC_7610_ADDR,
            0x1A,
            sub=sub,
            data=prefix + payload,
            receiver=receiver,
        )
    return _wrap_civ_in_udp(civ)


def _function_response(
    sub: int,
    payload: bytes,
    *,
    receiver: int | None = None,
) -> bytes:
    """Build a CI-V 0x16 response, optionally cmd29-wrapped."""
    if receiver is None:
        civ = build_civ_frame(
            CONTROLLER_ADDR,
            IC_7610_ADDR,
            0x16,
            sub=sub,
            data=payload,
        )
    else:
        civ = build_cmd29_frame(
            CONTROLLER_ADDR,
            IC_7610_ADDR,
            0x16,
            sub=sub,
            data=payload,
            receiver=receiver,
        )
    return _wrap_civ_in_udp(civ)


def _meter_status_response(
    sub: int,
    value: int,
    *,
    receiver: int | None = None,
) -> bytes:
    """Build a CI-V 0x15 status response, optionally cmd29-wrapped."""
    if receiver is None:
        civ = build_civ_frame(
            CONTROLLER_ADDR,
            IC_7610_ADDR,
            0x15,
            sub=sub,
            data=bytes([value]),
        )
    else:
        civ = build_cmd29_frame(
            CONTROLLER_ADDR,
            IC_7610_ADDR,
            0x15,
            sub=sub,
            data=bytes([value]),
            receiver=receiver,
        )
    return _wrap_civ_in_udp(civ)


def _scope_response(sub: int, payload: bytes) -> bytes:
    """Build a CI-V scope-control response wrapped in UDP."""
    civ = build_civ_frame(
        CONTROLLER_ADDR,
        IC_7610_ADDR,
        0x27,
        sub=sub,
        data=payload,
    )
    return _wrap_civ_in_udp(civ)


# ---------------------------------------------------------------------------
# MockTransport — replaces IcomTransport for unit testing
# ---------------------------------------------------------------------------


class MockTransport:
    """Mock transport that queues responses for receive_packet."""

    #: The LAN transport's ingress-order contract (MOR-4209).
    ordered_ingress: ClassVar[bool] = IcomCivTransport.ordered_ingress

    def __init__(self) -> None:
        self.connected = False
        self.disconnected = False
        self.sent_packets: list[bytes] = []
        self._responses: asyncio.Queue[bytes] = asyncio.Queue()
        self._responses_by_send: dict[int, list[bytes]] = {}
        self._packet_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.my_id: int = 0x00010001
        self.remote_id: int = 0xDEADBEEF
        self.send_seq: int = 0
        self.ping_seq: int = 0
        self.rx_packet_count: int = 0

    async def connect(self, host: str, port: int) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnected = True
        self.connected = False

    def start_ping_loop(self) -> None:
        pass

    def start_retransmit_loop(self) -> None:
        pass

    async def send_tracked(
        self, data: bytes, *, is_current: Callable[[], bool] | None = None
    ) -> None:
        # Same contract as core.transport.IcomTransport.send_tracked: a
        # false currency guard refuses the write before it is sent.
        if is_current is not None and not is_current():
            raise CommandError("Tracked write is no longer current")
        self.sent_packets.append(data)
        self.send_seq += 1
        for pkt in self._responses_by_send.pop(self.send_seq, []):
            self._responses.put_nowait(pkt)

    async def receive_packet(self, timeout: float = 5.0) -> bytes:
        try:
            return await asyncio.wait_for(self._responses.get(), timeout=timeout)
        except asyncio.TimeoutError:
            raise asyncio.TimeoutError()

    def queue_response(self, data: bytes) -> None:
        self._responses.put_nowait(data)

    def queue_response_on_send(self, send_number: int, data: bytes) -> None:
        """Queue a response to be released after N-th send_tracked() call.

        Useful for tests where one high-level API call sends multiple CI-V commands
        and each command should receive its own response in-order.
        """
        self._responses_by_send.setdefault(send_number, []).append(data)

    @property
    def _raw_send(self):
        return lambda data: self.sent_packets.append(data)

    @_raw_send.setter
    def _raw_send(self, value):
        pass


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_transport() -> MockTransport:
    return MockTransport()


@pytest.fixture
def radio(mock_transport: MockTransport):
    """Shared radio fixture with explicit teardown to silence the
    ``Radio collected with active connection/tasks`` __del__ warning
    from tests that bypass the real connect/disconnect lifecycle.

    MOR-2121: ``timeout`` was ``0.05`` (giving ``_civ_get_timeout`` the
    same 50ms), which raced real event-loop scheduling delay under
    ``pytest -n auto`` on a loaded host -- a remote-testbed run caught
    ``TestOperatorToggleParity::test_get_enum_operator_toggle[get_break_in]``
    raising ``TimeoutError: CI-V response timed out`` from
    ``_civ_rx.py:_execute_civ_raw``'s ``asyncio.wait_for(pending,
    timeout=_civ_get_timeout)`` even though ``MockTransport.queue_response``
    had already queued the answer before the call. ``2.0`` matches the
    production default cap (``_civ_get_timeout = min(timeout, 2.0)`` in
    ``runtime/radio.py``) and only widens the margin for a slow host --
    every test here still resolves as soon as the queued response is
    processed."""
    r = IcomRadio("192.168.1.100", timeout=2.0, model="IC-7610")
    r._civ_transport = mock_transport
    r._ctrl_transport = mock_transport
    r._connected = True
    observe_selected_receiver(r, 0)
    yield r
    r._connected = False  # reset _conn_state so __del__ stays quiet


class TestContextManager:
    """Test connect/disconnect lifecycle with mocked transport."""

    @pytest.mark.asyncio
    async def test_disconnect(self, mock_transport: MockTransport) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)

        await radio.disconnect()
        assert not radio.connected
        assert mock_transport.disconnected

    @pytest.mark.asyncio
    async def test_context_manager_exit(self, mock_transport: MockTransport) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)

        # __aenter__ calls connect() which redoes handshake;
        # test __aexit__ path directly instead
        assert radio.connected
        await radio.__aexit__(None, None, None)
        assert not radio.connected


class TestFrequency:
    """Test frequency get/set."""

    @pytest.mark.asyncio
    async def test_get_frequency(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_freq_response(14_074_000))
        freq = await radio.get_freq()
        assert freq == 14_074_000

    @pytest.mark.asyncio
    async def test_set_frequency(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_ack_response())
        await radio.set_freq(7_074_000)
        assert len(mock_transport.sent_packets) > 0


class TestMode:
    """Test mode get/set."""

    @pytest.mark.asyncio
    async def test_get_mode(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_mode_response(Mode.USB))
        mode_name, _filt = await radio.get_mode()
        assert mode_name == "USB"

    @pytest.mark.asyncio
    async def test_set_mode(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_mode(Mode.LSB)
        assert len(mock_transport.sent_packets) > 0

    @pytest.mark.asyncio
    async def test_set_mode_no_response_needed(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """set_mode is fire-and-forget — completes without any radio response."""
        await radio.set_mode(Mode.USB)

    @pytest.mark.asyncio
    async def test_set_mode_from_string(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_mode("USB")
        assert len(mock_transport.sent_packets) > 0

    @pytest.mark.asyncio
    async def test_set_mode_psk_emits_civ_psk_byte(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        # CI-V mode byte 0x12 = PSK: IC-7610 CI-V Reference Guide 2021,
        # "Operating mode" table; ACKed (FB) by a real IC-7610 over LAN on
        # 2026-09-17.
        await radio.set_mode("PSK")
        assert mock_transport.sent_packets[-1].endswith(b"\xfe\xfe\x98\xe0\x06\x12\xfd")

    @pytest.mark.asyncio
    async def test_set_mode_psk_r_emits_civ_psk_r_byte(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        # CI-V mode byte 0x13 = PSK-R: same table as above.
        await radio.set_mode("PSK-R")
        assert mock_transport.sent_packets[-1].endswith(b"\xfe\xfe\x98\xe0\x06\x13\xfd")

    @pytest.mark.asyncio
    async def test_get_mode_parses_psk_fil2(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        # Raw mode read cmd 0x04 answering data ``12 02`` = PSK, FIL2, as
        # captured from a real IC-7610 over LAN on 2026-09-17.
        civ = build_civ_frame(
            CONTROLLER_ADDR, IC_7610_ADDR, _CMD_MODE_GET, data=bytes([0x12, 0x02])
        )
        mock_transport.queue_response(_wrap_civ_in_udp(civ))
        mode_name, filt = await radio.get_mode()
        assert mode_name == "PSK"
        assert filt == 2


class TestSetModeSelected0x26:
    """MAIN set_mode routes through CI-V 0x26 0x00 for rigs declaring
    ``set_selected_mode`` (X6200), and stays on the bare 0x06 for rigs that
    do not (IC-7610).

    Note:
        mock_server does not handle 0x26; the emitted bytes are asserted via
        ``sent_packets[-1]``. Live IC-7610 + X6200 verification is done
        separately by the orchestrator.
    """

    def _make_radio(self, model: str, mock_transport: MockTransport) -> IcomRadio:
        r = IcomRadio("192.168.1.100", model=model, timeout=0.05)
        r._civ_transport = mock_transport
        r._ctrl_transport = mock_transport
        fake_connected(r)
        observe_selected_receiver(r, 0)
        return r

    @pytest.mark.asyncio
    async def test_x6200_routes_via_0x26(self, mock_transport: MockTransport) -> None:
        # X6200: civ_addr 0xA4, declares set_selected_mode → 0x26 path.
        # Frame tail: 26 00 <receiver=00> <mode=LSB=00> <data_mode=00>
        #             <filter=default 1> FD.
        radio = self._make_radio("X6200", mock_transport)
        try:
            assert radio._profile.set_mode_via_selected is True
            await radio.set_mode(Mode.LSB)
            assert mock_transport.sent_packets[-1].endswith(
                b"\xfe\xfe\xa4\xe0\x26\x00\x00\x00\x01\xfd"
            )
        finally:
            radio._connected = False

    @pytest.mark.asyncio
    async def test_ic7610_stays_on_0x06_regression_lock(
        self, mock_transport: MockTransport
    ) -> None:
        # IC-7610 must NOT declare set_selected_mode → unchanged 0x06 path.
        # This locks zero flagship regression (MOR-184): the flagship uses
        # the plain 0x06 mode set, never the 0x26 selected-mode form.
        #
        # MOR-495: the lock is INTENTIONALLY relaxed to permit an optional
        # filter byte (the 2-byte 0x06 form), because the web mode-change now
        # recalls the destination mode's remembered filter to mirror the front
        # panel.  The hard invariant — "0x06, NOT 0x26 selected-mode" — is
        # preserved in both the mode-only and mode+filter cases below.
        radio = self._make_radio("IC-7610", mock_transport)
        try:
            assert radio._profile.set_mode_via_selected is False
            # Mode-only change → 1-byte 0x06 (radio applies its own default).
            await radio.set_mode(Mode.LSB)
            sent = mock_transport.sent_packets[-1]
            assert sent.endswith(b"\xfe\xfe\x98\xe0\x06\x00\xfd")
            assert b"\x26\x00" not in sent
        finally:
            radio._connected = False

    @pytest.mark.asyncio
    async def test_ic7610_mode_with_filter_emits_two_byte_0x06(
        self, mock_transport: MockTransport
    ) -> None:
        # MOR-495: a mode change carrying a remembered filter must reach the
        # wire as the 2-byte 0x06 form (mode byte + filter byte), so the radio
        # lands on the requested filter rather than the mode-default filter.
        # USB=0x01, FIL1=0x01 → ``... 06 01 01 FD``.  Still 0x06, never 0x26.
        radio = self._make_radio("IC-7610", mock_transport)
        try:
            assert radio._profile.set_mode_via_selected is False
            await radio.set_mode(Mode.USB, filter_width=1)
            sent = mock_transport.sent_packets[-1]
            assert sent.endswith(b"\xfe\xfe\x98\xe0\x06\x01\x01\xfd")
            assert b"\x26\x00" not in sent
        finally:
            radio._connected = False

    @pytest.mark.asyncio
    async def test_x6200_fills_data_mode_and_filter(
        self, mock_transport: MockTransport
    ) -> None:
        # A mode-only change preserves the radio's current data_mode/filter:
        # data_mode 1 (from MAIN state), filter 2 (from _filter_width cache).
        # Frame tail: 26 <receiver=00> <mode=USB=01> <data_mode=01>
        #             <filter=02> FD.
        # MOR-4036: USB is in the X6200's declared [data_mode].modes
        # (["USB", "LSB"]), so the DATA flag is preserved here.
        radio = self._make_radio("X6200", mock_transport)
        try:
            radio._radio_state.main.data_mode = 1
            radio._filter_width = 2
            await radio.set_mode(Mode.USB)
            assert mock_transport.sent_packets[-1].endswith(b"\x26\x00\x01\x01\x02\xfd")
        finally:
            radio._connected = False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("model", "mode", "expected_tail"),
        [
            # IC-705 declares [data_mode].modes = ["USB", "LSB", "AM", "FM"]
            # (IC-705 instruction manual: DATA exists in SSB, AM, FM; bench
            # 2026-11-02: 26 00 03 01 01 (CW+DATA) is NAKed, 26 00 03 00 01
            # is ACKed). CW/CW-R/RTTY cannot carry DATA -> data byte 0.
            ("IC-705", Mode.CW, b"\x26\x00\x03\x00\x01\xfd"),
            ("IC-705", Mode.CW_R, b"\x26\x00\x07\x00\x01\xfd"),
            ("IC-705", Mode.RTTY, b"\x26\x00\x04\x00\x01\xfd"),
            ("IC-705", Mode.USB, b"\x26\x00\x01\x01\x01\xfd"),
            ("IC-705", Mode.LSB, b"\x26\x00\x00\x01\x01\xfd"),
            ("IC-705", Mode.AM, b"\x26\x00\x02\x01\x01\xfd"),
            ("IC-705", Mode.FM, b"\x26\x00\x05\x01\x01\xfd"),
            # X6200 declares [data_mode].modes = ["USB", "LSB"] (PDF page 10
            # Table 3: LSB-D and USB-D only) -> AM drops the flag too.
            ("X6200", Mode.CW, b"\x26\x00\x03\x00\x01\xfd"),
            ("X6200", Mode.AM, b"\x26\x00\x02\x00\x01\xfd"),
            ("X6200", Mode.USB, b"\x26\x00\x01\x01\x01\xfd"),
        ],
    )
    async def test_data_flag_dropped_for_modes_without_data(
        self,
        mock_transport: MockTransport,
        model: str,
        mode: Mode,
        expected_tail: bytes,
    ) -> None:
        # MOR-4036: a mode-only change to a mode that cannot carry DATA must
        # send data_mode 0, not copy the receiver's current DATA flag.
        radio = self._make_radio(model, mock_transport)
        try:
            radio._radio_state.main.data_mode = 1
            await radio.set_mode(mode)
            assert mock_transport.sent_packets[-1].endswith(expected_tail), (
                model,
                mode,
            )
        finally:
            radio._connected = False

    @pytest.mark.asyncio
    async def test_x6100_undeclared_keeps_data_flag(
        self, mock_transport: MockTransport
    ) -> None:
        # MOR-4036: X6100 declares no [data_mode].modes (no sourced fact for
        # which of its modes carry DATA). None means undeclared -> the
        # runtime keeps the current DATA flag (unchanged old behaviour).
        # This pins the undeclared fallback deliberately.
        radio = self._make_radio("X6100", mock_transport)
        try:
            assert radio._profile.set_mode_via_selected is True
            assert radio._profile.data_mode_modes is None
            radio._radio_state.main.data_mode = 1
            await radio.set_mode(Mode.CW)
            assert mock_transport.sent_packets[-1].endswith(b"\x26\x00\x03\x01\x01\xfd")
        finally:
            radio._connected = False


class TestMeters:
    """Test meter readings."""

    @pytest.mark.asyncio
    async def test_get_s_meter(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_meter_response(_SUB_S_METER, 120))
        val = await radio.get_s_meter()
        assert val == 120

    @pytest.mark.asyncio
    async def test_get_swr(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        # IC-7610 profile interpolates raw=50 between (48, 1.5) and
        # (80, 2.0): 1.5 + (50-48)/(80-48) * (2.0-1.5) = 1.53125.
        mock_transport.queue_response(_meter_response(_SUB_SWR_METER, 50))
        val = await radio.get_swr()
        assert val == pytest.approx(1.53125)

    @pytest.mark.asyncio
    async def test_get_swr_meter_raw(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_meter_response(_SUB_SWR_METER, 50))
        val = await radio.get_swr_meter()
        assert val == 50

    @pytest.mark.asyncio
    async def test_get_alc_meter(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_meter_response(_SUB_ALC_METER, 80))
        val = await radio.get_alc_meter()
        assert val == 80

    @pytest.mark.asyncio
    async def test_get_swr_meter(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_meter_response(_SUB_SWR_METER, 50))
        val = await radio.get_swr_meter()
        assert val == 50

    @pytest.mark.asyncio
    async def test_get_power_meter(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_meter_response(_SUB_POWER_METER, 200))
        val = await radio.get_power_meter()
        assert val == 200

    def test_meters_capable_protocol_satisfied(self, radio: IcomRadio) -> None:
        """IcomRadio satisfies the extended MetersCapable protocol (#1104)."""
        from rigplane.radio_protocol import MetersCapable

        assert isinstance(radio, MetersCapable)
        # Spot-check the new methods exist with the expected names.
        for name in ("get_power_meter", "get_alc_meter", "get_swr_meter"):
            assert callable(getattr(radio, name)), f"{name} missing"


class TestPower:
    """Test power get/set."""

    @pytest.mark.asyncio
    async def test_get_power(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_power_response(128))
        val = await radio.get_rf_power()
        assert val == 128

    @pytest.mark.asyncio
    async def test_set_power(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_rf_power(200)
        assert len(mock_transport.sent_packets) > 0

    @pytest.mark.asyncio
    async def test_set_power_frames_are_byte_identical(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """In-range levels keep the exact CI-V 14 0A frames (MOR-2480).

        The pinned bytes are the IC-7610 ``set_rf_power`` frames the
        unchecked setter produced at origin/main; the entry checks must
        not alter them.
        """
        for level, civ in (
            (0, bytes.fromhex("fefe98e0140a0000fd")),
            (128, bytes.fromhex("fefe98e0140a0128fd")),
            (255, bytes.fromhex("fefe98e0140a0255fd")),
        ):
            await radio.set_rf_power(level)
            assert bytes(mock_transport.sent_packets[-1]).endswith(civ), level

    @pytest.mark.asyncio
    async def test_set_power_out_of_range_sends_no_frame(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        with pytest.raises(ValueError, match="RF power must be 0-255"):
            await radio.set_rf_power(256)
        with pytest.raises(ValueError, match="RF power must be 0-255"):
            await radio.set_rf_power(-1)
        assert mock_transport.sent_packets == []

    @pytest.mark.asyncio
    async def test_set_power_without_capability_refused_before_write(
        self, mock_transport: MockTransport
    ) -> None:
        """The pre-write capability gate refuses before any frame goes out.

        Historically pinned on the stock X6200, which declared the 14 0A
        commands but not power_control; MOR-2488/MOR-2489 declared the
        capability on both Xiegu profiles (the 14 0A pair is documented
        in their own manuals), so the refusal is re-pinned here against
        the same profile with the capability stripped — the gate's
        contract is unchanged.
        """
        radio = IcomRadio("192.168.1.100", timeout=2.0, model="X6200")
        radio._profile = replace(
            radio._profile,
            capabilities=radio._profile.capabilities - {"power_control"},
        )
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        with pytest.raises(CommandError, match="power_control"):
            await radio.set_rf_power(128)
        assert mock_transport.sent_packets == []

    @pytest.mark.asyncio
    async def test_x6200_set_power_now_sends_documented_14_0a_frame(
        self, mock_transport: MockTransport
    ) -> None:
        """MOR-2488/MOR-2489: with power_control declared, the stock X6200
        sends the 0x14 0x0A set frame its own V1.0.6 table documents
        (pp.6-7) instead of refusing."""
        radio = IcomRadio("192.168.1.100", timeout=2.0, model="X6200")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        await radio.set_rf_power(128)
        assert bytes(mock_transport.sent_packets[-1]).endswith(
            bytes.fromhex("fefea4e0140a0128fd")
        )

    @pytest.mark.asyncio
    async def test_x6100_set_power_now_sends_documented_14_0a_frame(
        self, mock_transport: MockTransport
    ) -> None:
        """MOR-2488/MOR-2489: with power_control declared, the stock X6100
        sends the 0x14 0x0A set frame its own manual documents —
        Radioddity Extended manual for Xiegu X6100 v1.1.8 §15 Table 1
        ("Set Tx power") — instead of refusing."""
        radio = IcomRadio("192.168.1.100", timeout=2.0, model="X6100")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        await radio.set_rf_power(128)
        assert bytes(mock_transport.sent_packets[-1]).endswith(
            bytes.fromhex("fefe70e0140a0128fd")
        )

    @pytest.mark.asyncio
    async def test_x6200_set_powerstat_still_refuses_0x18_undeclared(
        self, mock_transport: MockTransport
    ) -> None:
        """MOR-2488/MOR-2489 safety pin: power_control covers the 14 0A
        level pair only. power_on/power_off stay undeclared (0x18 is not
        listed in any official command table), so set_powerstat must
        refuse at the bound command map — the suspected X6200 wedge
        trigger 0x18 never reaches the wire."""
        radio = IcomRadio("192.168.1.100", timeout=2.0, model="X6200")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        with pytest.raises(CommandError):
            await radio.set_powerstat(False)
        assert mock_transport.sent_packets == []


class TestRfGainAfLevel:
    """Test RF Gain and AF Level get/set."""

    @pytest.mark.asyncio
    async def test_set_rf_gain(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_rf_gain(200)
        assert len(mock_transport.sent_packets) > 0

    @pytest.mark.asyncio
    async def test_set_rf_gain_zero(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_rf_gain(0)
        assert len(mock_transport.sent_packets) > 0

    @pytest.mark.asyncio
    async def test_set_rf_gain_out_of_range(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        with pytest.raises(ValueError):
            await radio.set_rf_gain(256)
        with pytest.raises(ValueError):
            await radio.set_rf_gain(-1)

    @pytest.mark.asyncio
    async def test_set_af_level(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_af_level(128)
        assert len(mock_transport.sent_packets) > 0

    @pytest.mark.asyncio
    async def test_set_af_level_zero(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_af_level(0)
        assert len(mock_transport.sent_packets) > 0

    @pytest.mark.asyncio
    async def test_set_af_level_out_of_range(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        with pytest.raises(ValueError):
            await radio.set_af_level(256)
        with pytest.raises(ValueError):
            await radio.set_af_level(-1)

    @pytest.mark.asyncio
    async def test_get_rf_gain_sub_uses_cmd29(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """get_rf_gain(receiver=1) should send a cmd29-wrapped frame."""
        d = f"{200:04d}"
        b0 = (int(d[0]) << 4) | int(d[1])
        b1 = (int(d[2]) << 4) | int(d[3])
        civ = build_cmd29_frame(
            CONTROLLER_ADDR,
            IC_7610_ADDR,
            _CMD_LEVEL,
            sub=0x02,
            data=bytes([b0, b1]),
            receiver=1,
        )
        mock_transport.queue_response(_wrap_civ_in_udp(civ))
        result = await radio.get_rf_gain(receiver=1)
        # Verify the request used cmd29 routing
        sent = bytes(mock_transport.sent_packets[-1])
        # Find CI-V payload — last sent frame must be cmd29 (0x29) wrapping 0x14 0x02
        assert b"\x29\x01\x14\x02" in sent
        assert result == 200

    @pytest.mark.asyncio
    async def test_get_af_level_sub_uses_cmd29(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """get_af_level(receiver=1) should send a cmd29-wrapped frame."""
        d = f"{150:04d}"
        b0 = (int(d[0]) << 4) | int(d[1])
        b1 = (int(d[2]) << 4) | int(d[3])
        civ = build_cmd29_frame(
            CONTROLLER_ADDR,
            IC_7610_ADDR,
            _CMD_LEVEL,
            sub=0x01,
            data=bytes([b0, b1]),
            receiver=1,
        )
        mock_transport.queue_response(_wrap_civ_in_udp(civ))
        result = await radio.get_af_level(receiver=1)
        sent = bytes(mock_transport.sent_packets[-1])
        assert b"\x29\x01\x14\x01" in sent
        assert result == 150


class TestLevelsCapableProtocol:
    """Protocol satisfaction: backends must implement LevelsCapable getters/setters."""

    def test_icom_radio_satisfies_levels_capable(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        from rigplane.radio_protocol import LevelsCapable

        assert isinstance(radio, LevelsCapable)

    def test_icom_radio_has_af_rf_getters_with_receiver_param(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        import inspect

        # Both getters must accept a `receiver` keyword (P3-03 fix).
        for fn_name in ("get_af_level", "get_rf_gain"):
            sig = inspect.signature(getattr(radio, fn_name))
            assert "receiver" in sig.parameters, (
                f"{fn_name} is missing `receiver` parameter"
            )


class TestSquelch:
    """Test get_squelch — verifies cmd29 path and frame parsing (issue #1093)."""

    @pytest.mark.asyncio
    async def test_levels_get_squelch_icom(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """get_squelch on MAIN parses a cmd29-wrapped 0x14 0x03 BCD response.

        IC-7610 declares a cmd29 route for 0x14/0x03, so MAIN is now
        cmd29-wrapped too (MOR-1543) — previously only SUB wrapped.
        """
        mock_transport.queue_response(_level_response(0x03, 200, receiver=0))
        assert await radio.get_squelch() == 200

    @pytest.mark.asyncio
    async def test_levels_get_squelch_icom_sub(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """get_squelch on SUB parses a cmd29-wrapped 0x14 0x03 BCD response."""
        mock_transport.queue_response(_level_response(0x03, 128, receiver=1))
        assert await radio.get_squelch(receiver=1) == 128


class TestPtt:
    """Test PTT toggle."""

    # ``func_only``: this bound guards the body, which measured 0.00-0.16 s
    # on a loaded machine.  Charging setup to it as well made whichever
    # parametrisation ran first carry the process's first ``IcomRadio``
    # construction, which costs a hundred milliseconds or more against a
    # fraction of one for every later construction in the same process --
    # 1.5-2.0 s
    # of setup on a loaded run, against 0.00 s for the other two -- so the
    # marker expired on machine speed rather than on anything this test
    # drives.
    @pytest.mark.timeout(2, func_only=True)
    @pytest.mark.parametrize("invalidation", ["rebind", "poison", "reconnect"])
    async def test_managed_ptt_port_token_safety(
        self,
        radio: IcomRadio,
        invalidation: str,
        virtual_clock: VirtualClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The ``rebind``/``poison`` paths hold the authoritative read open
        # across a whole second command -- including that command's own
        # ``_civ_min_interval`` pacing gap -- and only then feed the read its
        # answer.  Against the fixture's 50 ms window that choreography
        # measured 36-38 ms idle and 134 ms on a loaded machine, so the
        # read's own window, not the behaviour under test, decided the
        # verdict.  The shipped default (``CoreRadio.__init__``:
        # ``min(timeout, 2.0)``) takes it out of the race without hiding a
        # read that never answers: the direct ``await`` on
        # ``pending_read`` below is this test's real guard for that
        # (bounded by the 2 s body timeout above), and it is tighter than
        # both this window and that bound.
        radio._civ_get_timeout = 2.0
        # The runtime's own ``time`` and ``asyncio`` read the shared
        # virtual clock through a module-local view: pacing sleeps jump
        # the clock, and the held-send event gates below override only
        # that view, leaving the process-wide ``asyncio`` that
        # ``await_until`` yields through untouched.
        virtual_clock.scope_to(monkeypatch, _civ_rx)
        sent: list[bytes] = []
        responses: asyncio.Queue[bytes] = asyncio.Queue()
        send_release, disconnect_release = asyncio.Event(), asyncio.Event()

        async def send(frame: bytes, *, is_current: object = True) -> None:
            await send_release.wait()
            sent.append(frame)

        async def receive(**_kwargs: float) -> bytes:
            return await responses.get()

        link = AsyncMock()
        link.send_written.side_effect = send
        link.receive.side_effect = receive
        link.disconnect.side_effect = OSError("pre-disconnect failure")
        radio._civ_transport = serial.SerialCivTransport(link)
        observations: list[tx.ProviderPttObservation] = []
        observer = observations.append
        assert radio._capture_managed_tx_port(11, observer)
        runtime = radio._civ_runtime
        token = runtime._managed_tx_ports[11]
        if invalidation == "reconnect":
            replacement = MockTransport()
            checks = 0
            paced, release = asyncio.Event(), asyncio.Event()
            pending: asyncio.Task[None] | None = None
            current = runtime._managed_tx_port_is_current

            def reconnect_after_validation(candidate: object) -> bool:
                nonlocal checks
                checks += 1
                valid = current(candidate)  # type: ignore[arg-type]
                if checks == 2:
                    radio._civ_transport = replacement
                return valid

            async def blocked_pacing(_delay: float) -> None:
                paced.set()
                await release.wait()

            send_release.set()
            link.disconnect.side_effect = None
            try:
                with patch.object(
                    runtime,
                    "_managed_tx_port_is_current",
                    reconnect_after_validation,
                ):
                    await radio._write_managed_ptt(11, True)
                if radio._civ_transport is not replacement:
                    radio._civ_transport = replacement
                await radio._retire_managed_tx_port(11)
                assert link.send_written.await_count == 1
                assert replacement.sent_packets == []
                assert not replacement.disconnected
                assert radio._civ_transport is replacement
                await runtime.stop_pump()

                assert radio._capture_managed_tx_port(12, observer)
                paced_token = runtime._managed_tx_ports[12]
                radio._last_civ_send_monotonic = virtual_clock()
                radio._civ_min_interval = 1.0
                frame = build_civ_frame(
                    IC_7610_ADDR,
                    CONTROLLER_ADDR,
                    _CMD_PTT,
                    sub=_SUB_PTT,
                    data=b"\x01",
                )
                with patch("rigplane.runtime._civ_rx.asyncio.sleep", blocked_pacing):
                    pending = asyncio.create_task(
                        runtime._send_civ_frame_now(frame, owner=paced_token)
                    )
                    await await_until(
                        paced.is_set,
                        description="the paced send to reach its gap",
                    )
                    runtime._poison_managed_tx_port(paced_token)
                    release.set()
                    with pytest.raises(ConnectionError, match="before dispatch"):
                        await await_until(
                            lambda: pending.done(),
                            description="the poisoned paced send to refuse",
                        )
                        await pending
                assert replacement.sent_packets == []
            finally:
                release.set()
                if pending is not None and not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                if 12 in runtime._managed_tx_ports:
                    await radio._retire_managed_tx_port(12)
                await runtime.stop_pump()
            return

        read = radio._request_authoritative_ptt_read
        send_release.set()
        stamp_before = radio._last_civ_send_monotonic
        pending_read = asyncio.create_task(read(11, observer))
        await await_until(
            lambda: len(sent) > 0,
            description="the authoritative read to send",
        )
        # The send stamp lands when the first send's task finishes handing
        # the frame over; wait for it so the competing command below always
        # observes the fresh stamp and takes its pacing branch.
        await await_until(
            lambda: radio._last_civ_send_monotonic != stamp_before,
            description="the first send to complete",
        )
        send_release.clear()
        pending_write = asyncio.create_task(radio._write_managed_ptt(11, True))
        # Drive the competing command's pacing gap on the shared clock,
        # then wait for it to reach the link held by the cleared release.
        await virtual_clock.elapse(radio._civ_min_interval)
        await await_until(
            lambda: link.send_written.await_count >= 2,
            description="the competing write to reach the link",
        )
        if invalidation == "poison":
            assert runtime._managed_tx_port_is_current(token)
            runtime._poison_managed_tx_port(token)
            assert runtime._managed_tx_ports[11] is token
        else:
            runtime.bind_ptt_observer(provider_generation=12, observer=lambda _: None)
        send_release.set()
        with pytest.raises(ConnectionError):
            await await_until(
                lambda: pending_write.done(),
                description="the competing write to refuse",
            )
            await pending_write
        assert len(sent) == 1
        responses.put_nowait(serial._unwrap_civ_frame(_ptt_response(True)))
        with pytest.raises(CommandError, match="authoritative"):
            await await_until(
                lambda: pending_read.done(),
                description="the authoritative read to refuse",
            )
            await pending_read
        assert not observations
        replacement = MockTransport()
        radio._civ_transport = replacement
        with pytest.raises(OSError, match="pre-disconnect"):
            await radio._retire_managed_tx_port(11)
        link.disconnect.side_effect = disconnect_release.wait
        retry = asyncio.create_task(radio._retire_managed_tx_port(11))
        await await_until(
            lambda: link.disconnect.await_count >= 2,
            description="the retire and its retry to reach the link",
        )
        duplicate = asyncio.create_task(radio._retire_managed_tx_port(11))
        await asyncio.sleep(0)
        retry.cancel()
        with pytest.raises(asyncio.CancelledError):
            await retry
        assert not duplicate.done() and link.disconnect.await_count == 2
        disconnect_release.set()
        await await_until(
            lambda: duplicate.done(),
            description="the duplicate retire to finish",
        )
        await duplicate
        assert not replacement.disconnected and radio._civ_transport is replacement
        with pytest.raises(ConnectionError):
            radio._capture_managed_tx_port(11, observer)
        await radio._civ_runtime.stop_pump()

    @pytest.mark.asyncio
    async def test_set_ptt_on(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """set_ptt is fire-and-forget — no ACK response needed."""
        await radio.set_ptt(True)
        assert len(mock_transport.sent_packets) > 0

    @pytest.mark.asyncio
    async def test_set_ptt_off(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """set_ptt is fire-and-forget — no ACK response needed."""
        await radio.set_ptt(False)
        assert len(mock_transport.sent_packets) > 0

    @pytest.mark.asyncio
    async def test_set_ptt_uses_immediate_priority(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """Regression (MOR-497i): set_ptt must stay at Priority.IMMEDIATE so
        the BACKGROUND poll change never demotes TX keying."""
        with patch.object(radio, "_send_civ_raw", autospec=True) as mock_raw:
            await radio.set_ptt(True)
        assert mock_raw.call_count == 1
        assert mock_raw.call_args.kwargs["priority"] == Priority.IMMEDIATE

    @pytest.mark.asyncio
    async def test_set_ptt_does_not_update_state_cache_optimistically(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """A local write is not authoritative PTT state."""
        await radio.set_ptt(True)
        assert radio.state_cache.ptt is False
        assert radio.state_cache.ptt_ts == 0.0

        await radio.set_ptt(False)
        assert radio.state_cache.ptt is False
        assert radio.state_cache.ptt_ts == 0.0

    @pytest.mark.asyncio
    async def test_ptt_authority_requires_exact_radio_response(
        self, radio: IcomRadio
    ) -> None:
        observations: list[tx.ProviderPttObservation] = []
        radio._bind_authoritative_ptt_observer(
            provider_generation=7, observer=observations.append
        )

        for data in (b"", b"\x02", b"\x01\x00"):
            await _route_ptt(radio, data)
        for to_addr, from_addr in (
            (CONTROLLER_ADDR, 0x99),
            (0x99, IC_7610_ADDR),
        ):
            await _route_ptt(radio, b"\x01", to_addr=to_addr, from_addr=from_addr)
        await radio._civ_runtime._route_civ_frame(
            CivFrame(
                to_addr=CONTROLLER_ADDR,
                from_addr=IC_7610_ADDR,
                command=0xFB,
            ),
            generation=radio._civ_epoch,
        )
        assert observations == []

        for value in (b"\x01", b"\x01", b"\x00"):
            await _route_ptt(radio, value)
        assert [item.value for item in observations] == [
            tx.RadioTx.ON,
            tx.RadioTx.ON,
            tx.RadioTx.OFF,
        ]
        assert [item.ptt_observation_seq for item in observations] == [1, 2, 3]
        assert {item.provider_generation for item in observations} == {7}

        replaced: list[tx.ProviderPttObservation] = []
        radio._bind_authoritative_ptt_observer(
            provider_generation=7, observer=replaced.append
        )
        await _route_ptt(radio, b"\x00")
        assert replaced[0].ptt_observation_seq == 4

        rebound: list[tx.ProviderPttObservation] = []
        radio._bind_authoritative_ptt_observer(
            provider_generation=9, observer=rebound.append
        )
        await _route_ptt(radio, b"\x00")
        assert rebound[0].provider_generation == 9
        assert rebound[0].ptt_observation_seq == 1

    @pytest.mark.asyncio
    async def test_same_generation_rebind_off_crosses_supervisor_boundary(
        self, radio: IcomRadio
    ) -> None:
        supervisor = tx.TxSafetySupervisor()
        supervisor.replace_provider(7, ready=True)
        radio._bind_authoritative_ptt_observer(
            provider_generation=7, observer=supervisor.observe_ptt
        )
        await _route_ptt(radio, b"\x00")
        owner = tx.TxOwner(tx.TxSource.INTERNAL, "same-generation-rebind")
        acquired = supervisor.request_on(owner)
        await _route_ptt(radio, b"\x01")
        assert acquired.snapshot.lease_id is not None
        supervisor.request_off(owner, acquired.snapshot.lease_id)
        assert supervisor.snapshot.phase is tx.TxPhase.RELEASE_REQUIRED

        radio._unbind_authoritative_ptt_observer()
        radio._bind_authoritative_ptt_observer(
            provider_generation=7, observer=supervisor.observe_ptt
        )
        await _route_ptt(radio, b"\x00")
        assert supervisor.snapshot.phase is tx.TxPhase.IDLE

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_ptt_authority_rejects_old_rx_pump_generation(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        virtual_clock: VirtualClock,
    ) -> None:
        observations: list[tx.ProviderPttObservation] = []
        radio._civ_runtime.start_pump()
        radio._civ_runtime.advance_generation("unit-test-reconnect")
        radio._bind_authoritative_ptt_observer(
            provider_generation=8, observer=observations.append
        )
        mock_transport.queue_response(_ptt_response(False))
        # The pump takes the queued packet on the virtual loop's own
        # turns; no wall-clock time passes either way.
        await virtual_clock.elapse(0.05)
        assert mock_transport._responses.empty()
        assert observations == []

        await radio._civ_runtime.stop_pump()
        radio._civ_runtime.start_pump()
        mock_transport.queue_response(_ptt_response(False, seq=2))
        await await_until(
            lambda: len(observations) == 1,
            description="the current-generation read to be observed",
        )
        try:
            assert len(observations) == 1
            assert observations[0].value is tx.RadioTx.OFF
            assert observations[0].provider_generation == 8
        finally:
            await radio._civ_runtime.stop_pump()

    async def test_fresh_ptt_read_rejects_rebind_and_equal_distinct_observer(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        observations: list[tx.ProviderPttObservation] = []
        observer = observations.append
        read = radio._request_authoritative_ptt_read
        radio._bind_authoritative_ptt_observer(provider_generation=8, observer=observer)
        await _route_ptt(radio, b"\x01")
        pending = asyncio.create_task(read(provider_generation=8, observer=observer))
        while not mock_transport.sent_packets:
            await asyncio.sleep(0)
        radio._unbind_authoritative_ptt_observer()
        radio._bind_authoritative_ptt_observer(provider_generation=8, observer=observer)
        mock_transport.queue_response(_ptt_response(False))
        with pytest.raises(CommandError, match="authoritative"):
            await pending
        await _route_ptt(radio, b"\x00")
        assert [item.ptt_observation_seq for item in observations] == [1, 2]

        class EqualObserver:
            def __init__(self) -> None:
                self.calls: list[tx.ProviderPttObservation] = []

            def __call__(self, observation: tx.ProviderPttObservation) -> None:
                self.calls.append(observation)

            def __eq__(self, _other: object) -> bool:
                return True

        bound, collision = EqualObserver(), EqualObserver()
        radio._bind_authoritative_ptt_observer(provider_generation=8, observer=bound)
        with pytest.raises(CommandError, match="authoritative"):
            await read(provider_generation=8, observer=collision)
        assert not bound.calls
        await radio._civ_runtime.stop_pump()

    @pytest.mark.asyncio
    async def test_fresh_ptt_read_rechecks_binding_before_dispatch(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        observer = [].append
        radio._bind_authoritative_ptt_observer(provider_generation=9, observer=observer)
        entered = asyncio.Event()
        release = asyncio.Event()
        send = radio._civ_runtime._send_civ_frame_now
        read = radio._request_authoritative_ptt_read

        async def gated_send(frame: bytes, **kwargs: object) -> None:
            entered.set()
            await release.wait()
            await send(frame, **kwargs)

        with patch.object(radio._civ_runtime, "_send_civ_frame_now", gated_send):
            pending = asyncio.create_task(
                read(provider_generation=9, observer=observer)
            )
            await entered.wait()
            radio._unbind_authoritative_ptt_observer()
            release.set()
            with pytest.raises((CommandError, ConnectionError)):
                await pending
        assert mock_transport.sent_packets == []

    @pytest.mark.asyncio
    async def test_fresh_ptt_read_fails_closed_on_callback_cancel_and_reconnect(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        def broken(_observation: tx.ProviderPttObservation) -> None:
            raise asyncio.CancelledError("observer")

        radio._bind_authoritative_ptt_observer(provider_generation=10, observer=broken)
        # MOR-4384: the answer rides on the read's own send (an answer before
        # its request is on the wire claims nothing).
        mock_transport.queue_response_on_send(
            mock_transport.send_seq + 1, _ptt_response(True)
        )
        with pytest.raises(CommandError, match="authoritative"):
            await radio._request_authoritative_ptt_read(
                provider_generation=10, observer=broken
            )

        observations: list[tx.ProviderPttObservation] = []
        observer = observations.append
        read = radio._request_authoritative_ptt_read
        radio._bind_authoritative_ptt_observer(
            provider_generation=10, observer=observer
        )
        pending = asyncio.create_task(read(provider_generation=10, observer=observer))
        while len(mock_transport.sent_packets) < 2:
            await asyncio.sleep(0)
        radio._civ_runtime.advance_generation("test-reconnect")
        mock_transport.queue_response(_ptt_response(False))
        with pytest.raises(ConnectionError):
            await pending
        assert observations == []


class TestTimeout:
    """Test timeout handling."""

    @pytest.mark.asyncio
    async def test_timeout_on_no_response(self, mock_transport: MockTransport) -> None:
        radio = IcomRadio("192.168.1.100", timeout=0.1, model="IC-7610")
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        with pytest.raises(TimeoutError):
            await radio.get_freq()

    @pytest.mark.asyncio
    async def test_deadline_timeout_does_not_always_send_three_attempts(
        self, mock_transport: MockTransport
    ) -> None:
        radio = IcomRadio("192.168.1.100", timeout=0.2, model="IC-7610")
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)

        with pytest.raises(TimeoutError):
            await radio.get_freq()

        # Deadline-based retries should stop when overall deadline is exhausted.
        assert len(mock_transport.sent_packets) < 3


class TestDisconnected:
    """Test that operations raise when disconnected."""

    @pytest.mark.asyncio
    async def test_get_frequency_disconnected(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        with pytest.raises(ConnectionError):
            await radio.get_freq()

    @pytest.mark.asyncio
    async def test_set_frequency_disconnected(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        with pytest.raises(ConnectionError):
            await radio.set_freq(14_074_000)

    @pytest.mark.asyncio
    async def test_send_civ_disconnected(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        with pytest.raises(ConnectionError):
            await radio.send_civ(0x03)


class TestSendCiv:
    """Test low-level CI-V access."""

    @pytest.mark.asyncio
    async def test_send_civ(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_freq_response(14_074_000))
        frame = await radio.send_civ(0x03)
        assert frame.command == _CMD_FREQ_GET


class TestConnectedProperty:
    """Test connected property."""

    def test_initially_disconnected(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        assert not radio.connected


#: MOR-4384 late-refusal coverage runs on an Icom LAN profile and a USB one.
_MOR4384_MODELS = pytest.mark.parametrize(
    "model", ["IC-705", "IC-7300"], ids=["ic705-lan", "ic7300-usb"]
)


class TestAckSinkRobustness:
    """Regression tests for fire-and-forget ACK sink behavior."""

    @pytest.mark.asyncio
    async def test_blocking_write_ignores_an_orphaned_nak(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """An orphan refusal in the backlog must not settle the next write.

        ``core/civ.py: CivRequestTracker.register_ack`` consumes the orphan
        ACK/NAK backlog by default, and ``_civ_rx.py:
        CivRuntime._execute_civ_raw`` registers its ACK waiter *before* it
        sends — so nothing already in that backlog can be its own. A refusal
        left there by an earlier command would otherwise complete this write
        instantly, reporting another command's failure as this one's.
        """
        radio._civ_get_timeout = 1.0
        tracker = radio._civ_request_tracker
        nak = parse_civ_frame(build_civ_frame(CONTROLLER_ADDR, IC_7610_ADDR, 0xFA))
        assert tracker.resolve(CivEvent(type=CivEventType.NAK, frame=nak))

        mock_transport.queue_response_on_send(1, _ack_response())
        write = build_civ_frame(
            IC_7610_ADDR, CONTROLLER_ADDR, _CMD_PTT, sub=_SUB_PTT, data=b"\x01"
        )
        try:
            frame = await radio._execute_civ_raw(write)

            assert frame is not None
            assert frame.command == _CMD_ACK
        finally:
            # Retire the pump through the loop's own exit condition rather
            # than by cancelling it, because cancelling it does not behave the
            # same on every interpreter this project supports.
            #
            # ``core/transport.py: IcomTransport.receive_packet`` is a bare
            # ``asyncio.wait_for`` over the packet queue, and the mock here
            # mirrors that shape.  On CPython 3.11 -- and only there -- when a
            # packet is already available at the moment the cancellation
            # lands, ``wait_for`` returns it and drops the ``CancelledError``,
            # so ``CivRuntime._civ_rx_loop`` never observes the cancel and
            # runs on with ``cancelling() == 1``; ``CivRuntime.stop_pump``,
            # which cancels and then awaits with no exit condition set first,
            # then never returns.  On 3.12+ ``wait_for`` is built on
            # ``asyncio.timeouts`` and the cancel propagates, so the loop's
            # own ``except asyncio.CancelledError`` ends it -- as it also does
            # on 3.11 when no packet is waiting.  ``runtime/_control_phase.py:
            # ControlPhaseSessionMechanism._shutdown_supervised_tx`` records
            # the same 3.11-versus-3.12+ split for the same stdlib reason.
            #
            # Clearing the transport is deterministic on all three: the loop
            # ends at its ``while`` on the next pass, within one receive
            # timeout, with no cancellation involved.  ``audio/lan_stream.py:
            # AudioStream.stop_rx`` reaches the same result by clearing the
            # state its loop tests before cancelling.
            radio._civ_transport = None
            pump = radio._civ_rx_task
            if pump is not None:
                await pump

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_refused_background_read_does_not_settle_a_waiting_write(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        virtual_clock: VirtualClock,
    ) -> None:
        """MOR-2748: a background read's refusal is not the write's answer.

        A refusal is a bare ``FA`` that names no command.  The read and its
        refusal are the ``cmd29-main`` case of ``test_raw_civ_transaction.py:
        test_raw_civ_transaction_settles_the_ic7610_filter_shape_exchange``.
        The read goes out fire-and-forget, as a background poll's does, and
        its refusal arrives while a write waits for its own ``FB``.
        """
        runtime = radio._civ_runtime
        radio._civ_min_interval = 0.0
        # Only the read's answer, not the drain's window timeout, may
        # release the write.
        read = bytes.fromhex("FEFE98E029001656FD")
        refusal = parse_civ_frame(bytes.fromhex("FEFEE098FAFD"))
        write = build_civ_frame(
            IC_7610_ADDR,
            CONTROLLER_ADDR,
            _CMD_LEVEL,
            sub=_SUB_RF_POWER,
            data=b"\x01\x28",
        )
        ack = parse_civ_frame(build_civ_frame(CONTROLLER_ADDR, IC_7610_ADDR, _CMD_ACK))
        with patch.object(runtime, "start_pump"):
            assert await runtime._execute_civ_raw(read, wait_response=False) is None
            write_task = asyncio.create_task(runtime._execute_civ_raw(write))
            try:
                await asyncio.sleep(0)  # the write runs up to its first wait
                await runtime._route_civ_frame(refusal, generation=radio._civ_epoch)
                await await_until(
                    lambda: len(mock_transport.sent_packets) == 2,
                    description="the write never went out",
                )
                await runtime._route_civ_frame(ack, generation=radio._civ_epoch)
                await await_until(
                    lambda: write_task.done(),
                    description="the write to settle on its own acknowledgement",
                )
                result = write_task.result()
            finally:
                write_task.cancel()
                await asyncio.gather(write_task, return_exceptions=True)

        assert result is ack

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_write_still_gets_its_own_refusal_after_an_answered_read(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        virtual_clock: VirtualClock,
    ) -> None:
        """MOR-2748: a write's own refusal still settles that write.

        The background read is the ``cmd29-sub`` case of the same exchange,
        which the radio answers with data; the ``FA`` after it is the
        write's own.  With the read's answer retired before the write
        starts, a write that kept waiting on the read fails here instead
        of only running late.
        """
        runtime = radio._civ_runtime
        radio._civ_min_interval = 0.0
        read = bytes.fromhex("FEFE98E029011656FD")
        answer = parse_civ_frame(bytes.fromhex("FEFEE0982901165600FD"))
        refusal = parse_civ_frame(bytes.fromhex("FEFEE098FAFD"))
        write = build_civ_frame(
            IC_7610_ADDR,
            CONTROLLER_ADDR,
            _CMD_LEVEL,
            sub=_SUB_RF_POWER,
            data=b"\x01\x28",
        )
        with patch.object(runtime, "start_pump"):
            assert await runtime._execute_civ_raw(read, wait_response=False) is None
            await runtime._route_civ_frame(answer, generation=radio._civ_epoch)
            write_task = asyncio.create_task(runtime._execute_civ_raw(write))
            try:
                await await_until(
                    lambda: len(mock_transport.sent_packets) == 2,
                    description="the write never went out",
                )
                await runtime._route_civ_frame(refusal, generation=radio._civ_epoch)
                await await_until(
                    lambda: write_task.done(),
                    description="the write to settle on its own refusal",
                )
                result = write_task.result()
            finally:
                write_task.cancel()
                await asyncio.gather(write_task, return_exceptions=True)

        assert result is refusal

    @_MOR4384_MODELS
    @pytest.mark.realtime(
        reason="the late refusal must land after the retired fixed 120 ms "
        "drain grace; a real delay stands in for the wire latency that "
        "carried the answer late"
    )
    @pytest.mark.asyncio
    async def test_late_read_refusal_does_not_reject_the_next_write(
        self, mock_transport: MockTransport, model: str
    ) -> None:
        """MOR-4384: a background read's late refusal is not the write's.

        A refusal is a bare ``FA`` that names no command. The drain before
        a blocking command used to drop every open fire-and-forget sink
        after a fixed 120 ms grace, so on a link slower than that the
        read's refusal arrived once the write's own waiter was registered
        and settled it: ``set_freq`` failed with "Radio rejected MAIN
        set_frequency(...)" although the radio tuned (its own ``FB``
        follows here). The read's sink must stay open for its own answer
        window — send time + ``_civ_get_timeout`` — so the refusal retires
        the read it answers and the write settles on its own ``FB``.
        """
        radio = IcomRadio("192.168.1.100", model=model)
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        runtime = radio._civ_runtime
        radio._civ_min_interval = 0.0
        radio._civ_get_timeout = 10.0
        addr = radio._radio_addr
        # A background read the radio refuses (tuner status): the FA it is
        # answered with names no command.
        refused_read = build_civ_frame(addr, CONTROLLER_ADDR, 0x1C, sub=0x01)
        late_refusal = parse_civ_frame(build_civ_frame(CONTROLLER_ADDR, addr, 0xFA))
        write_ack = parse_civ_frame(build_civ_frame(CONTROLLER_ADDR, addr, 0xFB))
        with patch.object(runtime, "start_pump"):
            assert (
                await runtime._execute_civ_raw(refused_read, wait_response=False)
                is None
            )
            task = asyncio.create_task(radio.set_freq(7_218_000))
            try:
                # Later than the retired fixed grace (120 ms): on the old
                # code the read's sink was already dropped when this FA
                # landed, and it settled the write's fresh waiter.
                await asyncio.sleep(0.2)
                await runtime._route_civ_frame(
                    late_refusal, generation=radio._civ_epoch
                )
                await await_until(
                    lambda: len(mock_transport.sent_packets) >= 2,
                    description="the blocking write to go out",
                )
                await runtime._route_civ_frame(write_ack, generation=radio._civ_epoch)
                await asyncio.wait_for(task, timeout=3.0)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            # The refusal went to the read it answered.
            assert radio._civ_request_tracker.take_refused_reads() == (
                read_identity_from_frame(parse_civ_frame(refused_read)),
            )

    @_MOR4384_MODELS
    @pytest.mark.realtime(
        reason="the late refusal must land after the retired fixed 120 ms "
        "drain grace; a real delay stands in for the wire latency that "
        "carried the answer late"
    )
    @pytest.mark.asyncio
    async def test_late_read_refusal_does_not_refuse_the_next_read(
        self, mock_transport: MockTransport, model: str
    ) -> None:
        """MOR-4384: a background read's late refusal is not the next read's.

        Same wire shape as the write case above, but the blocking command
        is a read: on the old code the dropped read's late ``FA`` settled
        the ``get_mode`` read's NAK-only waiter and the read failed with
        "CI-V command 0x04 refused (NAK)" instead of its own answer.
        """
        radio = IcomRadio("192.168.1.100", model=model)
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        runtime = radio._civ_runtime
        radio._civ_min_interval = 0.0
        radio._civ_get_timeout = 10.0
        addr = radio._radio_addr
        refused_read = build_civ_frame(addr, CONTROLLER_ADDR, 0x1C, sub=0x01)
        late_refusal = parse_civ_frame(build_civ_frame(CONTROLLER_ADDR, addr, 0xFA))
        mode_answer = parse_civ_frame(
            build_civ_frame(CONTROLLER_ADDR, addr, 0x04, data=bytes([Mode.USB, 0x01]))
        )
        with patch.object(runtime, "start_pump"):
            assert (
                await runtime._execute_civ_raw(refused_read, wait_response=False)
                is None
            )
            task = asyncio.create_task(radio.get_mode_info())
            try:
                await asyncio.sleep(0.2)
                await runtime._route_civ_frame(
                    late_refusal, generation=radio._civ_epoch
                )
                # Let a waiter the refusal wrongly settled fail before the
                # real answer can also resolve it (``asyncio.wait`` checks
                # the response future first).
                await asyncio.sleep(0.05)
                await await_until(
                    lambda: len(mock_transport.sent_packets) >= 2,
                    description="the blocking read to go out",
                )
                await runtime._route_civ_frame(mode_answer, generation=radio._civ_epoch)
                result = await asyncio.wait_for(task, timeout=3.0)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert result == (Mode.USB, 1)
        assert radio._civ_request_tracker.take_refused_reads() == (
            read_identity_from_frame(parse_civ_frame(refused_read)),
        )

    @pytest.mark.asyncio
    async def test_fire_and_forget_send_failure_rolls_back_sink(self) -> None:
        class FailingTransport(MockTransport):
            async def send_tracked(
                self, data: bytes
            ) -> None:  # pragma: no cover - simple stub
                raise OSError("send failed")

        t = FailingTransport()
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        radio._ctrl_transport = t
        radio._civ_transport = t
        fake_connected(radio)
        observe_selected_receiver(radio, 0)

        ff = build_civ_frame(
            IC_7610_ADDR, CONTROLLER_ADDR, 0x27, sub=0x10, data=b"\x01"
        )
        with pytest.raises(OSError):
            await radio._execute_civ_raw(ff, wait_response=False)

        assert radio._civ_request_tracker.pending_count == 0

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_cancelled_execute_cleans_pending_waiter(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        virtual_clock: VirtualClock,
    ) -> None:
        cmd = build_civ_frame(IC_7610_ADDR, CONTROLLER_ADDR, 0x03)
        task = asyncio.create_task(radio._execute_civ_raw(cmd))
        # The send proves the waiter is registered (registration runs
        # before the frame goes out); cancelling then must drop it.
        await await_until(
            lambda: len(mock_transport.sent_packets) == 1,
            description="the execute to send before it is cancelled",
        )
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert radio._civ_request_tracker.pending_count == 0

    @pytest.mark.asyncio
    async def test_pump_uses_current_generation_after_reconnect(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        radio._civ_runtime.start_pump()
        try:
            await radio._civ_runtime.stop_pump()
            radio._civ_runtime.advance_generation("unit-test-reconnect")
            radio._civ_runtime.start_pump()
            # The new generation forgets the selection until the radio
            # reports it again (MOR-3591).
            observe_selected_receiver(radio, 0)

            mock_transport.queue_response_on_send(1, _freq_response(14_074_000))
            mock_transport.queue_response_on_send(2, _mode_response(Mode.USB))

            assert await radio.get_freq() == 14_074_000
            assert await radio.get_mode_info() == (Mode.USB, 1)
            assert radio._civ_request_tracker.timeout_count == 0
        finally:
            await radio._civ_runtime.stop_pump()


class TestCapturedExecuteLifetime:
    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    @pytest.mark.parametrize(
        "pause,wait_response",
        [("pacing", False), ("pacing", True)],
        ids=["pacing-ff", "pacing-blocking"],
    )
    @pytest.mark.parametrize("change", ["transport", "epoch", "transport-and-tracker"])
    async def test_stale_execute_refuses_before_formatter_and_preserves_tracker(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        virtual_clock: VirtualClock,
        monkeypatch: pytest.MonkeyPatch,
        pause: str,
        wait_response: bool,
        change: str,
    ) -> None:
        runtime = radio._civ_runtime
        tracker = radio._civ_request_tracker
        replacement = MockTransport()
        entered, release = asyncio.Event(), asyncio.Event()
        # The runtime's own ``time`` and ``asyncio`` read the shared
        # virtual clock through a module-local view, so the ``sleep``
        # patch below gates only that view while the process-wide
        # ``asyncio`` that ``await_until`` yields through stays real.
        virtual_clock.scope_to(monkeypatch, _civ_rx)
        last_send = virtual_clock()
        radio._last_civ_send_monotonic = last_send
        radio._civ_last_waiter_gc_monotonic = last_send
        radio._civ_min_interval = 10.0 if pause == "pacing" else 0.0
        frame = build_civ_frame(
            IC_7610_ADDR, CONTROLLER_ADDR, _CMD_PTT, sub=_SUB_PTT, data=b"\x00"
        )
        tasks = []

        async def hold(_delay: float) -> None:
            entered.set()
            await release.wait()

        try:
            with (
                patch.object(runtime, "start_pump"),
                patch.object(runtime, "_wrap_civ", wraps=runtime._wrap_civ) as wrap,
            ):
                with patch("rigplane.runtime._civ_rx.asyncio.sleep", hold):
                    stale = asyncio.create_task(
                        runtime._execute_civ_raw(frame, wait_response)
                    )
                    tasks.append(stale)
                    await entered.wait()
                    if change.startswith("transport"):
                        radio._civ_transport = replacement
                    if change == "epoch":
                        radio._civ_epoch += 1
                    if change == "transport-and-tracker":
                        radio._civ_request_tracker = CivRequestTracker()
                        radio._civ_request_tracker.register_ack(wait=False)
                    virtual_clock.advance(20.0)
                    release.set()
                    # Settling here proves the refusal without waiting: the
                    # wait below advances no virtual time of its own.
                    await await_until(
                        lambda: stale.done(),
                        description="the stale execute to refuse without sending",
                    )
                    assert mock_transport.sent_packets == [], (
                        "stale execute wrote old transport"
                    )
                    assert replacement.sent_packets == [], (
                        "stale execute wrote replacement"
                    )
                    assert wrap.call_count == 0, "stale execute reached the formatter"
                    result = await asyncio.gather(stale, return_exceptions=True)
                    assert isinstance(result[0], ConnectionError)
                    assert tracker.timeout_count == 0
                    assert radio._last_civ_send_monotonic == last_send
                    assert radio._civ_send_seq == 0
                    if pause == "pacing":
                        assert tracker.pending_count == 0, (
                            "stale execute leaked its waiter/sink"
                        )
                    if change == "transport-and-tracker":
                        assert radio._civ_request_tracker.ack_sink_count == 1, (
                            "stale execute dropped replacement sink"
                        )
                tracker.expire_ack_sinks(answer_window=0.0)
                current_tracker = radio._civ_request_tracker
                current_tracker.expire_ack_sinks(answer_window=0.0)
                radio._civ_min_interval = 0.0
                current = asyncio.create_task(
                    runtime._execute_civ_raw(frame, wait_response)
                )
                tasks.append(current)
                await asyncio.sleep(0)
                active = radio._civ_transport
                assert isinstance(active, MockTransport)
                assert len(active.sent_packets) == 1
                ack = CivFrame(CONTROLLER_ADDR, IC_7610_ADDR, _CMD_ACK, None, b"")
                assert current_tracker.resolve(
                    CivEvent(type=CivEventType.ACK, frame=ack)
                )
                await await_until(
                    lambda: current.done(),
                    description="the current command to settle after stale refusal",
                )
                result = current.result()
                assert result is (ack if wait_response else None)
                assert current_tracker.pending_count == 0
                assert not replacement.disconnected
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            tracker.fail_all(ConnectionError("test cleanup"))
            radio._civ_request_tracker.fail_all(ConnectionError("test cleanup"))

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    @pytest.mark.parametrize("pause", ["send-return", "response-timeout"])
    async def test_retired_execute_does_not_account_against_replacement(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        virtual_clock: VirtualClock,
        monkeypatch: pytest.MonkeyPatch,
        pause: str,
    ) -> None:
        runtime, tracker = radio._civ_runtime, radio._civ_request_tracker
        replacement, current_tracker = MockTransport(), CivRequestTracker()
        entered, release = asyncio.Event(), asyncio.Event()
        # The runtime's own ``time`` reads the shared virtual clock; only
        # the real ``asyncio`` module keeps the sleeps.
        virtual_clock.scope_to(monkeypatch, _civ_rx)
        monkeypatch.setattr(_civ_rx, "asyncio", asyncio)
        radio._civ_min_interval = 0.0
        frame = build_civ_frame(
            IC_7610_ADDR, CONTROLLER_ADDR, _CMD_PTT, sub=_SUB_PTT, data=b"\x00"
        )
        tasks = []
        original_send = mock_transport.send_tracked

        async def send_then_hold(data: bytes) -> None:
            await original_send(data)
            if pause == "send-return":
                entered.set()
                await release.wait()

        async def controlled_wait(
            waiters, *, timeout, return_when=asyncio.FIRST_COMPLETED
        ):
            if pause == "response-timeout":
                entered.set()
                await release.wait()
            # A timed-out ``asyncio.wait`` leaves every future pending and
            # reports an empty done set; the caller owns cancelling them.
            return set(), set(waiters)

        runtime_asyncio = SimpleNamespace(
            wait=controlled_wait,
            FIRST_COMPLETED=asyncio.FIRST_COMPLETED,
            sleep=asyncio.sleep,
            TimeoutError=asyncio.TimeoutError,
            CancelledError=asyncio.CancelledError,
        )
        try:
            with patch.object(runtime, "start_pump"):
                with (
                    patch.object(mock_transport, "send_tracked", send_then_hold),
                    patch("rigplane.runtime._civ_rx.asyncio", runtime_asyncio),
                ):
                    stale = asyncio.create_task(runtime._execute_civ_raw(frame))
                    tasks.append(stale)
                    await entered.wait()
                    assert tracker.pending_count == 1
                    radio._civ_transport = replacement
                    radio._civ_epoch += 1
                    radio._civ_request_tracker = current_tracker
                    current_tracker.register_ack(wait=False)
                    last_send = virtual_clock() + 100.0
                    radio._last_civ_send_monotonic = last_send
                    release.set()
                    # Settling here proves the retirement without waiting:
                    # the wait below advances no virtual time of its own.
                    await await_until(
                        lambda: stale.done(),
                        description="the retired execute to settle",
                    )
                    assert len(mock_transport.sent_packets) == 1
                    assert replacement.sent_packets == [], "retired execute resent"
                    result = await asyncio.gather(stale, return_exceptions=True)
                    assert isinstance(result[0], ConnectionError), (
                        "retired completion was not a connection refusal"
                    )
                    assert radio._last_civ_send_monotonic == last_send
                    assert tracker.timeout_count == current_tracker.timeout_count == 0
                    assert tracker.pending_count == 0, "retired waiter leaked"
                    assert current_tracker.ack_sink_count == 1
                current_tracker.expire_ack_sinks(answer_window=0.0)
                radio._last_civ_send_monotonic = 0.0
                current = asyncio.create_task(runtime._execute_civ_raw(frame))
                tasks.append(current)
                await asyncio.sleep(0)
                assert len(replacement.sent_packets) == 1
                ack = CivFrame(CONTROLLER_ADDR, IC_7610_ADDR, _CMD_ACK, None, b"")
                assert current_tracker.resolve(
                    CivEvent(type=CivEventType.ACK, frame=ack)
                )
                await await_until(
                    lambda: current.done(),
                    description="the current command to settle after retirement",
                )
                assert current.result() is ack
                assert current_tracker.pending_count == 0
                assert not replacement.disconnected
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            tracker.fail_all(ConnectionError("test cleanup"))
            current_tracker.fail_all(ConnectionError("test cleanup"))

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    @pytest.mark.parametrize("pause", ["pacing", "send"])
    async def test_generation_retirement_retrieves_detached_blocking_exception(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        virtual_clock: VirtualClock,
        monkeypatch: pytest.MonkeyPatch,
        pause: str,
    ) -> None:
        runtime, tracker = radio._civ_runtime, radio._civ_request_tracker
        replacement = MockTransport()
        entered, release = asyncio.Event(), asyncio.Event()
        # The runtime's own ``time`` and ``asyncio`` read the shared
        # virtual clock through a module-local view, so the pacing hold
        # below gates only that view while the process-wide ``asyncio``
        # that ``await_until`` yields through stays real.
        virtual_clock.scope_to(monkeypatch, _civ_rx)
        radio._last_civ_send_monotonic = virtual_clock()
        radio._civ_min_interval = 10.0 if pause == "pacing" else 0.0
        frame = build_civ_frame(
            IC_7610_ADDR, CONTROLLER_ADDR, _CMD_PTT, sub=_SUB_PTT, data=b"\x00"
        )
        original_send = mock_transport.send_tracked
        tasks = []
        pending_response = None

        async def hold(value: float | bytes) -> None:
            if pause == "send":
                assert isinstance(value, bytes)
                await original_send(value)
            entered.set()
            await release.wait()

        target = _civ_rx.asyncio if pause == "pacing" else mock_transport
        method = "sleep" if pause == "pacing" else "send_tracked"
        try:
            with patch.object(runtime, "start_pump"):
                with patch.object(target, method, hold):
                    stale = asyncio.create_task(runtime._execute_civ_raw(frame))
                    tasks.append(stale)
                    await entered.wait()
                    pending_response = tracker._ack_waiters[0].future
                    assert pending_response is not None
                    assert not pending_response.done()
                    runtime.advance_generation("test provider retirement")
                    assert pending_response.done() and not pending_response.cancelled()
                    # CPython's pending-exception diagnostic flag is non-consuming.
                    assert pending_response._log_traceback
                    assert tracker.pending_count == 0
                    radio._civ_transport = replacement
                    tracker.register_ack(wait=False)
                    last_send = virtual_clock() + 100.0
                    radio._last_civ_send_monotonic = last_send
                    release.set()
                    # Settling here proves the retirement without waiting:
                    # the wait below advances no virtual time of its own.
                    await await_until(
                        lambda: stale.done(),
                        description="the retired blocking execute to settle",
                    )
                    assert len(mock_transport.sent_packets) == (pause == "send")
                    assert replacement.sent_packets == []
                    result = await asyncio.gather(stale, return_exceptions=True)
                    assert isinstance(result[0], ConnectionError)
                    assert radio._last_civ_send_monotonic == last_send
                    assert tracker.timeout_count == 0
                    assert tracker.pending_count == tracker.ack_sink_count == 1
                    assert pending_response.done()
                    assert not pending_response._log_traceback, (
                        "retired blocking waiter exception was not retrieved"
                    )
                tracker.expire_ack_sinks(answer_window=0.0)
                radio._last_civ_send_monotonic = 0.0
                radio._civ_min_interval = 0.0
                current = asyncio.create_task(runtime._execute_civ_raw(frame))
                tasks.append(current)
                await asyncio.sleep(0)
                assert len(replacement.sent_packets) == 1
                ack = CivFrame(CONTROLLER_ADDR, IC_7610_ADDR, _CMD_ACK, None, b"")
                assert tracker.resolve(CivEvent(type=CivEventType.ACK, frame=ack))
                await await_until(
                    lambda: current.done(),
                    description="the current command to settle after retirement",
                )
                assert current.result() is ack
                assert tracker.pending_count == 0
                assert not replacement.disconnected
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            tracker.fail_all(ConnectionError("test cleanup"))
            if pending_response is not None:
                if not pending_response.done():
                    pending_response.cancel()
                elif not pending_response.cancelled():
                    pending_response.exception()

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    @pytest.mark.parametrize("pause", ["pacing", "send"])
    async def test_cancelled_fire_and_forget_cleans_captured_ack_sink(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        virtual_clock: VirtualClock,
        monkeypatch: pytest.MonkeyPatch,
        pause: str,
    ) -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        runtime = radio._civ_runtime
        tracker = radio._civ_request_tracker
        # The runtime's own ``time`` and ``asyncio`` read the shared
        # virtual clock through a module-local view, so the pacing hold
        # below gates only that view while the process-wide ``asyncio``
        # that ``await_until`` yields through stays real.
        virtual_clock.scope_to(monkeypatch, _civ_rx)
        radio._last_civ_send_monotonic = virtual_clock()
        radio._civ_min_interval = 10.0 if pause == "pacing" else 0.0
        frame = build_civ_frame(
            IC_7610_ADDR, CONTROLLER_ADDR, _CMD_PTT, sub=_SUB_PTT, data=b"\x00"
        )
        task = None

        async def hold(_value: float | bytes) -> None:
            entered.set()
            await release.wait()

        target = _civ_rx.asyncio if pause == "pacing" else mock_transport
        method = "sleep" if pause == "pacing" else "send_tracked"
        try:
            with (
                patch.object(runtime, "start_pump"),
                patch.object(target, method, hold),
            ):
                task = asyncio.create_task(runtime._execute_civ_raw(frame, False))
                await entered.wait()
                assert tracker.ack_sink_count == 1
                task.cancel()
                # Cancelling while parked settles without virtual time
                # passing: the wait below advances none of its own.
                await await_until(
                    lambda: task.done(),
                    description="the cancelled fire-and-forget to settle",
                )
                assert task.cancelled()
                assert tracker.pending_count == 0, (
                    "cancelled fire-and-forget leaked ACK sink"
                )
                assert tracker.timeout_count == 0
        finally:
            release.set()
            if task is not None:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            tracker.expire_ack_sinks(answer_window=0.0)


class TestResponseDeadlineOpensAtSend:
    """The answer window opens when the frame is on the wire, not at entry.

    ``_civ_get_timeout`` bounds how long the *radio* may take to answer.
    The outbound gap ``_civ_min_interval`` and the ACK-sink drain both run
    before the send and are this process's own scheduling, not radio
    latency.  ``_civ_rx.py: CivRuntime._execute_civ_raw`` used to stamp its
    deadline on entry and charge them to the same budget, so a command sent
    within ``_civ_min_interval`` of the previous one lost that whole gap
    from its answer window -- and lost the window entirely whenever the
    pacing sleep overshot the remainder, raising ``TimeoutError`` without
    ever waiting for a response.
    """

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_pacing_gap_is_not_charged_to_the_answer_window(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        virtual_clock: VirtualClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A frame went out just now, so this one is held back a full
        # ``_civ_min_interval``.  Making that gap outlast the whole answer
        # budget is what makes the mis-charge decisive rather than a matter
        # of scheduling luck: the response is already queued when the frame
        # goes out, so the window is never spent waiting for the radio.
        # The loop runs on the shared virtual clock, so the gap passes
        # without wall-clock time and the handover of the queued response
        # costs no scheduling margin at all.  The runtime's own clock is
        # scoped to that same clock, so the 0.8 s gap is spent on the clock
        # an entry-stamped answer window would read: mis-charged code runs
        # that 0.5 s window out during the gap and fails here.
        virtual_clock.scope_to(monkeypatch, _civ_rx)
        radio._civ_get_timeout = 0.5
        radio._civ_min_interval = 0.8
        radio._last_civ_send_monotonic = virtual_clock()
        gap_start = virtual_clock()

        mock_transport.queue_response_on_send(1, _freq_response(14_074_000))
        cmd = build_civ_frame(IC_7610_ADDR, CONTROLLER_ADDR, 0x03)

        task = asyncio.create_task(radio._execute_civ_raw(cmd))
        try:
            # Release the pacing sleep, then let the queued answer settle
            # the command: on mis-charged code the 0.5 s window stamped at
            # entry has already run out during the 0.8 s gap.
            await virtual_clock.elapse(0.8)
            await await_until(
                lambda: task.done(),
                description="the paced command to settle on its queued answer",
            )
            frame = task.result()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert frame is not None
        assert frame.command == 0x03
        # The send proves the gap was charged to the runtime's own clock:
        # it went out a full interval after the previous send.
        assert radio._last_civ_send_monotonic - gap_start >= 0.8


class TestRefusedReadSettlesOnNak:
    """A refused read (0xFA) settles on its NAK, not the answer window (MOR-3297).

    ``_civ_rx.py: CivRuntime._execute_civ_raw`` registered only a response
    waiter for a GET, and a refusal — a bare FA that names no command — is
    handed by ``CivRequestTracker.resolve`` to ACK waiters only, so it parked
    in the orphan backlog while the read waited out ``_civ_get_timeout`` and
    reported a timeout. The write branch and the raw transaction path
    (``nak_terminal=True`` default) already settle on their NAK.
    """

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_refused_get_raises_command_rejected_without_waiting(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        virtual_clock: VirtualClock,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # The runtime's own ``time`` reads the shared virtual clock; a
        # refusal must settle the read at once, spending none of the
        # 2 s answer window.
        virtual_clock.scope_to(monkeypatch, _civ_rx)
        monkeypatch.setattr(_civ_rx, "asyncio", asyncio)
        radio._civ_get_timeout = 2.0
        mock_transport.queue_response_on_send(1, _nak_response())
        cmd = build_civ_frame(
            IC_7610_ADDR, CONTROLLER_ADDR, 0x1A, sub=0x05, data=b"\x00\x90"
        )
        timeouts_before = radio._civ_request_tracker.timeout_count

        started = virtual_clock()
        with caplog.at_level(logging.DEBUG, logger="rigplane.runtime._civ_rx"):
            with pytest.raises(CommandRejectedError, match="refused \\(NAK\\)"):
                await radio._execute_civ_raw(cmd)
        elapsed = virtual_clock() - started

        assert elapsed < 0.5, f"refused read took {elapsed:.3f}s to settle"
        messages = [
            record.getMessage()
            for record in caplog.records
            if record.name == "rigplane.runtime._civ_rx"
        ]
        assert any("CI-V command 0x1A refused (NAK)" in m for m in messages)
        assert not any("timed out" in m for m in messages)
        assert radio._civ_request_tracker.timeout_count == timeouts_before

    @pytest.mark.asyncio
    async def test_refused_identity_read_counts_as_no_answer(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
    ) -> None:
        """The identity gate's 19 00 read treats a NAK as silence.

        ``runtime/radio.py: CoreRadio._lan_identity_reread_loop`` has only
        ``Exception`` at its edge: a ``CommandRejectedError`` escaping
        ``_read_lan_identity_payload`` would abandon the hold instead of
        retrying, and the connect-time gate would raise out of ``connect()``.
        """
        mock_transport.queue_response_on_send(1, _nak_response())

        payload = await radio._read_lan_identity_payload()

        assert payload is None


def _install_pacing_clock(
    monkeypatch: pytest.MonkeyPatch, *, gap: float
) -> VirtualClock:
    """Controllable clock for the runtime send gate (``runtime/_civ_rx.py``).

    Only that module's own ``time`` and ``asyncio`` names see it: its
    ``time.monotonic()`` reads the clock and its ``asyncio.sleep(d)`` jumps the
    clock by ``d`` and yields once. The clock is frozen between jumps, so no
    real elapsed time leaks into the send stamps (MOR-3920), and the rest of
    the process, including the event loop's own timers, keeps real time.
    """
    from rigplane.runtime import _civ_rx

    clock = VirtualClock(start=gap)
    clock.scope_to(monkeypatch, _civ_rx)
    return clock


def _guard_radio_against_clock_jumps(radio: IcomRadio, clock: VirtualClock) -> None:
    """Keep waiter GC and the answer window out of the way of clock jumps.

    ``_cleanup_stale_civ_waiters`` runs at most once a second of clock time and
    the test advances the clock by jumps, so refresh its stamp from the clock;
    ``_execute_civ_raw`` spends its ``asyncio.wait_for`` budget (real loop
    time) from the send onward, and a 2 s window covers the whole test.
    """
    radio._civ_last_waiter_gc_monotonic = clock()
    radio._civ_get_timeout = 2.0


class TestCivPacingIsSendToSend:
    """The runtime send gate is the only CI-V pacer (MOR-2603).

    ``IcomCommander`` serializes items in priority order but sleeps no gap
    of its own; every send waits in ``_execute_civ_raw`` until
    ``_civ_min_interval`` has passed since ``_last_civ_send_monotonic``,
    which is stamped when the packet leaves the wire.  These tests pin the
    gate's send-to-send arithmetic with a controllable clock, never real
    sleeps.
    """

    @pytest.mark.asyncio
    async def test_long_reply_sends_next_immediately(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A reply longer than the gap adds no extra gap after it."""
        gap = 0.010
        reply = 0.040
        clock = _install_pacing_clock(monkeypatch, gap=gap)
        radio._civ_min_interval = gap
        _guard_radio_against_clock_jumps(radio, clock)
        radio._last_civ_send_monotonic = 0.0
        first_civ = build_civ_frame(IC_7610_ADDR, CONTROLLER_ADDR, 0x03)
        second_civ = build_civ_frame(IC_7610_ADDR, CONTROLLER_ADDR, 0x04)
        release_first_answer = asyncio.Event()
        second_gated = asyncio.Event()
        original_send = mock_transport.send_tracked

        async def slow_send(data: bytes) -> None:
            await original_send(data)
            if len(mock_transport.sent_packets) == 1:
                release_first_answer.set()
                await clock.sleep(reply)
            else:
                second_gated.set()

        async def first_reply() -> None:
            await release_first_answer.wait()
            mock_transport.queue_response(_freq_response(14_074_000))

        monkeypatch.setattr(mock_transport, "send_tracked", slow_send)
        try:
            radio._civ_runtime.start_pump()
            try:
                first_task = asyncio.create_task(radio._execute_civ_raw(first_civ))
                reply_task = asyncio.create_task(first_reply())
                second_task = asyncio.create_task(radio._execute_civ_raw(second_civ))
                await await_until(
                    second_gated.is_set,
                    timeout=10.0,
                    description="the second send to be gated",
                )
                mock_transport.queue_response(_mode_response(Mode.USB))
                first = await asyncio.wait_for(first_task, timeout=10.0)
                second = await asyncio.wait_for(second_task, timeout=10.0)
                await reply_task
            finally:
                await radio._civ_runtime.stop_pump()
        finally:
            radio._civ_request_tracker.fail_all(ConnectionError("test cleanup"))

        assert first is not None and second is not None
        assert radio._civ_request_tracker.pending_count == 0
        # The first send waits the opening gap; the controllable clock then
        # jumps the long reply, and the second send leaves immediately with
        # no extra gap: exactly one gap of paced sleep in total.
        assert radio._last_civ_send_monotonic == pytest.approx(gap + reply, abs=0.005)

    @pytest.mark.asyncio
    async def test_short_reply_waits_the_gap_from_the_send(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A reply shorter than the gap still waits one gap from the send."""
        gap = 0.025
        clock = _install_pacing_clock(monkeypatch, gap=gap)
        radio._civ_min_interval = gap
        _guard_radio_against_clock_jumps(radio, clock)
        radio._last_civ_send_monotonic = 0.0
        cmd = build_civ_frame(IC_7610_ADDR, CONTROLLER_ADDR, 0x03)
        try:
            radio._civ_runtime.start_pump()
            try:
                frames = []
                for _ in range(3):
                    task = asyncio.create_task(radio._execute_civ_raw(cmd))
                    while len(mock_transport.sent_packets) < len(frames) + 1:
                        await asyncio.sleep(0)
                    mock_transport.queue_response(_freq_response(14_074_000))
                    frames.append(await asyncio.wait_for(task, timeout=10.0))
                assert all(frame is not None for frame in frames)
                # The controllable clock advances only on patched sleeps
                # (the pacing gaps); the reply handover costs nothing, so
                # every send lands exactly one gap after the previous one.
                assert radio._last_civ_send_monotonic == pytest.approx(
                    3 * gap, abs=0.005
                )
            finally:
                await radio._civ_runtime.stop_pump()
        finally:
            radio._civ_request_tracker.fail_all(ConnectionError("test cleanup"))

        assert radio._civ_request_tracker.pending_count == 0
        assert len(mock_transport.sent_packets) == 3

    @pytest.mark.asyncio
    async def test_cancelled_wire_send_still_paces_the_next(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A send cancelled after the packet left still paces the next.

        The fire-and-forget branch runs ``check_current()`` between
        ``send_tracked`` and the ``_last_civ_send_monotonic`` stamp.  The
        attempt here is current while the packet leaves and goes stale
        right after, so the refusal lands exactly in that window: the
        stamp must already be in place for the next send to wait the gap.
        """
        gap = 0.025
        clock = _install_pacing_clock(monkeypatch, gap=gap)
        radio._civ_min_interval = gap
        _guard_radio_against_clock_jumps(radio, clock)
        radio._last_civ_send_monotonic = 0.0
        current = [True]
        original_send = mock_transport.send_tracked

        async def slow_send(data: bytes, **kwargs: object) -> None:
            # The guard kwarg (is_current) is a runtime-to-transport
            # contract; the mock transport does not take it.
            await original_send(data)
            current[0] = False

        monkeypatch.setattr(mock_transport, "send_tracked", slow_send)
        cmd = build_civ_frame(
            IC_7610_ADDR, CONTROLLER_ADDR, _CMD_PTT, sub=_SUB_PTT, data=b"\x00"
        )
        try:
            radio._civ_runtime.start_pump()
            try:
                with pytest.raises(ConnectionError, match="stale"):
                    await radio._execute_civ_raw(
                        cmd, wait_response=False, is_current=lambda: current[0]
                    )
                assert len(mock_transport.sent_packets) == 1
                mock_transport.queue_response_on_send(2, _ack_response())
                frame = await radio._execute_civ_raw(cmd)
                assert frame is not None
                assert frame.command == _CMD_ACK
            finally:
                await radio._civ_runtime.stop_pump()
        finally:
            radio._civ_request_tracker.fail_all(ConnectionError("test cleanup"))

        assert radio._civ_request_tracker.pending_count == 0
        assert len(mock_transport.sent_packets) == 2
        # The follow-up waited the gap: exactly one pacing sleep, taken by
        # it (the fire-and-forget send itself needed none, starting on a
        # fresh clock).  Without the stamp-before-check fix the refusal
        # would skip the stamp and this sleep would never happen.
        assert clock.sleeps == pytest.approx([gap], abs=0.005)
        assert radio._last_civ_send_monotonic == pytest.approx(2 * gap, abs=0.005)

    @pytest.mark.asyncio
    async def test_managed_ptt_is_spaced_on_both_sides(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A managed write between two sends waits the gap on each side."""
        gap = 0.025
        clock = _install_pacing_clock(monkeypatch, gap=gap)
        radio._civ_min_interval = gap
        _guard_radio_against_clock_jumps(radio, clock)
        radio._last_civ_send_monotonic = 0.0
        observer: list[tx.ProviderPttObservation] = []
        assert radio._capture_managed_tx_port(11, observer.append)
        starts: list[float] = []
        original_send = mock_transport.send_tracked
        first_released = asyncio.Event()

        async def gated_send(data: bytes) -> None:
            starts.append(len(mock_transport.sent_packets))
            await original_send(data)
            first_released.set()

        monkeypatch.setattr(mock_transport, "send_tracked", gated_send)
        cmd = build_civ_frame(IC_7610_ADDR, CONTROLLER_ADDR, 0x03)
        try:
            radio._civ_runtime.start_pump()
            try:
                first_task = asyncio.create_task(radio._execute_civ_raw(cmd))
                await asyncio.wait_for(first_released.wait(), timeout=10.0)
                mock_transport.queue_response(_freq_response(14_074_000))
                first = await asyncio.wait_for(first_task, timeout=10.0)
                assert first is not None
                await radio._write_managed_ptt(11, True)
                second_task = asyncio.create_task(radio._execute_civ_raw(cmd))
                while len(mock_transport.sent_packets) < 3:
                    await asyncio.sleep(0)
                mock_transport.queue_response(_freq_response(14_075_000))
                second = await asyncio.wait_for(second_task, timeout=10.0)
                assert second is not None
            finally:
                await radio._civ_runtime.stop_pump()
            await radio._retire_managed_tx_port(11)
        finally:
            radio._civ_request_tracker.fail_all(ConnectionError("test cleanup"))

        assert starts == [0, 1, 2]
        # The stamp check picked up the machine's real elapsed time (the
        # injected clock intentionally keeps real pace), so a loaded runner
        # broke the 0.005 tolerance (MOR-2743). Pin the gate's arithmetic
        # instead: the first send goes out immediately (the clock is seeded
        # one gap ahead), and the write and the follow-up each pace exactly
        # one positive gap.
        paced = [s for s in clock.sleeps if 0 < s <= gap]
        assert len(paced) == 2

    @pytest.mark.asyncio
    async def test_blocking_sends_stay_one_outstanding(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The second blocking send leaves only after the first is answered."""
        gap = 0.010
        clock = _install_pacing_clock(monkeypatch, gap=gap)
        radio._civ_min_interval = gap
        _guard_radio_against_clock_jumps(radio, clock)
        radio._last_civ_send_monotonic = 0.0
        radio._civ_runtime.start_worker()
        first_sent = asyncio.Event()
        second_sent = asyncio.Event()
        original_send = mock_transport.send_tracked

        async def counting_send(data: bytes) -> None:
            await original_send(data)
            if len(mock_transport.sent_packets) == 1:
                first_sent.set()
            else:
                second_sent.set()

        monkeypatch.setattr(mock_transport, "send_tracked", counting_send)
        try:
            cmd = build_civ_frame(IC_7610_ADDR, CONTROLLER_ADDR, 0x03)
            first_task = asyncio.create_task(radio._send_civ_raw(cmd))
            await asyncio.wait_for(first_sent.wait(), timeout=2.0)
            second_task = asyncio.create_task(radio._send_civ_raw(cmd))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert len(mock_transport.sent_packets) == 1
            assert not second_task.done()
            assert not second_sent.is_set()
            mock_transport.queue_response(_freq_response(14_074_000))
            first = await asyncio.wait_for(first_task, timeout=2.0)
            assert first is not None
            await asyncio.wait_for(second_sent.wait(), timeout=2.0)
            mock_transport.queue_response(_freq_response(14_075_000))
            second = await asyncio.wait_for(second_task, timeout=2.0)
            assert second is not None
        finally:
            await radio._civ_runtime.stop_worker()
            radio._civ_request_tracker.fail_all(ConnectionError("test cleanup"))

        assert len(mock_transport.sent_packets) == 2


class TestScopeCallbackSafety:
    """Scope callback failures must not break command routing."""

    @pytest.mark.asyncio
    async def test_scope_callback_exception_does_not_break_ack_flow(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        def _bad_callback(_frame) -> None:
            raise RuntimeError("boom")

        radio.on_scope_data(_bad_callback)

        scope_payload = bytes(
            [
                0x00,  # receiver
                0x01,  # seq
                0x01,  # seq_max
                0x01,  # mode=fixed
                *bcd_encode(14_000_000),
                *bcd_encode(14_350_000),
                0x00,  # out_of_range
                0x10,  # one pixel
            ]
        )
        scope_frame = build_civ_frame(
            CONTROLLER_ADDR,
            IC_7610_ADDR,
            0x27,
            sub=0x00,
            data=scope_payload,
        )

        mock_transport.queue_response(_wrap_civ_in_udp(scope_frame))
        mock_transport.queue_response(_ack_response())

        cmd = build_civ_frame(
            IC_7610_ADDR,
            CONTROLLER_ADDR,
            0x05,
            data=bcd_encode(14_074_000),
        )
        resp = await radio._execute_civ_raw(cmd)
        assert resp is not None
        assert resp.command == _CMD_ACK

        # The set completes on its own ACK even with the pump's bad
        # callback in place.
        mock_transport.queue_response_on_send(
            mock_transport.send_seq + 1, _ack_response()
        )
        await radio.set_freq(7_074_000)


class TestAdvancedScopeControls:
    """Advanced scope getters/setters are exposed as maintained radio methods."""

    @pytest.mark.asyncio
    async def test_get_scope_receiver(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_scope_response(0x12, b"\x01"))
        assert await radio.get_scope_receiver() == 1

    @pytest.mark.asyncio
    async def test_set_scope_receiver_updates_radio_state(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_scope_receiver(1)
        assert radio.radio_state.scope_controls.receiver == 1
        assert len(mock_transport.sent_packets) > 0

    @pytest.mark.asyncio
    async def test_get_scope_mode(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_scope_response(0x14, b"\x00\x03"))
        assert await radio.get_scope_mode() == 3

    @pytest.mark.asyncio
    async def test_set_scope_during_tx_updates_radio_state(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_scope_during_tx(True)
        assert radio.radio_state.scope_controls.during_tx is True
        assert len(mock_transport.sent_packets) > 0

    @pytest.mark.asyncio
    async def test_get_scope_center_type(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_scope_response(0x1C, b"\x00\x02"))
        assert await radio.get_scope_center_type() == 2

    @pytest.mark.asyncio
    async def test_get_scope_fixed_edge(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(
            _scope_response(
                0x1E,
                b"\x06\x04" + bcd_encode(14_000_000) + bcd_encode(14_350_000),
            )
        )
        bounds = await radio.get_scope_fixed_edge()
        assert bounds.range_index == 6
        assert bounds.edge == 4
        assert bounds.start_hz == 14_000_000
        assert bounds.end_hz == 14_350_000

    @pytest.mark.asyncio
    async def test_set_scope_fixed_edge_updates_radio_state(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_ack_response())
        await radio.set_scope_fixed_edge(edge=4, start_hz=14_000_000, end_hz=14_350_000)
        fixed_edge = radio.radio_state.scope_controls.fixed_edge
        assert fixed_edge.range_index == 6
        assert fixed_edge.edge == 4
        assert fixed_edge.start_hz == 14_000_000
        assert fixed_edge.end_hz == 14_350_000
        assert len(mock_transport.sent_packets) > 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "response", "field_name", "expected"),
        [
            ("get_scope_dual", _scope_response(0x13, b"\x01"), "dual", True),
            (
                "get_scope_span",
                _scope_response(0x15, b"\x00" + bcd_encode(250_000)),
                "span",
                6,
            ),
            ("get_scope_edge", _scope_response(0x16, b"\x00\x04"), "edge", 4),
            ("get_scope_hold", _scope_response(0x17, b"\x00\x01"), "hold", True),
            (
                "get_scope_ref",
                # -10.5 dB: 10dB=1, 1dB=0, 0.1dB=5 → [rx=0x00, 0x10, 0x50, sign=0x01]
                _scope_response(0x19, b"\x00\x10\x50\x01"),
                "ref_db",
                -10.5,
            ),
            ("get_scope_speed", _scope_response(0x1A, b"\x00\x02"), "speed", 2),
            ("get_scope_during_tx", _scope_response(0x1B, b"\x01"), "during_tx", True),
            ("get_scope_vbw", _scope_response(0x1D, b"\x00\x01"), "vbw_narrow", True),
            ("get_scope_rbw", _scope_response(0x1F, b"\x01\x02"), "rbw", 2),
        ],
    )
    async def test_get_scope_variants_update_radio_state(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        response: bytes,
        field_name: str,
        expected: object,
    ) -> None:
        mock_transport.queue_response(response)
        result = await getattr(radio, method_name)()
        assert result == expected
        assert getattr(radio.radio_state.scope_controls, field_name) == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "kwargs", "field_name", "expected"),
        [
            ("set_scope_dual", {"dual": True}, "dual", True),
            ("set_scope_mode", {"mode": 3}, "mode", 3),
            ("set_scope_span", {"span": 6}, "span", 6),
            ("set_scope_edge", {"edge": 4}, "edge", 4),
            ("set_scope_hold", {"on": True}, "hold", True),
            ("set_scope_ref", {"ref": -10.5}, "ref_db", -10.5),
            ("set_scope_speed", {"speed": 2}, "speed", 2),
            ("set_scope_center_type", {"center_type": 2}, "center_type", 2),
            ("set_scope_vbw", {"narrow": True}, "vbw_narrow", True),
            ("set_scope_rbw", {"rbw": 2}, "rbw", 2),
        ],
    )
    async def test_set_scope_variants_update_radio_state(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        kwargs: dict[str, object],
        field_name: str,
        expected: object,
    ) -> None:
        if method_name in ("set_scope_mode", "set_scope_span", "set_scope_edge"):
            mock_transport.queue_response(_ack_response())
        await getattr(radio, method_name)(**kwargs)
        assert getattr(radio.radio_state.scope_controls, field_name) == expected
        assert len(mock_transport.sent_packets) > 0


class TestScopeSetterReceiverPrefix:
    """MOR-664: SET receiver-prefix must mirror the matching GETTER.

    Live-proven on the real IC-7610 (raw CI-V traces): vbw/rbw GET reads the
    selected receiver (sends a receiver-prefix byte) while the SET wrote WITHOUT
    the prefix — so the radio never reflected the write ("did not react"). The
    fix adds the receiver prefix to set_scope_vbw / set_scope_rbw. Conversely,
    single/dual is a GLOBAL scope setting: get_scope_dual sends NO prefix, but
    the SET was sending one, malforming the write — the fix drops the prefix
    from set_scope_dual so it matches the getter.

    These assertions pin the EXACT CI-V frame bytes (cmd 0x27, sub, optional
    receiver prefix, value) embedded in the UDP-wrapped packet.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("receiver", [0, 1])
    async def test_set_scope_vbw_includes_receiver_prefix(
        self, radio: IcomRadio, mock_transport: MockTransport, receiver: int
    ) -> None:
        """set_scope_vbw sends sub 0x1D with the receiver-prefix byte then value
        (mirrors get_scope_vbw, which passes receiver=)."""
        radio.radio_state.scope_controls.receiver = receiver
        await radio.set_scope_vbw(narrow=True)
        sent = bytes(mock_transport.sent_packets[-1])
        # 0x27 0x1D <receiver> 0x01 0xFD — prefix byte present, value last.
        assert bytes([0x27, 0x1D, receiver, 0x01, 0xFD]) in sent

    @pytest.mark.asyncio
    @pytest.mark.parametrize("receiver", [0, 1])
    async def test_set_scope_rbw_includes_receiver_prefix(
        self, radio: IcomRadio, mock_transport: MockTransport, receiver: int
    ) -> None:
        """set_scope_rbw sends sub 0x1F with the receiver-prefix byte then value
        (mirrors get_scope_rbw, which passes receiver=)."""
        radio.radio_state.scope_controls.receiver = receiver
        await radio.set_scope_rbw(2)
        sent = bytes(mock_transport.sent_packets[-1])
        # 0x27 0x1F <receiver> 0x02 0xFD — prefix byte present, value last.
        assert bytes([0x27, 0x1F, receiver, 0x02, 0xFD]) in sent

    @pytest.mark.asyncio
    @pytest.mark.parametrize("receiver", [0, 1])
    async def test_set_scope_dual_omits_receiver_prefix(
        self, radio: IcomRadio, mock_transport: MockTransport, receiver: int
    ) -> None:
        """set_scope_dual sends sub 0x13 with NO receiver prefix regardless of
        the selected receiver (single/dual is global; matches get_scope_dual's
        prefix-less frame shape)."""
        radio.radio_state.scope_controls.receiver = receiver
        await radio.set_scope_dual(True)
        sent = bytes(mock_transport.sent_packets[-1])
        # Corrected frame: 0x27 0x13 0x01 0xFD (no receiver byte between sub and
        # value). The old buggy frame was 0x27 0x13 <receiver> 0x01.
        assert bytes([0x27, 0x13, 0x01, 0xFD]) in sent
        assert bytes([0x27, 0x13, receiver, 0x01, 0xFD]) not in sent


# ---------------------------------------------------------------------------
# set_mode fire-and-forget (IC-7610 ACK quirk fix)
# ---------------------------------------------------------------------------


class TestSetModeFireAndForget:
    """set_mode is fire-and-forget — no ACK required, no timeout to swallow."""

    @pytest.mark.asyncio
    async def test_set_mode_no_ack_needed(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """set_mode completes without queuing any radio response."""
        await radio.set_mode(Mode.USB)  # must not raise

    @pytest.mark.asyncio
    async def test_set_mode_string_no_ack_needed(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """String mode variant also completes without a response."""
        await radio.set_mode("USB")
        assert len(mock_transport.sent_packets) > 0

    @pytest.mark.asyncio
    async def test_set_mode_string_case_insensitive(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_mode(" usb ")
        assert len(mock_transport.sent_packets) > 0

    @pytest.mark.asyncio
    async def test_set_mode_string_invalid_raises_value_error(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        with pytest.raises(ValueError, match="Unknown mode"):
            await radio.set_mode("not-a-mode")

    @pytest.mark.asyncio
    async def test_set_mode_send_failure_propagates(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """A send-level error (e.g. OSError) still propagates from set_mode."""
        with patch.object(radio, "_send_civ_raw", side_effect=OSError("send failed")):
            with pytest.raises(OSError):
                await radio.set_mode(Mode.USB)


# ---------------------------------------------------------------------------
# MOR-1487: hyphenated display labels ("CW-R", "RTTY-R") must coerce to the
# underscored Mode enum tokens (Mode.CW_R, Mode.RTTY_R). The frontend sends
# rig-TOML display labels verbatim; _coerce_mode is the boundary that must
# normalize them.
# ---------------------------------------------------------------------------


class TestCoerceModeHyphenNormalization:
    """Unit tests for ``IcomRadio._coerce_mode`` — no radio/transport needed."""

    def test_coerce_mode_hyphenated_cw_r(self) -> None:
        assert IcomRadio._coerce_mode("CW-R") == Mode.CW_R

    def test_coerce_mode_hyphenated_rtty_r(self) -> None:
        assert IcomRadio._coerce_mode("RTTY-R") == Mode.RTTY_R

    def test_coerce_mode_psk(self) -> None:
        assert IcomRadio._coerce_mode("PSK") == Mode.PSK

    def test_coerce_mode_hyphenated_psk_r(self) -> None:
        """The rig-TOML display label "PSK-R" coerces like "CW-R"/"RTTY-R"."""
        assert IcomRadio._coerce_mode("PSK-R") == Mode.PSK_R

    def test_coerce_mode_hyphenated_lowercase_and_whitespace(self) -> None:
        """Hyphen normalization composes with existing case/whitespace tolerance."""
        assert IcomRadio._coerce_mode("  cw-r  ") == Mode.CW_R
        assert IcomRadio._coerce_mode(" rtty-r ") == Mode.RTTY_R

    def test_coerce_mode_mode_enum_passthrough_unchanged(self) -> None:
        """A ``Mode`` instance is returned as-is, no string processing."""
        assert IcomRadio._coerce_mode(Mode.CW_R) is Mode.CW_R

    def test_coerce_mode_underscored_token_unchanged(self) -> None:
        """Existing underscored-token behavior is preserved."""
        assert IcomRadio._coerce_mode("CW_R") == Mode.CW_R
        assert IcomRadio._coerce_mode("RTTY_R") == Mode.RTTY_R

    def test_coerce_mode_plain_token_case_insensitive(self) -> None:
        """Plain (non-hyphenated) tokens keep working, any case/whitespace."""
        assert IcomRadio._coerce_mode(" usb ") == Mode.USB
        assert IcomRadio._coerce_mode("Lsb") == Mode.LSB

    def test_coerce_mode_invalid_still_raises_with_supported_modes_message(
        self,
    ) -> None:
        """Truly unknown mode names still raise with the supported-modes list."""
        with pytest.raises(ValueError, match="Unknown mode") as exc_info:
            IcomRadio._coerce_mode("not-a-mode")
        message = str(exc_info.value)
        assert "Supported modes:" in message
        assert "CW_R" in message
        assert "RTTY_R" in message


class TestPskModeEnumValues:
    """The PSK/PSK-R members carry the CI-V mode bytes from the IC-7610
    CI-V Reference Guide 2021, "Operating mode" table (0x12 = PSK,
    0x13 = PSK-R), confirmed on a real IC-7610 over LAN on 2026-09-17."""

    def test_psk_civ_byte(self) -> None:
        assert Mode.PSK == 0x12

    def test_psk_r_civ_byte(self) -> None:
        assert Mode.PSK_R == 0x13


# ---------------------------------------------------------------------------
# #48 regression: CI-V timeout isolation
# ---------------------------------------------------------------------------


class TestCivTimeoutIsolation:
    """A CI-V timeout must not corrupt state for subsequent commands (#48)."""

    @pytest.mark.asyncio
    async def test_timeout_does_not_affect_subsequent_command(
        self, mock_transport: MockTransport
    ) -> None:
        """After a CI-V timeout, the next command must succeed independently."""
        radio = IcomRadio("192.168.1.100", timeout=0.1, model="IC-7610")
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)

        # First command: no response → times out
        with pytest.raises(TimeoutError):
            await radio.get_freq()

        # Tracker must be clean — no stale waiters
        assert radio._civ_request_tracker.pending_count == 0

        # Second command: queue response before calling
        mock_transport.queue_response(_freq_response(7_074_000))
        freq = await radio.get_freq()
        assert freq == 7_074_000

    @pytest.mark.asyncio
    async def test_multiple_timeouts_followed_by_success(
        self, mock_transport: MockTransport
    ) -> None:
        """Multiple consecutive timeouts do not corrupt tracker state."""
        radio = IcomRadio("192.168.1.100", timeout=0.1, model="IC-7610")
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)

        # Two timeouts in a row
        for _ in range(2):
            with pytest.raises(TimeoutError):
                await radio.get_freq()

        assert radio._civ_request_tracker.pending_count == 0

        # Then a successful command
        mock_transport.queue_response(_freq_response(14_074_000))
        freq = await radio.get_freq()
        assert freq == 14_074_000

    @pytest.mark.asyncio
    async def test_timeout_then_different_command_succeeds(
        self, mock_transport: MockTransport
    ) -> None:
        """A timeout on get_frequency does not block a subsequent set_frequency."""
        radio = IcomRadio("192.168.1.100", timeout=0.1, model="IC-7610")
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)

        # get_frequency times out
        with pytest.raises(TimeoutError):
            await radio.get_freq()

        assert radio._civ_request_tracker.pending_count == 0

        # The timed-out read does not block a subsequent set_frequency:
        # its waiter is gone and the set completes on its own ACK.
        mock_transport.queue_response(_ack_response())
        await radio.set_freq(14_074_000)  # must not raise


# ---------------------------------------------------------------------------
# Dual watch
# ---------------------------------------------------------------------------


def _dual_watch_response(on: bool) -> bytes:
    """Build a CI-V dual-watch query response (0x07 0xC2 <on>) wrapped in UDP."""
    from rigplane.commands import build_civ_frame

    civ = build_civ_frame(
        CONTROLLER_ADDR, IC_7610_ADDR, 0x07, data=bytes([0xC2, 0x01 if on else 0x00])
    )
    return _wrap_civ_in_udp(civ)


class TestDualWatch:
    """Tests for IcomRadio.get_dual_watch / set_dual_watch."""

    @pytest.mark.asyncio
    async def test_get_dual_watch_on(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_dual_watch_response(True))
        result = await radio.get_dual_watch()
        assert result is True

    @pytest.mark.asyncio
    async def test_get_dual_watch_off(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_dual_watch_response(False))
        result = await radio.get_dual_watch()
        assert result is False

    @pytest.mark.asyncio
    async def test_set_dual_watch_sends_packet(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """set_dual_watch is fire-and-forget — completes without a radio response."""
        await radio.set_dual_watch(True)
        assert len(mock_transport.sent_packets) > 0

    @pytest.mark.asyncio
    async def test_set_dual_watch_off_sends_packet(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_dual_watch(False)
        assert len(mock_transport.sent_packets) > 0


# ---------------------------------------------------------------------------
# Speech, Transceiver ID, XFC Status
# ---------------------------------------------------------------------------


def _bool_response_1c(sub: int, val: bool) -> bytes:
    """Build a mock 0x1C response from the radio, wrapped in UDP."""
    from rigplane.commands import build_civ_frame

    civ = build_civ_frame(
        CONTROLLER_ADDR,
        IC_7610_ADDR,
        0x1C,
        sub=sub,
        data=bytes([0x01 if val else 0x00]),
    )
    return _wrap_civ_in_udp(civ)


def _transceiver_id_response(model_id: int = 0x98) -> bytes:
    """Build a mock 0x19 0x00 response from the radio, wrapped in UDP."""
    from rigplane.commands import build_civ_frame

    civ = build_civ_frame(
        CONTROLLER_ADDR,
        IC_7610_ADDR,
        0x19,
        sub=0x00,
        data=bytes([model_id]),
    )
    return _wrap_civ_in_udp(civ)


class TestSpeechTransceiverIdXfc:
    """Tests for speech, get_transceiver_id, get/set_xfc_status."""

    @pytest.fixture
    def mock_transport(self) -> MockTransport:
        return MockTransport()

    @pytest.fixture
    def radio(self, mock_transport: MockTransport) -> IcomRadio:
        r = IcomRadio("192.168.1.100", model="IC-7610")
        fake_connected(r)
        observe_selected_receiver(r, 0)
        r._radio_addr = 0x98
        r._civ_transport = mock_transport
        r._ctrl_transport = mock_transport
        return r

    @pytest.mark.asyncio
    async def test_speech_sends_packet(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """speech() is fire-and-forget — completes without response."""
        await radio.get_speech(0)
        assert len(mock_transport.sent_packets) > 0
        assert b"\x13\x00" in mock_transport.sent_packets[-1]

    @pytest.mark.asyncio
    async def test_speech_freq(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.get_speech(1)
        assert b"\x13\x01" in mock_transport.sent_packets[-1]

    @pytest.mark.asyncio
    async def test_speech_mode(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.get_speech(2)
        assert b"\x13\x02" in mock_transport.sent_packets[-1]

    @pytest.mark.asyncio
    async def test_get_transceiver_id(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_transceiver_id_response(0x98))
        result = await radio.get_transceiver_id()
        assert result == 0x98

    @pytest.mark.asyncio
    async def test_get_xfc_status_on(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_bool_response_1c(0x02, True))
        result = await radio.get_xfc_status()
        assert result is True

    @pytest.mark.asyncio
    async def test_get_xfc_status_off(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_bool_response_1c(0x02, False))
        result = await radio.get_xfc_status()
        assert result is False

    @pytest.mark.asyncio
    async def test_set_xfc_status_on(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_xfc_status(True)
        assert len(mock_transport.sent_packets) > 0
        assert b"\x1c\x02\x01" in mock_transport.sent_packets[-1]

    @pytest.mark.asyncio
    async def test_set_xfc_status_off(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_xfc_status(False)
        assert len(mock_transport.sent_packets) > 0
        assert b"\x1c\x02\x00" in mock_transport.sent_packets[-1]


# ---------------------------------------------------------------------------
# Issue #56: state cache populated from unsolicited CI-V frames
# ---------------------------------------------------------------------------


class TestStateCacheFromUnsolicitedFrames:
    """_update_state_cache_from_frame populates cache from radio-pushed frames."""

    def _make_radio(self) -> IcomRadio:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        return radio

    def test_freq_frame_updates_cache(self) -> None:
        """A frequency frame (cmd 0x03) updates the freq cache."""
        radio = self._make_radio()
        assert radio.state_cache.freq_ts == 0.0
        frame = CivFrame(
            to_addr=CONTROLLER_ADDR,
            from_addr=IC_7610_ADDR,
            command=0x03,
            data=bcd_encode(14_200_000),
        )
        radio._update_state_cache_from_frame(frame)
        assert radio.state_cache.freq == 14_200_000
        assert radio.state_cache.freq_ts > 0.0

    def test_mode_frame_updates_cache(self) -> None:
        """A mode frame (cmd 0x04) updates the mode cache."""
        radio = self._make_radio()
        assert radio.state_cache.mode_ts == 0.0
        # cmd 0x04: data = [mode_byte, filter_byte]; mode 0x00=LSB, filter 0x01=FIL1
        frame = CivFrame(
            to_addr=CONTROLLER_ADDR,
            from_addr=IC_7610_ADDR,
            command=0x04,
            data=bytes([0x00, 0x01]),
        )
        radio._update_state_cache_from_frame(frame)
        assert radio.state_cache.mode == "LSB"
        assert radio.state_cache.filter_width == 1
        assert radio.state_cache.mode_ts > 0.0

    def test_ptt_frame_updates_cache(self) -> None:
        """A PTT frame (cmd 0x1C sub 0x00, data=0x01) updates ptt cache."""
        radio = self._make_radio()
        assert radio.state_cache.ptt_ts == 0.0
        frame = CivFrame(
            to_addr=CONTROLLER_ADDR,
            from_addr=IC_7610_ADDR,
            command=0x1C,
            sub=0x00,
            data=bytes([0x01]),
        )
        radio._update_state_cache_from_frame(frame)
        assert radio.state_cache.ptt is True
        assert radio.state_cache.ptt_ts > 0.0

    def test_ptt_off_frame_updates_cache(self) -> None:
        """A PTT frame with data=0x00 clears the ptt cache."""
        radio = self._make_radio()
        radio.state_cache.update_ptt(True)
        frame = CivFrame(
            to_addr=CONTROLLER_ADDR,
            from_addr=IC_7610_ADDR,
            command=0x1C,
            sub=0x00,
            data=bytes([0x00]),
        )
        radio._update_state_cache_from_frame(frame)
        assert radio.state_cache.ptt is False

    def test_unknown_frame_is_ignored_safely(self) -> None:
        """Frames with unrecognised commands are silently ignored."""
        radio = self._make_radio()
        frame = CivFrame(
            to_addr=CONTROLLER_ADDR,
            from_addr=IC_7610_ADDR,
            command=0xFF,
            data=b"\x01\x02",
        )
        radio._update_state_cache_from_frame(frame)  # must not raise
        assert radio.state_cache.freq_ts == 0.0


# ---------------------------------------------------------------------------
# Issue #56: GET commands fall back to cache on timeout
# ---------------------------------------------------------------------------


class TestGetFallbackToCache:
    """GET commands return cached values instead of raising on timeout."""

    @pytest.mark.asyncio
    async def test_get_frequency_returns_cache_on_timeout(
        self, mock_transport: MockTransport
    ) -> None:
        """get_frequency returns cached freq when radio is silent."""
        radio = IcomRadio("192.168.1.100", timeout=0.05, model="IC-7610")
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        radio.state_cache.update_freq(7_200_000)

        freq = await radio.get_freq()
        assert freq == 7_200_000

    @pytest.mark.asyncio
    async def test_get_frequency_raises_when_cache_empty(
        self, mock_transport: MockTransport
    ) -> None:
        """get_frequency raises TimeoutError when cache is empty and radio is silent."""
        radio = IcomRadio("192.168.1.100", timeout=0.05, model="IC-7610")
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)

        with pytest.raises(TimeoutError):
            await radio.get_freq()

    @pytest.mark.asyncio
    async def test_get_mode_info_returns_cache_on_timeout(
        self, mock_transport: MockTransport
    ) -> None:
        """get_mode_info returns cached mode/filter when radio is silent."""
        radio = IcomRadio("192.168.1.100", timeout=0.05, model="IC-7610")
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        radio.state_cache.update_mode("CW", 2)

        mode, filt = await radio.get_mode_info()
        assert mode == Mode.CW
        assert filt == 2

    @pytest.mark.asyncio
    async def test_get_mode_info_raises_when_cache_empty(
        self, mock_transport: MockTransport
    ) -> None:
        """get_mode_info raises TimeoutError when cache is empty and radio is silent."""
        radio = IcomRadio("192.168.1.100", timeout=0.05, model="IC-7610")
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)

        with pytest.raises(TimeoutError):
            await radio.get_mode_info()


# ---------------------------------------------------------------------------
# Issue #63: GET fallbacks respect cache TTL
# ---------------------------------------------------------------------------


class TestGetFallbackCacheTTL:
    """GET commands raise TimeoutError when cache is stale (exceeds TTL)."""

    @pytest.mark.asyncio
    async def test_get_frequency_raises_when_cache_stale(
        self, mock_transport: MockTransport
    ) -> None:
        """get_frequency raises TimeoutError when cached value is older than TTL."""
        radio = IcomRadio(
            "192.168.1.100", timeout=0.05, cache_ttl_s={"freq": 10.0}, model="IC-7610"
        )
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        radio.state_cache.update_freq(7_200_000)
        # Back-date to make it stale
        radio.state_cache.freq_ts = radio.state_cache.freq_ts - 20.0

        with pytest.raises(TimeoutError):
            await radio.get_freq()

    @pytest.mark.asyncio
    async def test_get_frequency_returns_cache_within_ttl(
        self, mock_transport: MockTransport
    ) -> None:
        """get_frequency returns cached value when it is within TTL."""
        radio = IcomRadio(
            "192.168.1.100", timeout=0.05, cache_ttl_s={"freq": 10.0}, model="IC-7610"
        )
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        radio.state_cache.update_freq(7_200_000)

        freq = await radio.get_freq()
        assert freq == 7_200_000

    @pytest.mark.asyncio
    async def test_get_mode_info_raises_when_cache_stale(
        self, mock_transport: MockTransport
    ) -> None:
        """get_mode_info raises TimeoutError when cached value is older than TTL."""
        radio = IcomRadio(
            "192.168.1.100", timeout=0.05, cache_ttl_s={"mode": 10.0}, model="IC-7610"
        )
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        radio.state_cache.update_mode("CW", 2)
        radio.state_cache.mode_ts = radio.state_cache.mode_ts - 20.0

        with pytest.raises(TimeoutError):
            await radio.get_mode_info()

    @pytest.mark.asyncio
    async def test_get_mode_info_returns_cache_within_ttl(
        self, mock_transport: MockTransport
    ) -> None:
        """get_mode_info returns cached value when it is within TTL."""
        radio = IcomRadio(
            "192.168.1.100", timeout=0.05, cache_ttl_s={"mode": 10.0}, model="IC-7610"
        )
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        radio.state_cache.update_mode("CW", 2)

        mode, filt = await radio.get_mode_info()
        assert mode == Mode.CW
        assert filt == 2

    @pytest.mark.asyncio
    async def test_get_power_raises_when_cache_stale(
        self, mock_transport: MockTransport
    ) -> None:
        """get_power raises TimeoutError when cached value is older than TTL."""
        radio = IcomRadio(
            "192.168.1.100",
            timeout=0.05,
            cache_ttl_s={"rf_power": 30.0},
            model="IC-7610",
        )
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        radio.state_cache.update_rf_power(128 / 255.0)
        radio.state_cache.rf_power_ts = radio.state_cache.rf_power_ts - 60.0

        with pytest.raises(TimeoutError):
            await radio.get_rf_power()

    @pytest.mark.asyncio
    async def test_get_power_returns_cache_within_ttl(
        self, mock_transport: MockTransport
    ) -> None:
        """get_power returns cached value when it is within TTL."""
        radio = IcomRadio(
            "192.168.1.100",
            timeout=0.05,
            cache_ttl_s={"rf_power": 30.0},
            model="IC-7610",
        )
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        radio.state_cache.update_rf_power(128 / 255.0)

        level = await radio.get_rf_power()
        assert level == 128

    @pytest.mark.asyncio
    async def test_cache_ttl_s_overrides_default_per_field(
        self, mock_transport: MockTransport
    ) -> None:
        """cache_ttl_s merges with defaults, overriding individual fields."""
        # Only override freq TTL; mode/rf_power keep defaults.
        radio = IcomRadio(
            "192.168.1.100", timeout=0.05, cache_ttl_s={"freq": 1.0}, model="IC-7610"
        )
        assert radio._cache_ttl_freq == 1.0
        assert radio._cache_ttl_mode == 10.0
        assert radio._cache_ttl_rf_power == 30.0


# ---------------------------------------------------------------------------
# Issue #56: SET commands update the state cache optimistically
# ---------------------------------------------------------------------------


class TestSetCommandsLeaveStateCacheToReadbacks:
    """SET commands leave the state cache alone.

    The StateCache holds only radio readbacks, so the setters
    must not write their commanded values into it.
    """

    @pytest.mark.asyncio
    async def test_set_frequency_does_not_update_state_cache(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """set_frequency leaves the frequency cache empty."""
        mock_transport.queue_response(_ack_response())
        await radio.set_freq(21_074_000)
        assert radio.state_cache.freq_ts == 0.0

    @pytest.mark.asyncio
    async def test_set_mode_does_not_update_state_cache(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """set_mode leaves the mode cache empty."""
        await radio.set_mode(Mode.CW)
        assert radio.state_cache.mode_ts == 0.0

    @pytest.mark.asyncio
    async def test_rapid_set_frequency_does_not_block(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """Rapid consecutive set_frequency calls all complete on their ACKs."""
        for freq in [7_000_000, 7_100_000, 7_200_000]:
            # Each ACK answers its own send (MOR-4384: a frame that has not
            # left yet claims no answer).
            mock_transport.queue_response_on_send(
                mock_transport.send_seq + 1, _ack_response()
            )
            await radio.set_freq(freq)
        # The cache stays empty.
        assert radio.state_cache.freq_ts == 0.0


class TestSetterTargetsNotCached:
    """Set commands must not populate the StateCache.

    The cache holds only radio readbacks (successful ``get_*`` replies and
    CI-V transceive ingress). A ``get_*`` that times out therefore falls
    back to the last readback — never to a value a setter merely commanded.
    """

    def _make_radio(
        self,
        mock_transport: MockTransport,
        cache_ttl_s: dict[str, float] | None = None,
    ) -> IcomRadio:
        radio = IcomRadio(
            "192.168.1.100",
            timeout=0.5,
            cache_ttl_s=cache_ttl_s,
            model="IC-7610",
        )
        radio._ctrl_transport = mock_transport
        radio._civ_transport = mock_transport
        fake_connected(radio)
        observe_selected_receiver(radio, 0)
        return radio

    @pytest.mark.asyncio
    async def test_timed_out_get_returns_last_readback_not_set_target(
        self, mock_transport: MockTransport
    ) -> None:
        """A read cached F1, then set(F2), then a timed-out read returns F1."""
        radio = self._make_radio(mock_transport, {"freq": 10.0})
        mock_transport.queue_response(_freq_response(14_074_000))
        assert await radio.get_freq() == 14_074_000
        mock_transport.queue_response_on_send(
            mock_transport.send_seq + 1, _ack_response()
        )
        await radio.set_freq(14_200_000)
        assert await radio.get_freq() == 14_074_000

    @pytest.mark.asyncio
    async def test_timed_out_get_raises_without_readback(
        self, mock_transport: MockTransport
    ) -> None:
        """With no readback, set(F2) then a timed-out read raises TimeoutError."""
        radio = self._make_radio(mock_transport, {"freq": 10.0})
        mock_transport.queue_response(_ack_response())
        await radio.set_freq(14_200_000)
        with pytest.raises(TimeoutError):
            await radio.get_freq()

    @pytest.mark.asyncio
    async def test_timed_out_get_mode_returns_last_readback_not_set_target(
        self, mock_transport: MockTransport
    ) -> None:
        """A mode read cached (USB, 2), then set(CW); timed-out read keeps USB."""
        radio = self._make_radio(mock_transport, {"mode": 10.0})
        mock_transport.queue_response(_mode_response(Mode.USB, 2))
        assert await radio.get_mode_info() == (Mode.USB, 2)
        await radio.set_mode(Mode.CW)
        assert await radio.get_mode_info() == (Mode.USB, 2)

    @pytest.mark.asyncio
    async def test_timed_out_get_mode_raises_without_readback(
        self, mock_transport: MockTransport
    ) -> None:
        """With no readback, set(CW) then a timed-out read raises TimeoutError."""
        radio = self._make_radio(mock_transport, {"mode": 10.0})
        await radio.set_mode(Mode.CW)
        with pytest.raises(TimeoutError):
            await radio.get_mode_info()

    @pytest.mark.asyncio
    async def test_set_rf_power_leaves_cache_empty(
        self, mock_transport: MockTransport
    ) -> None:
        """The RF power setter never populated the cache (readback path only)."""
        radio = self._make_radio(mock_transport, {"rf_power": 30.0})
        await radio.set_rf_power(200)
        assert radio.state_cache.rf_power is None
        with pytest.raises(TimeoutError):
            await radio.get_rf_power()

    @pytest.mark.asyncio
    async def test_readback_after_set_is_cached(
        self, mock_transport: MockTransport
    ) -> None:
        """A successful readback after a set is cached as before."""
        radio = self._make_radio(mock_transport, {"freq": 10.0})
        mock_transport.queue_response(_ack_response())
        await radio.set_freq(14_200_000)
        assert radio.state_cache.freq_ts == 0.0
        mock_transport.queue_response(_freq_response(14_074_000))
        assert await radio.get_freq() == 14_074_000
        assert radio.state_cache.freq == 14_074_000

    @pytest.mark.asyncio
    async def test_transceive_ingress_updates_cache(
        self, mock_transport: MockTransport
    ) -> None:
        """Unsolicited CI-V transceive frames still update the cache."""
        radio = self._make_radio(mock_transport)
        radio._update_state_cache_from_frame(
            CivFrame(
                to_addr=CONTROLLER_ADDR,
                from_addr=IC_7610_ADDR,
                command=0x00,
                data=bcd_encode(14_200_000),
            )
        )
        assert radio.state_cache.freq == 14_200_000
        radio._update_state_cache_from_frame(
            CivFrame(
                to_addr=CONTROLLER_ADDR,
                from_addr=IC_7610_ADDR,
                command=0x01,
                data=bytes([Mode.CW, 0x01]),
            )
        )
        assert radio.state_cache.mode == "CW"


class TestDspLevelParity:
    """Test high-level DSP/level parity methods."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "sub", "value", "receiver"),
        [
            ("get_apf_type_level", 0x05, 90, 1),
            ("get_nr_level", 0x06, 91, 1),
            ("get_pbt_inner", 0x07, 92, 1),
            ("get_pbt_outer", 0x08, 93, 1),
            ("get_notch_filter", 0x0D, 96, 1),
            ("get_notch_filter", 0x0D, 97, 0),
            ("get_nb_level", 0x12, 94, 1),
            ("get_digisel_shift", 0x13, 95, 1),
        ],
    )
    async def test_get_cmd29_dsp_level(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        sub: int,
        value: int,
        receiver: int,
    ) -> None:
        mock_transport.queue_response(_level_response(sub, value, receiver=receiver))

        method = getattr(radio, method_name)
        assert await method(receiver=receiver) == value

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "sub", "value"),
        [
            ("get_mic_gain", 0x0B, 101),
            ("get_compressor_level", 0x0E, 103),
            ("get_break_in_delay", 0x0F, 104),
            ("get_drive_gain", 0x14, 105),
            ("get_monitor_gain", 0x15, 106),
            ("get_vox_gain", 0x16, 107),
            ("get_anti_vox_gain", 0x17, 108),
        ],
    )
    async def test_get_direct_dsp_level(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        sub: int,
        value: int,
    ) -> None:
        mock_transport.queue_response(_level_response(sub, value))

        method = getattr(radio, method_name)
        assert await method() == value

    @pytest.mark.asyncio
    async def test_get_cw_pitch_converts_raw_level(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_level_response(0x09, 128))
        assert await radio.get_cw_pitch() == 600

    @pytest.mark.asyncio
    async def test_get_key_speed_converts_raw_level(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_level_response(0x0C, 146))
        assert await radio.get_key_speed() == 30

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "prefix", "payload", "expected"),
        [
            ("get_ref_adjust", b"\x00\x70", b"\x05\x11", 511),
            ("get_dash_ratio", b"\x02\x28", b"\x45", 45),
            ("get_nb_depth", b"\x02\x90", b"\x09", 9),
            ("get_nb_width", b"\x02\x91", b"\x02\x55", 255),
        ],
    )
    async def test_get_ctl_mem_dsp_level(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        prefix: bytes,
        payload: bytes,
        expected: int,
    ) -> None:
        mock_transport.queue_response(_ctl_mem_response(0x05, payload, prefix=prefix))

        method = getattr(radio, method_name)
        assert await method() == expected

    @pytest.mark.asyncio
    async def test_get_af_mute_reads_bool(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_ctl_mem_response(0x09, b"\x01", receiver=1))
        assert await radio.get_af_mute(receiver=1) is True

    @pytest.mark.asyncio
    async def test_set_cw_pitch_sends_scaled_level(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_cw_pitch(600)
        sent = mock_transport.sent_packets[-1]
        assert b"\x14\x09\x01\x28\xfd" in sent

    @pytest.mark.asyncio
    async def test_set_cw_pitch_sends_the_origin_main_frame_bytes(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        # 600 Hz encodes through the IC-7610 profile's 300-900 Hz ceil band
        # to level 128 (ceil(127.5)); the full frame is byte for byte the
        # FE FE 98 E0 14 09 01 28 FD that origin/main sent for this call
        # (pinned by the substring assertion in the test above, unchanged).
        await radio.set_cw_pitch(600)
        assert mock_transport.sent_packets[-1].endswith(
            b"\xfe\xfe\x98\xe0\x14\x09\x01\x28\xfd"
        )

    @pytest.mark.asyncio
    async def test_x6200_set_cw_pitch_sends_level_255_at_1200_hz(
        self, mock_transport: MockTransport
    ) -> None:
        # rigs/x6200.toml [controls.cw_pitch] declares the 400-1200 Hz band
        # (Radioddity X6200 CI-V V1.0.6 p.6: 0=400Hz, 255=1200Hz), so
        # 1200 Hz encodes to level 255 -> BCD 02 55 on the X6200 address.
        radio = IcomRadio("192.168.1.100", model="X6200")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        await radio.set_cw_pitch(1200)
        assert mock_transport.sent_packets[-1].endswith(
            b"\xfe\xfe\xa4\xe0\x14\x09\x02\x55\xfd"
        )
        radio._connected = False

    @pytest.mark.asyncio
    async def test_set_key_speed_sends_scaled_level(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_key_speed(30)
        sent = mock_transport.sent_packets[-1]
        assert b"\x14\x0c\x01\x46\xfd" in sent

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "value", "expected_tail"),
        [
            ("set_apf_type_level", 120, b"\x29\x01\x14\x05\x01\x20\xfd"),
            ("set_nr_level", 121, b"\x29\x01\x14\x06\x01\x21\xfd"),
            ("set_pbt_inner", 122, b"\x29\x01\x14\x07\x01\x22\xfd"),
            ("set_pbt_outer", 123, b"\x29\x01\x14\x08\x01\x23\xfd"),
            ("set_notch_filter", 131, b"\x29\x01\x14\x0d\x01\x31\xfd"),
            ("set_nb_level", 124, b"\x29\x01\x14\x12\x01\x24\xfd"),
            ("set_digisel_shift", 125, b"\x29\x01\x14\x13\x01\x25\xfd"),
        ],
    )
    async def test_set_cmd29_dsp_level(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        value: int,
        expected_tail: bytes,
    ) -> None:
        method = getattr(radio, method_name)
        await method(value, receiver=1)
        assert mock_transport.sent_packets[-1].endswith(expected_tail)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "value", "expected_tail"),
        [
            ("set_mic_gain", 130, b"\x14\x0b\x01\x30\xfd"),
            ("set_notch_filter", 131, b"\x14\x0d\x01\x31\xfd"),
            ("set_compressor_level", 132, b"\x14\x0e\x01\x32\xfd"),
            ("set_break_in_delay", 133, b"\x14\x0f\x01\x33\xfd"),
            ("set_drive_gain", 134, b"\x14\x14\x01\x34\xfd"),
            ("set_monitor_gain", 135, b"\x14\x15\x01\x35\xfd"),
            ("set_vox_gain", 136, b"\x14\x16\x01\x36\xfd"),
            ("set_anti_vox_gain", 137, b"\x14\x17\x01\x37\xfd"),
        ],
    )
    async def test_set_direct_dsp_level(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        value: int,
        expected_tail: bytes,
    ) -> None:
        method = getattr(radio, method_name)
        await method(value)
        assert mock_transport.sent_packets[-1].endswith(expected_tail)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "value", "expected_tail"),
        [
            ("set_ref_adjust", 511, b"\x1a\x05\x00\x70\x05\x11\xfd"),
            ("set_dash_ratio", 45, b"\x1a\x05\x02\x28\x45\xfd"),
            ("set_nb_depth", 9, b"\x1a\x05\x02\x90\x09\xfd"),
            ("set_nb_width", 255, b"\x1a\x05\x02\x91\x02\x55\xfd"),
        ],
    )
    async def test_set_ctl_mem_dsp_level(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        value: int,
        expected_tail: bytes,
    ) -> None:
        method = getattr(radio, method_name)
        await method(value)
        assert mock_transport.sent_packets[-1].endswith(expected_tail)

    @pytest.mark.asyncio
    async def test_set_af_mute_sends_cmd29_bool(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_af_mute(True, receiver=1)
        assert mock_transport.sent_packets[-1].endswith(b"\x29\x01\x1a\x09\x01\xfd")

    @pytest.mark.asyncio
    async def test_set_data_mode_sub_receiver_plain_when_no_cmd29_route(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        # IC-7610 profile omits 0x1A 0x06 from cmd29 (wfview Command29=false):
        # SUB DATA mode is a plain 0x1A 0x06 while SUB is the selected
        # receiver, and refused otherwise (MOR-3591).
        with pytest.raises(ReceiverNotSelectedError):
            await radio.set_data_mode(3, receiver=1)
        assert mock_transport.sent_packets == []
        observe_selected_receiver(radio, 1)
        mock_transport.queue_response(_ack_response())
        await radio.set_data_mode(3, receiver=1)
        assert len(mock_transport.sent_packets) == 1
        assert mock_transport.sent_packets[-1].endswith(b"\x1a\x06\x03\xfd")

    @pytest.mark.asyncio
    async def test_set_cw_pitch_rejects_out_of_range(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        with pytest.raises(ValueError, match="300-900"):
            await radio.set_cw_pitch(299)

    @pytest.mark.asyncio
    async def test_set_key_speed_rejects_out_of_range(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        with pytest.raises(ValueError, match="6-48"):
            await radio.set_key_speed(49)

    @pytest.mark.asyncio
    async def test_set_ref_adjust_rejects_out_of_range(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        with pytest.raises(ValueError, match="0-511"):
            await radio.set_ref_adjust(512)

    @pytest.mark.asyncio
    async def test_set_nb_width_rejects_out_of_range(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        with pytest.raises(ValueError, match="0-255"):
            await radio.set_nb_width(256)


class TestNbDepthWidthPollerDispatch:
    """Poller-level NB depth/width SET against the REAL IcomRadio signature.

    NB depth/width are GLOBAL menu items (0x1A 05 02 90 / 0x1A 05 02 91),
    so ``IcomRadio.set_nb_depth``/``set_nb_width`` take ``(self, value)`` with
    no ``receiver`` parameter (unlike per-receiver ``set_nb_level``). The
    poller's ``_execute`` must therefore call them WITHOUT ``receiver``.
    Driving the real radio (not an arg-swallowing AsyncMock) catches the
    ``TypeError`` that previously silenced these sliders (MOR-491).
    """

    @pytest.mark.asyncio
    async def test_execute_set_nb_depth_sends_global_frame(
        self, mock_transport: MockTransport
    ) -> None:
        from rigplane.core.state_pipeline_contracts import FieldPath
        from rigplane.core.state_store import StateStore
        from rigplane.web.radio_poller import (
            CommandQueue,
            RadioPoller,
            SetNbDepth,
        )

        # Post-set write-through readback (MOR-491-B): the radio reports back
        # depth=4 even though 5 was sent (clamp/quantization). The web state
        # must reflect the radio's REAL value, not the sent value. The readback
        # response is released only after the GET send (send #2) so the
        # fire-and-forget SET (send #1) does not consume it.
        radio = IcomRadio("192.168.1.100", timeout=0.5, model="IC-7610")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        mock_transport.queue_response_on_send(
            2, _ctl_mem_response(0x05, b"\x04", prefix=b"\x02\x90")
        )
        store = StateStore()
        poller = RadioPoller(radio, CommandQueue(), state_store=store)
        await poller._execute(SetNbDepth(level=5, receiver=0))  # noqa: SLF001
        radio._connected = False
        assert any(
            pkt.endswith(b"\x1a\x05\x02\x90\x05\xfd")
            for pkt in mock_transport.sent_packets
        )
        assert (
            store.snapshot()
            .field(FieldPath.global_("operator_controls", "nb_depth"))
            .value
            == 4
        )

    @pytest.mark.asyncio
    async def test_execute_set_nb_width_sends_global_frame(
        self, mock_transport: MockTransport
    ) -> None:
        from rigplane.core.state_pipeline_contracts import FieldPath
        from rigplane.core.state_store import StateStore
        from rigplane.web.radio_poller import (
            CommandQueue,
            RadioPoller,
            SetNbWidth,
        )

        # Post-set write-through readback (MOR-491-B): radio reports 200 even
        # though 255 was sent. The web state reflects the radio's real value.
        # Release the readback response only after the GET send (send #2).
        radio = IcomRadio("192.168.1.100", timeout=0.5, model="IC-7610")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        mock_transport.queue_response_on_send(
            2, _ctl_mem_response(0x05, b"\x02\x00", prefix=b"\x02\x91")
        )
        store = StateStore()
        poller = RadioPoller(radio, CommandQueue(), state_store=store)
        await poller._execute(SetNbWidth(level=255, receiver=0))  # noqa: SLF001
        radio._connected = False
        assert any(
            pkt.endswith(b"\x1a\x05\x02\x91\x02\x55\xfd")
            for pkt in mock_transport.sent_packets
        )
        assert (
            store.snapshot()
            .field(FieldPath.global_("operator_controls", "nb_width"))
            .value
            == 200
        )


class TestOperatorToggleParity:
    """Test high-level operator toggle/status parity methods."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "response", "expected"),
        [
            (
                "get_s_meter_sql_status",
                _meter_status_response(0x01, 0x01, receiver=1),
                True,
            ),
            ("get_overflow_status", _meter_status_response(0x07, 0x01), True),
            ("get_auto_notch", _function_response(0x41, b"\x01", receiver=1), True),
            ("get_compressor", _function_response(0x44, b"\x01"), True),
            ("get_monitor", _function_response(0x45, b"\x01"), True),
            ("get_vox", _function_response(0x46, b"\x01"), True),
            ("get_manual_notch", _function_response(0x48, b"\x01", receiver=1), True),
            (
                "get_twin_peak_filter",
                _function_response(0x4F, b"\x01", receiver=1),
                True,
            ),
            ("get_dial_lock", _function_response(0x50, b"\x01"), True),
        ],
    )
    async def test_get_bool_operator_toggle(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        response: bytes,
        expected: bool,
    ) -> None:
        mock_transport.queue_response(response)

        method = getattr(radio, method_name)
        kwargs = (
            {"receiver": 1}
            if method_name
            in {
                "get_s_meter_sql_status",
                "get_auto_notch",
                "get_manual_notch",
                "get_twin_peak_filter",
            }
            else {}
        )
        assert await method(**kwargs) is expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "response", "expected"),
        [
            (
                "get_agc",
                # MOR-1537: IC-7610 declares a cmd29 route for 0x16/0x12, so
                # get_agc(receiver=0) now wraps (previously it derived
                # command29 from receiver != MAIN and never wrapped MAIN).
                _function_response(0x12, b"\x03", receiver=0),
                AgcMode.SLOW,
            ),
            (
                "get_audio_peak_filter",
                _function_response(0x32, b"\x02", receiver=1),
                AudioPeakFilter.MID,
            ),
            ("get_break_in", _function_response(0x47, b"\x02"), BreakInMode.FULL),
            (
                "get_filter_shape",
                _function_response(0x56, b"\x01", receiver=1),
                FilterShape.SOFT,
            ),
            (
                "get_ssb_tx_bandwidth",
                _function_response(0x58, b"\x02"),
                SsbTxBandwidth.NAR,
            ),
        ],
    )
    async def test_get_enum_operator_toggle(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        response: bytes,
        expected: object,
    ) -> None:
        mock_transport.queue_response(response)

        method = getattr(radio, method_name)
        kwargs = (
            {"receiver": 1}
            if method_name in {"get_audio_peak_filter", "get_filter_shape"}
            else {}
        )
        assert await method(**kwargs) == expected


class TestTransceiverStatusParity:
    """Test high-level transceiver status parity methods."""

    @pytest.mark.asyncio
    async def test_get_band_edge_freq(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(
            _wrap_civ_in_udp(
                build_civ_frame(
                    CONTROLLER_ADDR,
                    IC_7610_ADDR,
                    0x02,
                    data=bcd_encode(14_074_000),
                )
            )
        )
        assert await radio.get_band_edge_freq() == 14_074_000

    @pytest.mark.asyncio
    async def test_get_various_squelch(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        mock_transport.queue_response(_meter_status_response(0x05, 0x01, receiver=1))
        assert await radio.get_various_squelch(receiver=1) is True

    @pytest.mark.asyncio
    async def test_get_agc_time_constant_reads_single_byte_bcd(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
    ) -> None:
        mock_transport.queue_response(_ctl_mem_response(0x04, b"\x13", receiver=1))
        assert await radio.get_agc_time_constant(receiver=1) == 13

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "value", "kwargs", "expected_tail"),
        [
            ("set_agc", AgcMode.MID, {}, b"\x16\x12\x02\xfd"),
            (
                "set_audio_peak_filter",
                AudioPeakFilter.NAR,
                {"receiver": 1},
                b"\x29\x01\x16\x32\x03\xfd",
            ),
            ("set_auto_notch", True, {"receiver": 1}, b"\x29\x01\x16\x41\x01\xfd"),
            ("set_compressor", True, {}, b"\x16\x44\x01\xfd"),
            ("set_monitor", False, {}, b"\x16\x45\x00\xfd"),
            ("set_vox", True, {}, b"\x16\x46\x01\xfd"),
            ("set_break_in", BreakInMode.SEMI, {}, b"\x16\x47\x01\xfd"),
            ("set_manual_notch", True, {"receiver": 1}, b"\x29\x01\x16\x48\x01\xfd"),
            (
                "set_twin_peak_filter",
                False,
                {"receiver": 1},
                b"\x29\x01\x16\x4f\x00\xfd",
            ),
            ("set_dial_lock", True, {}, b"\x16\x50\x01\xfd"),
            (
                "set_filter_shape",
                FilterShape.SHARP,
                {"receiver": 1},
                b"\x29\x01\x16\x56\x00\xfd",
            ),
            (
                "set_ssb_tx_bandwidth",
                SsbTxBandwidth.MID,
                {},
                b"\x16\x58\x01\xfd",
            ),
            (
                "set_agc_time_constant",
                13,
                {"receiver": 1},
                b"\x29\x01\x1a\x04\x13\xfd",
            ),
        ],
    )
    async def test_set_operator_toggle(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        value: object,
        kwargs: dict[str, int],
        expected_tail: bytes,
    ) -> None:
        method = getattr(radio, method_name)
        await method(value, **kwargs)
        assert mock_transport.sent_packets[-1].endswith(expected_tail)


class TestAgcDomainValidation:
    """MOR-1522: the AGC mode domain is profile data, not a universal enum.

    IC-7300/IC-7610 declare FAST/MID/SLOW only (no OFF); the X6200 declares
    OFF/FAST/SLOW/AUTO. ``set_agc`` must accept exactly what the profile
    declares for that radio and reject anything else with a visible error,
    not a silent write of an illegal byte.
    """

    @pytest.mark.asyncio
    async def test_ic7300_rejects_off_not_in_its_domain(
        self, mock_transport: MockTransport
    ) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7300")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        with pytest.raises(ValueError, match=r"AGC mode must be one of"):
            await radio.set_agc(0)
        assert mock_transport.sent_packets == []
        radio._connected = False

    @pytest.mark.asyncio
    async def test_ic7300_accepts_its_declared_domain(
        self, mock_transport: MockTransport
    ) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7300")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        for legal in (1, 2, 3):
            await radio.set_agc(legal)
        assert len(mock_transport.sent_packets) == 3
        radio._connected = False

    @pytest.mark.asyncio
    async def test_x6200_accepts_declared_off_that_ic7300_lacks(
        self, mock_transport: MockTransport
    ) -> None:
        """The X6200's declared OFF=0 must not be rejected just because it
        falls outside the IC-7610 ``AgcMode`` enum (FAST=1/MID=2/SLOW=3)."""
        radio = IcomRadio("192.168.1.100", model="X6200")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        await radio.set_agc(0)
        assert mock_transport.sent_packets[-1].endswith(b"\x16\x12\x00\xfd")
        radio._connected = False

    @pytest.mark.asyncio
    async def test_x6200_rejects_value_outside_its_declared_domain(
        self, mock_transport: MockTransport
    ) -> None:
        radio = IcomRadio("192.168.1.100", model="X6200")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        with pytest.raises(ValueError, match=r"AGC mode must be one of"):
            await radio.set_agc(9)
        assert mock_transport.sent_packets == []
        radio._connected = False


_X6200_ADDR = 0xA4


def _x6200_function_response(sub: int, payload: bytes) -> bytes:
    """Build a plain (no cmd29) CI-V 0x16 response from an X6200.

    X6200 declares no ``[cmd29]`` routes, so its responses (unlike the
    IC-7610 fixture's) come from ``civ_addr = 0xA4``, not ``IC_7610_ADDR``
    — the receive path drops any frame whose ``from_addr`` doesn't match
    the connected radio's own address.
    """
    civ = build_civ_frame(CONTROLLER_ADDR, _X6200_ADDR, 0x16, sub=sub, data=payload)
    return _wrap_civ_in_udp(civ)


class TestAgcReadPath:
    """MOR-1529: ``get_agc`` must not cast the read value through the
    IC-7610-shaped ``AgcMode`` enum (FAST=1/MID=2/SLOW=3).

    The X6200 declares a different domain (OFF=0/FAST=1/SLOW=2/AUTO=3) —
    ``AgcMode(0)`` raises ``ValueError`` (0 is not a member) and
    ``AgcMode(2)``/``AgcMode(3)`` silently mislabel X6200's SLOW/AUTO as the
    IC-7610's MID/SLOW. The fix returns the raw profile-validated int;
    label mapping is data-side (``[agc].labels``), not a hardcoded enum cast.
    """

    @pytest.mark.asyncio
    async def test_x6200_reports_declared_off_without_raising(
        self, mock_transport: MockTransport
    ) -> None:
        """AgcMode has no OFF member — casting X6200's real OFF=0 reading
        through it would raise, even though OFF is a legal X6200 value."""
        radio = IcomRadio("192.168.1.100", model="X6200")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        mock_transport.queue_response(_x6200_function_response(0x12, b"\x00"))
        assert await radio.get_agc() == 0
        radio._connected = False

    @pytest.mark.asyncio
    async def test_x6200_reports_declared_auto_as_plain_int_not_mislabeled(
        self, mock_transport: MockTransport
    ) -> None:
        """X6200 index 3 means AUTO, not the IC-7610's SLOW — the return
        must be the raw int 3, not an ``AgcMode.SLOW`` enum member (whose
        ``.name`` would present the wrong label downstream)."""
        radio = IcomRadio("192.168.1.100", model="X6200")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        mock_transport.queue_response(_x6200_function_response(0x12, b"\x03"))
        result = await radio.get_agc()
        assert result == 3
        assert type(result) is int
        radio._connected = False

    @pytest.mark.asyncio
    async def test_x6200_rejects_reading_outside_its_declared_domain(
        self, mock_transport: MockTransport
    ) -> None:
        """A raw value the radio reports that falls outside the profile's
        declared ``[agc] modes`` must raise, not be silently returned."""
        radio = IcomRadio("192.168.1.100", model="X6200")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        mock_transport.queue_response(_x6200_function_response(0x12, b"\x09"))
        with pytest.raises(ValueError, match=r"AGC mode.*not in declared domain"):
            await radio.get_agc()
        radio._connected = False


class TestPreampDomainValidation:
    """MOR-1523: the preamp level domain is profile data, not a universal
    3-state enum.

    IC-7300 declares OFF/P.AMP1/P.AMP2 (0/1/2); the X6200 only declares
    OFF/P.AMP1 (0/1) — it has no second preamp stage. ``set_preamp`` must
    accept exactly what the profile declares for that radio and reject
    anything else with a visible error, not a silent write of an illegal
    byte (mirrors MOR-1522's ``set_agc`` fix).
    """

    @pytest.mark.asyncio
    async def test_ic7300_rejects_value_outside_its_declared_domain(
        self, mock_transport: MockTransport
    ) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7300")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        with pytest.raises(ValueError, match=r"Preamp level must be one of"):
            await radio.set_preamp(3)
        assert mock_transport.sent_packets == []
        radio._connected = False

    @pytest.mark.asyncio
    async def test_ic7300_accepts_its_declared_domain(
        self, mock_transport: MockTransport
    ) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7300")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        for legal in (0, 1, 2):
            await radio.set_preamp(legal)
        assert len(mock_transport.sent_packets) == 3
        radio._connected = False

    @pytest.mark.asyncio
    async def test_x6200_accepts_its_declared_domain(
        self, mock_transport: MockTransport
    ) -> None:
        radio = IcomRadio("192.168.1.100", model="X6200")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        await radio.set_preamp(1)
        assert mock_transport.sent_packets[-1].endswith(b"\x16\x02\x01\xfd")
        radio._connected = False

    @pytest.mark.asyncio
    async def test_x6200_rejects_second_preamp_stage_that_ic7300_has(
        self, mock_transport: MockTransport
    ) -> None:
        """The X6200 has no P.AMP2 hardware stage — its declared domain is
        [0, 1], unlike IC-7300's [0, 1, 2]. Level 2 must be rejected."""
        radio = IcomRadio("192.168.1.100", model="X6200")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        with pytest.raises(ValueError, match=r"Preamp level must be one of"):
            await radio.set_preamp(2)
        assert mock_transport.sent_packets == []
        radio._connected = False


class TestBreakInModeRoundTrip:
    """Issue #1100 — CwControlCapable.get_break_in/set_break_in type contract.

    Both Icom and Yaesu backends must agree on the :class:`BreakInMode`
    enum return type. Icom exposes the full 3-state enum; Yaesu maps
    ``False`` ↔ ``OFF`` and ``True`` ↔ ``SEMI`` while keeping
    bool-compatibility at runtime (``IntEnum``).
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            (b"\x00", BreakInMode.OFF),
            (b"\x01", BreakInMode.SEMI),
            (b"\x02", BreakInMode.FULL),
        ],
    )
    async def test_icom_get_break_in_returns_enum(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        payload: bytes,
        expected: BreakInMode,
    ) -> None:
        mock_transport.queue_response(_function_response(0x47, payload))
        result = await radio.get_break_in()
        assert result == expected
        assert isinstance(result, BreakInMode)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("value", "expected_byte"),
        [
            (BreakInMode.OFF, 0x00),
            (BreakInMode.SEMI, 0x01),
            (BreakInMode.FULL, 0x02),
            (0, 0x00),
            (1, 0x01),
            (2, 0x02),
        ],
    )
    async def test_icom_set_break_in_accepts_int_or_enum(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        value: BreakInMode | int,
        expected_byte: int,
    ) -> None:
        await radio.set_break_in(value)
        assert mock_transport.sent_packets[-1].endswith(
            bytes([0x16, 0x47, expected_byte, 0xFD])
        )


class TestBreakInDomainValidation:
    """MOR-1534: the break-in domain is profile data, not a universal enum.

    Unlike set_agc/set_preamp (MOR-1522/MOR-1523), a MISSING domain here is
    NOT permissive — X6100/X6200 advertise the ``break_in`` capability but
    have no trustworthy in-repo value-domain source (see the
    rigs/x6100.toml / rigs/x6200.toml [capabilities] notes), so
    ``set_break_in`` must refuse rather than guess.
    """

    @pytest.mark.asyncio
    async def test_ic7610_accepts_its_declared_domain(
        self, mock_transport: MockTransport
    ) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        for legal in (0, 1, 2):
            await radio.set_break_in(legal)
        assert len(mock_transport.sent_packets) == 3
        radio._connected = False

    @pytest.mark.asyncio
    async def test_ic7610_rejects_value_outside_its_domain(
        self, mock_transport: MockTransport
    ) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        with pytest.raises(ValueError, match=r"Break-in mode must be one of"):
            await radio.set_break_in(9)
        assert mock_transport.sent_packets == []
        radio._connected = False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("model", ["X6100", "X6200"])
    async def test_no_domain_declared_fails_loud_not_permissive(
        self, mock_transport: MockTransport, model: str
    ) -> None:
        """X6100/X6200 declare the break_in capability but no domain — this
        must NOT silently pass any value through (contrast with set_agc's
        permissive-when-absent behavior for genuinely capability-absent
        radios)."""
        radio = IcomRadio("192.168.1.100", model=model)
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        with pytest.raises(ValueError, match=r"No break-in value domain declared"):
            await radio.set_break_in(0)
        assert mock_transport.sent_packets == []
        radio._connected = False


class TestManualNotchWidthDomainValidation:
    """MOR-1534: [notch] width_values was declared in TOML but never
    parsed/validated — set_manual_notch_width had ZERO domain checking."""

    @pytest.mark.asyncio
    async def test_ic7610_accepts_its_declared_domain(
        self, mock_transport: MockTransport
    ) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        for legal in (0, 1, 2):
            await radio.set_manual_notch_width(legal)
        assert len(mock_transport.sent_packets) == 3
        radio._connected = False

    @pytest.mark.asyncio
    async def test_ic7610_rejects_value_outside_its_domain(
        self, mock_transport: MockTransport
    ) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        with pytest.raises(ValueError, match=r"Manual notch width must be one of"):
            await radio.set_manual_notch_width(9)
        assert mock_transport.sent_packets == []
        radio._connected = False

    @pytest.mark.asyncio
    async def test_x6200_refuses_undeclared_manual_notch_width(
        self, mock_transport: MockTransport
    ) -> None:
        """Superseded by MOR-2008 batch 3's dsp.py migration.

        Before batch 3, ``set_manual_notch_width`` had a hardcoded
        fallback that ignored ``rigs/*.toml`` declarations entirely, so
        this test pinned "permissive pass-through" as the value-domain
        story: X6200 declares no ``[notch] width_values`` domain, so the
        *value* 1 was never rejected, and the builder still sent
        whatever opcode (``0x16 0x57``) the fallback hardcoded --
        confirmed-correct on no evidence either way
        (docs/validation/cat-audits/x6200.md's own "Closing evidence"
        note: a live ``0x16 0x57`` GET/SET capture would settle it, and
        the X6200 unit was destroyed 2026-08-11 before one could be
        taken). Once the bound command map (MOR-2006) makes the
        fallback dead, sending an opcode nobody has confirmed is exactly
        what D1's state 3 exists to stop: ``rigs/x6200.toml`` declares
        ``get_/set_manual_notch_width`` neither present nor absent, so
        the call now refuses with ``CommandError`` instead of guessing
        -- a correction, not a regression, same principle as this
        module's own ``TestFilterShapeDomainValidation``-adjacent D1
        refusals elsewhere in this migration series.
        """
        radio = IcomRadio("192.168.1.100", model="X6200")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        with pytest.raises(CommandError, match="not declared"):
            await radio.set_manual_notch_width(1)
        assert mock_transport.sent_packets == []
        radio._connected = False


class TestFilterShapeDomainValidation:
    """MOR-1534: filter_shape had NO TOML domain at all before this ticket;
    set_filter_shape cast every value through the hardcoded IC-7610
    ``FilterShape`` enum instead of a profile-declared domain."""

    @pytest.mark.asyncio
    async def test_ic7610_accepts_its_declared_domain(
        self, mock_transport: MockTransport
    ) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        for legal in (0, 1):
            await radio.set_filter_shape(legal)
        assert len(mock_transport.sent_packets) == 2
        radio._connected = False

    @pytest.mark.asyncio
    async def test_ic7610_rejects_value_outside_its_domain(
        self, mock_transport: MockTransport
    ) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        with pytest.raises(ValueError, match=r"Filter shape must be one of"):
            await radio.set_filter_shape(9)
        assert mock_transport.sent_packets == []
        radio._connected = False


class TestSsbTxBandwidthDomainValidation:
    """MOR-1534: [ssb_tx_bw] values was declared in TOML but never parsed;
    set_ssb_tx_bandwidth cast every value through the hardcoded IC-7610
    ``SsbTxBandwidth`` enum instead."""

    @pytest.mark.asyncio
    async def test_ic7610_accepts_its_declared_domain(
        self, mock_transport: MockTransport
    ) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        for legal in (0, 1, 2):
            await radio.set_ssb_tx_bandwidth(legal)
        assert len(mock_transport.sent_packets) == 3
        radio._connected = False

    @pytest.mark.asyncio
    async def test_ic7610_rejects_value_outside_its_domain(
        self, mock_transport: MockTransport
    ) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        radio._civ_transport = mock_transport
        radio._ctrl_transport = mock_transport
        radio._connected = True
        observe_selected_receiver(radio, 0)
        with pytest.raises(ValueError, match=r"SSB TX bandwidth must be one of"):
            await radio.set_ssb_tx_bandwidth(9)
        assert mock_transport.sent_packets == []
        radio._connected = False


# IC-7300's CI-V address (RadioModel(name="IC-7300", civ_addr=148)), used
# below in place of the module's own IC_7610_ADDR -- see
# TestToneTsqlParity's docstring for why.
_IC_7300_ADDR = 0x94


def _function_response_ic7300(sub: int, payload: bytes) -> bytes:
    """``_function_response`` above, but from IC-7300 rather than IC-7610,
    and always plain (never cmd29-wrapped): ``rigs/ic7300.toml`` declares
    "single receiver, no cmd29" outright, so a real IC-7300 never sends a
    cmd29 envelope at all, receiver argument or not.

    A local copy rather than an added parameter on the shared helper:
    every other caller of ``_function_response`` in this file targets the
    module's own IC-7610 ``radio`` fixture, so widening it would be an
    unused knob everywhere except here.
    """
    civ = build_civ_frame(CONTROLLER_ADDR, _IC_7300_ADDR, 0x16, sub=sub, data=payload)
    return _wrap_civ_in_udp(civ)


class TestToneTsqlParity:
    """Test high-level tone/TSQL parity methods (#134).

    Uses IC-7300, not the module's default IC-7610 ``radio`` fixture:
    ``rigs/ic7610.toml`` documents (MOR-660/661/682, re-checked at D2
    MOR-2017) that IC-7610 does not declare the repeater-tone/TSQL/
    tone-freq/TSQL-freq family at all -- a live-bench readback found the
    pre-migration hardcoded fallback's bytes decoded to garbage on this
    radio. Before MOR-2008 batch 2, the module's default fixture still
    built and sent those wrong bytes regardless; now it raises
    ``CommandError`` (D1 refusal) instead, so this class's own premise
    (these four method pairs succeed and round-trip on the fixture they
    are handed) needs a profile that actually declares the family.
    IC-7300 declares byte-identical ``[0x16/0x1B, sub]`` tuples for it
    (verified against the pre-migration fallback).

    No ``receiver=1`` (SUB) cases here any more, unlike before this
    migration: IC-7300 is single-receiver (``rigs/ic7300.toml``:
    "single receiver, no cmd29"), so it cannot stand in for the
    cmd29-wrapped dual-receiver shape the old parametrize cases pinned.
    That shape was never actually valid on any *declaring* radio --
    IC-7610 (dual-RX, cmd29-capable) was the only one, and it turns out
    not to declare this family at all; the only dual-RX profile that does
    (IC-9700) has no cmd29 routes for it either, and reaches SUB through
    the VFO-select fallback instead -- already fully exercised by
    ``TestToneTsqlDualRxCmd29Guard`` immediately below, which this class
    does not need to duplicate.
    """

    @pytest.fixture
    def radio(self, mock_transport: MockTransport):
        r = IcomRadio(
            "192.168.1.104", timeout=2.0, model="IC-7300"
        )  # MOR-2121: was 0.05, see radio() fixture above
        r._civ_transport = mock_transport
        r._ctrl_transport = mock_transport
        r._connected = True
        observe_selected_receiver(r, 0)
        yield r
        r._connected = False  # reset _conn_state so __del__ stays quiet

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "sub", "payload", "expected"),
        [
            ("get_repeater_tone", 0x42, b"\x01", True),
            ("get_repeater_tone", 0x42, b"\x00", False),
            ("get_repeater_tsql", 0x43, b"\x01", True),
            ("get_repeater_tsql", 0x43, b"\x00", False),
        ],
    )
    async def test_get_repeater_toggle(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        sub: int,
        payload: bytes,
        expected: bool,
    ) -> None:
        mock_transport.queue_response(_function_response_ic7300(sub, payload))
        result = await getattr(radio, method_name)()
        assert result is expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "value", "expected_tail"),
        [
            ("set_repeater_tone", True, b"\x16\x42\x01\xfd"),
            ("set_repeater_tone", False, b"\x16\x42\x00\xfd"),
            ("set_repeater_tsql", True, b"\x16\x43\x01\xfd"),
            ("set_repeater_tsql", False, b"\x16\x43\x00\xfd"),
        ],
    )
    async def test_set_repeater_toggle(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        value: bool,
        expected_tail: bytes,
    ) -> None:
        await getattr(radio, method_name)(value)
        assert mock_transport.sent_packets[-1].endswith(expected_tail)

    @pytest.mark.asyncio
    async def test_get_tone_freq(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        # 88.5 Hz -- MOR-2091, see tests/test_tone_tsql.py's _BCD_TABLE.
        civ = build_civ_frame(
            CONTROLLER_ADDR,
            _IC_7300_ADDR,
            0x1B,
            sub=0x00,
            data=bytes([0x00, 0x08, 0x85]),
        )
        mock_transport.queue_response(_wrap_civ_in_udp(civ))
        assert await radio.get_tone_freq() == 8850

    @pytest.mark.asyncio
    async def test_get_tsql_freq(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        # 110.9 Hz -- MOR-2091, see tests/test_tone_tsql.py's _BCD_TABLE.
        civ = build_civ_frame(
            CONTROLLER_ADDR,
            _IC_7300_ADDR,
            0x1B,
            sub=0x01,
            data=bytes([0x00, 0x11, 0x09]),
        )
        mock_transport.queue_response(_wrap_civ_in_udp(civ))
        assert await radio.get_tsql_freq() == 11090

    @pytest.mark.asyncio
    async def test_set_tone_freq(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_tone_freq(8850)
        # plain (no cmd29 -- IC-7300 has none) + 0x1B + 0x00 + BCD(88.5) + FD
        assert mock_transport.sent_packets[-1].endswith(b"\x1b\x00\x00\x08\x85\xfd")

    @pytest.mark.asyncio
    async def test_set_tsql_freq(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        await radio.set_tsql_freq(11090)
        assert mock_transport.sent_packets[-1].endswith(b"\x1b\x01\x00\x11\x09\xfd")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "freq_hz", "expected_tail"),
        [
            ("set_tone_freq", 8850, b"\x1b\x00\x00\x08\x85\xfd"),
            ("set_tsql_freq", 11090, b"\x1b\x01\x00\x11\x09\xfd"),
        ],
    )
    async def test_set_tone_frequency_accepts_protocol_keyword(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        freq_hz: int,
        expected_tail: bytes,
    ) -> None:
        await getattr(radio, method_name)(freq_hz=freq_hz)
        assert mock_transport.sent_packets[-1].endswith(expected_tail)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "freq_centihz", "expected_tail"),
        [
            ("set_tone_freq", 8850, b"\x1b\x00\x00\x08\x85\xfd"),
            ("set_tsql_freq", 11090, b"\x1b\x01\x00\x11\x09\xfd"),
        ],
    )
    async def test_set_tone_frequency_preserves_centihz_keyword_alias(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        freq_centihz: int,
        expected_tail: bytes,
    ) -> None:
        await getattr(radio, method_name)(freq_centihz=freq_centihz)
        assert mock_transport.sent_packets[-1].endswith(expected_tail)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method_name", ["set_tone_freq", "set_tsql_freq"])
    async def test_set_tone_frequency_rejects_both_keyword_spellings(
        self, radio: IcomRadio, mock_transport: MockTransport, method_name: str
    ) -> None:
        with pytest.raises(TypeError, match="both freq_hz and freq_centihz"):
            await getattr(radio, method_name)(freq_hz=8850, freq_centihz=8850)

        assert mock_transport.sent_packets == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "sub"),
        [("get_tone_freq", 0x00), ("get_tsql_freq", 0x01)],
    )
    async def test_get_tone_frequency_rejects_profile_nonmember(
        self,
        radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        sub: int,
    ) -> None:
        civ = build_civ_frame(
            CONTROLLER_ADDR,
            _IC_7300_ADDR,
            0x1B,
            sub=sub,
            data=bytes([0x00, 0x08, 0x80]),
        )
        mock_transport.queue_response(_wrap_civ_in_udp(civ))

        with pytest.raises(ValueError, match="not declared"):
            await getattr(radio, method_name)()


class TestToneTsqlDualRxCmd29Guard:
    """MOR-1528/MOR-3591: tone/TSQL receiver routing on cmd29-less dual-RX.

    IC-9700 is dual-RX (``receiver_count=2``) but declares no cmd29 routes
    (``[cmd29] routes = []``). A plain tone/TSQL frame reaches the receiver
    the operator has selected, so a call is admitted only for that receiver;
    the other is refused with ``ReceiverNotSelectedError`` and the selection
    is never switched to reach it (MOR-3591 replaced the MOR-1538
    select-run-restore fallback). The fixture's radio has answered 0x07 0xD2
    with MAIN selected; SUB cases deliver a SUB answer first.
    """

    @pytest.fixture
    def ic9700_radio(self, mock_transport: MockTransport):
        r = IcomRadio(
            "192.168.1.102", timeout=2.0, model="IC-9700"
        )  # MOR-2121: was 0.05, see radio() fixture above
        r._civ_transport = mock_transport
        r._ctrl_transport = mock_transport
        r._connected = True
        observe_selected_receiver(r, 0)
        yield r
        r._connected = False  # reset _conn_state so __del__ stays quiet

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "request_tail", "response_civ", "expected"),
        [
            (
                "get_repeater_tone",
                b"\x16\x42\xfd",
                build_civ_frame(CONTROLLER_ADDR, 0xA2, 0x16, sub=0x42, data=b"\x01"),
                True,
            ),
            (
                "get_repeater_tsql",
                b"\x16\x43\xfd",
                build_civ_frame(CONTROLLER_ADDR, 0xA2, 0x16, sub=0x43, data=b"\x00"),
                False,
            ),
            (
                "get_tone_freq",
                b"\x1b\x00\xfd",
                build_civ_frame(
                    CONTROLLER_ADDR, 0xA2, 0x1B, sub=0x00, data=b"\x00\x08\x85"
                ),
                8850,
            ),
            (
                "get_tsql_freq",
                b"\x1b\x01\xfd",
                build_civ_frame(
                    CONTROLLER_ADDR, 0xA2, 0x1B, sub=0x01, data=b"\x00\x11\x09"
                ),
                11090,
            ),
        ],
    )
    async def test_sub_receiver_get_plain_while_sub_selected(
        self,
        ic9700_radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        request_tail: bytes,
        response_civ: bytes,
        expected: bool | int,
    ) -> None:
        """MOR-3591: SUB selected -> one plain GET, no selection frames."""
        observe_selected_receiver(ic9700_radio, 1)
        mock_transport.queue_response_on_send(1, _wrap_civ_in_udp(response_civ))

        method = getattr(ic9700_radio, method_name)
        result = await method(receiver=1)

        assert result == expected
        frames = mock_transport.sent_packets
        assert len(frames) == 1
        assert frames[0].endswith(request_tail)  # plain GET, no cmd29/receiver byte

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "args"),
        [
            ("get_repeater_tone", ()),
            ("get_repeater_tsql", ()),
            ("get_tone_freq", ()),
            ("get_tsql_freq", ()),
            ("set_repeater_tone", (True,)),
            ("set_repeater_tsql", (True,)),
            ("set_tone_freq", (8850,)),
            ("set_tsql_freq", (11090,)),
        ],
    )
    @pytest.mark.parametrize(("selected", "receiver"), [(0, 1), (1, 0)])
    async def test_unselected_receiver_refused_without_wire(
        self,
        ic9700_radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        args: tuple,
        selected: int,
        receiver: int,
    ) -> None:
        """MOR-3591: the non-selected receiver is refused, nothing is sent."""
        observe_selected_receiver(ic9700_radio, selected)
        with pytest.raises(ReceiverNotSelectedError, match="select that receiver"):
            await getattr(ic9700_radio, method_name)(*args, receiver=receiver)
        assert mock_transport.sent_packets == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "args", "expected_tail"),
        [
            ("set_repeater_tone", (True,), b"\x16\x42\x01\xfd"),
            ("set_repeater_tsql", (True,), b"\x16\x43\x01\xfd"),
            ("set_tone_freq", (8850,), b"\x1b\x00\x00\x08\x85\xfd"),
            ("set_tsql_freq", (11090,), b"\x1b\x01\x00\x11\x09\xfd"),
        ],
    )
    async def test_sub_receiver_set_plain_while_sub_selected(
        self,
        ic9700_radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        args: tuple,
        expected_tail: bytes,
    ) -> None:
        """MOR-3591: SUB selected -> one plain SET, no selection frames."""
        observe_selected_receiver(ic9700_radio, 1)
        method = getattr(ic9700_radio, method_name)
        await method(*args, receiver=1)

        frames = mock_transport.sent_packets
        assert len(frames) == 1
        assert frames[0].endswith(expected_tail)  # plain SET, no cmd29/receiver byte

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "args", "expected_tail"),
        [
            ("set_repeater_tone", (True,), b"\x16\x42\x01\xfd"),
            ("set_repeater_tsql", (True,), b"\x16\x43\x01\xfd"),
            ("set_tone_freq", (8850,), b"\x1b\x00\x00\x08\x85\xfd"),
            ("set_tsql_freq", (11090,), b"\x1b\x01\x00\x11\x09\xfd"),
        ],
    )
    async def test_main_receiver_still_sends_direct_frame(
        self,
        ic9700_radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        args: tuple,
        expected_tail: bytes,
    ) -> None:
        method = getattr(ic9700_radio, method_name)
        await method(*args, receiver=0)
        assert mock_transport.sent_packets[-1].endswith(expected_tail)

    @pytest.mark.asyncio
    async def test_main_receiver_get_repeater_tone_still_works(
        self, ic9700_radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        civ = build_civ_frame(CONTROLLER_ADDR, 0xA2, 0x16, sub=0x42, data=b"\x01")
        mock_transport.queue_response(_wrap_civ_in_udp(civ))
        assert await ic9700_radio.get_repeater_tone(receiver=0) is True
        assert mock_transport.sent_packets[-1].endswith(b"\x16\x42\xfd")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "args"),
        [
            ("get_tone_freq", ()),
            ("set_tone_freq", (8850,)),
            ("get_tsql_freq", ()),
            ("set_tsql_freq", (11090,)),
        ],
    )
    @pytest.mark.parametrize(
        "domain",
        [None, (), (8850.0,), (8851,), (10000, 8850)],
    )
    async def test_invalid_tone_domain_fails_before_sub_wire(
        self,
        ic9700_radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        args: tuple,
        domain: tuple | None,
    ) -> None:
        ic9700_radio._profile = replace(
            ic9700_radio._profile,
            ctcss_tones_centihz=domain,
        )
        observe_selected_receiver(ic9700_radio, 1)

        with pytest.raises(ValueError, match="CTCSS tone domain"):
            await getattr(ic9700_radio, method_name)(*args, receiver=1)

        assert mock_transport.sent_packets == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("invalid", [True, 8850.0, "8850"])
    async def test_non_int_tone_fails_before_sub_wire(
        self,
        ic9700_radio: IcomRadio,
        mock_transport: MockTransport,
        invalid: object,
    ) -> None:
        observe_selected_receiver(ic9700_radio, 1)
        with pytest.raises(TypeError, match="exact int in centiHz"):
            await ic9700_radio.set_tone_freq(invalid, receiver=1)  # type: ignore[arg-type]

        assert mock_transport.sent_packets == []

    @pytest.mark.asyncio
    async def test_nonmember_tone_fails_before_sub_wire(
        self, ic9700_radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        observe_selected_receiver(ic9700_radio, 1)
        with pytest.raises(ValueError, match="not declared"):
            await ic9700_radio.set_tsql_freq(8800, receiver=1)

        assert mock_transport.sent_packets == []


class TestRepeaterToneDedupeKeyReceiverScoped:
    """MOR-1545 (PR #2458 follow-up 1): get_repeater_tone/get_repeater_tsql
    deduped GETs on a bare ``key="get_repeater_tone"`` shared across
    MAIN/SUB (``IcomCommander._pending_by_key`` in
    ``commands/commander.py``, see ``IcomCommander.send``). A concurrent
    in-flight MAIN read could coalesce a SUB caller onto MAIN's answer.
    Fixed to receiver-scope the key (``key=f"get_repeater_tone:{receiver}"``),
    mirroring ``get_filter_width``'s precedent (MOR-1538/#2458).

    No shipped dual-RX profile can race MAIN against SUB for this family any
    more: IC-7610 declares it absent and IC-9700 (no cmd29 route) reads only
    the selected receiver (MOR-3591). That case is pinned by
    ``test_mor1545_dedupe_key_inventory.
    test_selected_only_profile_reads_only_the_selected_receiver``; the key
    shape itself by ``test_no_receiver_scoped_read_authors_a_bare_dedupe_key``.
    The same-receiver control below runs on IC-7300 (``radio`` fixture).
    """

    @pytest.fixture
    def radio(self, mock_transport: MockTransport):
        r = IcomRadio(
            "192.168.1.104", timeout=2.0, model="IC-7300"
        )  # MOR-2121: was 0.05, see radio() fixture above
        r._civ_transport = mock_transport
        r._ctrl_transport = mock_transport
        r._connected = True
        observe_selected_receiver(r, 0)
        yield r
        r._connected = False  # reset _conn_state so __del__ stays quiet

    @pytest.mark.asyncio
    async def test_concurrent_same_receiver_reads_still_dedupe(
        self, radio: IcomRadio, mock_transport: MockTransport
    ) -> None:
        """Two concurrent reads for the SAME receiver must still coalesce
        onto a single wire read (the dedupe mechanism itself is not being
        removed, only receiver-scoped)."""
        radio._civ_runtime.start_worker()
        try:
            mock_transport.queue_response_on_send(
                1, _function_response_ic7300(0x42, b"\x01")
            )
            first, second = await asyncio.gather(
                radio.get_repeater_tone(receiver=0),
                radio.get_repeater_tone(receiver=0),
            )
            assert first is True
            assert second is True
            assert len(mock_transport.sent_packets) == 1
        finally:
            await radio._civ_runtime.stop_worker()


class TestRequireReceiverToneMethodsPin:
    """MOR-1545 (PR #2458 follow-up 3): pin ``_require_receiver``'s accurate
    ``receivers=1`` message across all 8 tone/TSQL methods (get/set x
    repeater_tone, repeater_tsql, tone_freq, tsql_freq) on a single-RX
    profile. MOR-1538 added the ``_require_receiver`` call to these 8
    methods but only ``TestToneTsqlDualRxCmd29Guard`` (dual-RX, cmd29-less)
    exercises the follow-on cmd29/VFO-fallback branches -- no test pins the
    single-RX rejection message itself.
    """

    @pytest.fixture
    def single_rx_radio(self, mock_transport: MockTransport):
        r = IcomRadio(
            "192.168.1.104", timeout=2.0, model="IC-7300"
        )  # MOR-2121: was 0.05, see radio() fixture above
        r._civ_transport = mock_transport
        r._ctrl_transport = mock_transport
        r._connected = True
        observe_selected_receiver(r, 0)
        yield r
        r._connected = False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "args"),
        [
            ("get_repeater_tone", ()),
            ("set_repeater_tone", (True,)),
            ("get_repeater_tsql", ()),
            ("set_repeater_tsql", (True,)),
            ("get_tone_freq", ()),
            ("set_tone_freq", (8850,)),
            ("get_tsql_freq", ()),
            ("set_tsql_freq", (11090,)),
        ],
    )
    async def test_single_rx_receiver_1_reports_accurate_receiver_count(
        self,
        single_rx_radio: IcomRadio,
        mock_transport: MockTransport,
        method_name: str,
        args: tuple,
    ) -> None:
        method = getattr(single_rx_radio, method_name)
        with pytest.raises(
            CommandError,
            match=(
                rf"{method_name} does not support receiver=1 for profile "
                r"IC-7300 \(receivers=1\)"
            ),
        ):
            await method(*args, receiver=1)
        assert mock_transport.sent_packets == []


class TestCodecProfileOverride:
    """Per-profile codec_preference overrides the global default (#797)."""

    def test_single_rx_profile_downgrades_to_mono_on_default(self) -> None:
        """IC-7300 profile pins mono → default audio_codec lands on mono."""
        radio = IcomRadio("192.168.1.100", model="IC-7300")
        assert radio._audio_codec == AudioCodec.PCM_1CH_16BIT

    def test_ic705_profile_downgrades_to_mono_on_default(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-705")
        assert radio._audio_codec == AudioCodec.PCM_1CH_16BIT

    def test_ic9700_profile_downgrades_to_mono_on_default(self) -> None:
        radio = IcomRadio("192.168.1.100", model="IC-9700")
        assert radio._audio_codec == AudioCodec.PCM_1CH_16BIT

    def test_ic7610_keeps_global_stereo_default(self) -> None:
        """IC-7610 has no codec_preference pin → global default (stereo)."""
        radio = IcomRadio("192.168.1.100", model="IC-7610")
        assert radio._audio_codec == AudioCodec.PCM_2CH_16BIT

    def test_explicit_audio_codec_wins_over_profile_preference(self) -> None:
        """Caller's explicit non-default choice overrides the profile pin."""
        radio = IcomRadio(
            "192.168.1.100",
            model="IC-7300",
            audio_codec=AudioCodec.ULAW_2CH,
        )
        assert radio._audio_codec == AudioCodec.ULAW_2CH

    def test_explicit_default_value_is_still_overridden(self) -> None:
        """Passing the global-default value explicitly = accepting the default.

        Callers who want to force stereo on a mono-pinned radio must pick a
        different codec (stereo or otherwise).  Explicit ``PCM_2CH_16BIT`` is
        indistinguishable from the unspecified default, so the profile pin wins.
        This is a documented trade-off — see ``_resolve_profile_codec``.
        """
        radio = IcomRadio(
            "192.168.1.100",
            model="IC-7300",
            audio_codec=AudioCodec.PCM_2CH_16BIT,
        )
        assert radio._audio_codec == AudioCodec.PCM_1CH_16BIT


@pytest.mark.parametrize("selector", [0, 1])
@pytest.mark.parametrize("reply", [0xFB, 0xFA])
@pytest.mark.parametrize(
    "opcode,data", [(0x25, bcd_encode(14_074_000)), (0x26, b"\x01\x00\x01")]
)
async def test_direct_vfo_set_uses_real_ack_tracker(
    radio, mock_transport, selector, reply, opcode, data
):
    """Actual send_civ/runtime/transport matcher, without mocking send_civ."""
    mock_transport.queue_response_on_send(
        1,
        _wrap_civ_in_udp(
            build_civ_frame(
                CONTROLLER_ADDR,
                IC_7610_ADDR,
                reply,
            )
        ),
    )
    response = await radio.send_civ(opcode, data=bytes([selector]) + data)
    assert response.command == reply
    assert radio._civ_request_tracker.pending_count == 0
    assert radio._civ_request_tracker.timeout_count == 0
    frames = [
        packet[packet.index(b"\xfe\xfe") :] for packet in mock_transport.sent_packets
    ]
    assert frames == [
        build_civ_frame(
            IC_7610_ADDR, CONTROLLER_ADDR, opcode, data=bytes([selector]) + data
        )
    ]


@pytest.mark.parametrize("selector", [0, 1])
@pytest.mark.parametrize(
    "opcode,data", [(0x25, bcd_encode(14_074_000)), (0x26, b"\x01\x00\x01")]
)
async def test_direct_vfo_get_still_uses_real_response_tracker(
    radio, mock_transport, selector, opcode, data
):
    payload = bytes([selector]) + data
    mock_transport.queue_response_on_send(
        1,
        _wrap_civ_in_udp(
            build_civ_frame(
                CONTROLLER_ADDR,
                IC_7610_ADDR,
                opcode,
                data=payload,
            )
        ),
    )
    response = await radio.send_civ(opcode, data=bytes([selector]))
    assert response.command == opcode and response.data == payload
    assert radio._civ_request_tracker.pending_count == 0
    assert radio._civ_request_tracker.timeout_count == 0
