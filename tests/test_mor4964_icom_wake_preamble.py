"""MOR-4964: Icom POWER ON wakes a sleeping radio over serial/USB CI-V.

An IC-7300 on USB (CI-V over the USB serial port, enumerated while the
radio is off) stays off on ``rigplane power-on``: the serial power-on path
writes one plain ``FE FE <addr> E0 18 01 FD`` frame, but the Icom CI-V
reference requires a run of ``FE`` bytes first so the sleeping radio can
wake and lock onto the baud rate (IC-7300 full manual p.160-161, IC-7610
CI-V reference p.10: 115200 bps -> 150 x FE, 57600 -> 75, 38400 -> 50,
19200 -> 25, 9600 -> 13, 4800 -> 7; IC-7100 adds 1200 -> 3, 300 -> 2).

Covered here, all through ONE shared serial mechanism (no per-radio
branch, keyed by the link's baud rate):

* the baud -> FE-count table, including round-up for unlisted bauds;
* the wire bytes on power-on for two profiles at two baud rates;
* the LAN power-on bytes staying exactly as they were;
* the wake poll: radio answers -> waking -> on; radio silent ->
  a visible "did not wake" failure instead of silence.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from rigplane import IcomRadio, RadioConnectionState
from rigplane.backends._icom_serial_base import (
    _IcomSerialRadioBase,
    icom_civ_wake_preamble_fe_count,
)
from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610 import Icom7610SerialRadio
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame
from rigplane.core.radio_protocol import RadioIdentityStatus
from rigplane.exceptions import CommandError, ConnectionError
from rigplane.radio import CoreRadio
from rigplane.testing.timing import await_until


# The Icom reference table (IC-7300 full manual p.160-161, IC-7610 CI-V
# reference p.10, IC-7100 manual for the two lowest rates).
WAKE_FE_BY_BAUD = {
    115200: 150,
    57600: 75,
    38400: 50,
    19200: 25,
    9600: 13,
    4800: 7,
    1200: 3,
    300: 2,
}


@pytest.mark.parametrize(("baud", "count"), sorted(WAKE_FE_BY_BAUD.items()))
def test_wake_preamble_fe_count_matches_reference_table(baud: int, count: int) -> None:
    """Every reference baud maps to exactly its documented FE count."""
    assert icom_civ_wake_preamble_fe_count(baud) == count


@pytest.mark.parametrize(
    ("baud", "count"),
    [
        (230400, 150),  # above the top listed rate: the top count, never fewer
        (115201, 150),
        (100000, 150),
        (57601, 150),
        (48000, 75),
        (40000, 50),
        (10000, 25),
        (5000, 13),
        (2400, 7),
        (600, 3),
        (100, 2),  # below the bottom listed rate: the bottom count
    ],
)
def test_wake_preamble_unknown_baud_rounds_up(baud: int, count: int) -> None:
    """An unlisted baud uses the next higher listed rate's count, never fewer."""
    assert icom_civ_wake_preamble_fe_count(baud) == count


class _WakeFakeLink:
    """Minimal fake serial CI-V link tolerant of wake-preamble FE runs.

    Mirrors the ``_GateSerialLink`` shape of
    ``tests/test_icom7610_serial_radio.py`` (connect/disconnect/send/
    send_written/receive plus the connect-time selection-read answer and
    the scriptable identity answer), except every received frame is first
    collapsed from an arbitrary FE run to the canonical two-byte preamble
    so a ``FE * 150`` wake prefix does not shift the fixed offsets.
    """

    def __init__(
        self,
        *,
        answer_identity: bool = False,
        answer_after_queries: int = 0,
        model_id: int = 0x94,
    ) -> None:
        self.policy_answer = answer_identity
        self.answer_after_queries = answer_after_queries
        self.model_id = model_id
        self.identity_queries = 0
        self.connect_calls = 0
        self.connected = False
        self.ready = False
        self.healthy = False
        self.io_available = False
        self.sent_frames: list[bytes] = []
        self._responses: asyncio.Queue[bytes] = asyncio.Queue()

    @staticmethod
    def _body(frame: bytes) -> bytes:
        raw = bytes(frame)
        return b"\xfe\xfe" + raw.lstrip(b"\xfe")

    async def connect(self) -> None:
        self.connect_calls += 1
        self.connected = True
        self.ready = True
        self.healthy = True
        self.io_available = True

    async def disconnect(self) -> None:
        self.connected = False
        self.ready = False
        self.healthy = False
        self.io_available = False

    async def send(self, frame: bytes) -> None:
        if not self.connected:
            raise ConnectionError("Serial CI-V link is disconnected.")
        payload = bytes(frame)
        self.sent_frames.append(payload)
        body = self._body(payload)
        if body[4:-1] == b"\x07\xd2":
            # Connect-time selection read: answered MAIN, like the real link.
            self._responses.put_nowait(
                bytes((0xFE, 0xFE, body[3], body[2], 0x07, 0xD2, 0x00, 0xFD))
            )
            return
        if body[4:-1] == b"\x19\x00":
            self.identity_queries += 1
            if self.policy_answer and (
                self.identity_queries > self.answer_after_queries
            ):
                self._responses.put_nowait(
                    build_civ_frame(
                        CONTROLLER_ADDR,
                        body[2],
                        0x19,
                        sub=0x00,
                        data=bytes((self.model_id,)),
                    )
                )
            return

    async def send_written(self, frame: bytes, *, is_current=None) -> None:
        if is_current is not None and not is_current():
            raise CommandError("Serial CI-V write is no longer current.")
        await self.send(frame)

    async def receive(self, timeout: float | None = None) -> bytes | None:
        if not self.connected:
            return None
        timeout_s = 0.05 if timeout is None else timeout
        try:
            return await asyncio.wait_for(self._responses.get(), timeout=timeout_s)
        except asyncio.TimeoutError:
            return None


def _wake_radio(
    link: _WakeFakeLink, cls: type = Ic7300SerialRadio
) -> Ic7300SerialRadio:
    """A serial radio on a fake link, silent hold, compressed cadence."""
    radio = cls(
        device="/dev/ttyUSB0",
        civ_link=link,
        _enumerate_serial_ports_fn=lambda: [],
    )
    radio._profile = replace(radio._profile, expected_identity_ids=())
    radio._civ_min_interval = 0.001
    radio._civ_get_timeout = 0.05
    # Compressed re-read cadence: 50/100/200/400 ms, then 500 ms steady
    # (real time: 1/2/4/8 s, then every 15 s).
    radio._SERIAL_IDENTITY_REREAD_BACKOFF_S = (0.05, 0.1, 0.2, 0.4)
    radio._SERIAL_IDENTITY_REREAD_STEADY_S = 0.5
    radio._SERIAL_WATCHDOG_INTERVAL_S = 0.01
    # Compressed wake bound (real time: 30 s).
    radio._SERIAL_WAKE_TIMEOUT_S = 1.0
    return radio


def _power_on_writes(link: _WakeFakeLink, radio) -> list[bytes]:
    """Sent writes ending in this radio's own power-on frame."""
    expected_tail = radio._commands.power_on(to_addr=radio._radio_addr)
    return [frame for frame in link.sent_frames if frame.endswith(expected_tail)]


@pytest.mark.asyncio
async def test_power_on_7300_at_115200_sends_150_fe_wake_preamble() -> None:
    """IC-7300 at 115200 baud: one power-on write, FE * 150, then the frame."""
    link = _WakeFakeLink(answer_identity=False)
    radio = _wake_radio(link, Ic7300SerialRadio)
    try:
        await radio.connect()  # silent link: the connect is held, not latched
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE

        expected = radio._commands.power_on(to_addr=radio._radio_addr)
        assert _power_on_writes(link, radio) == []
        await radio.set_powerstat(True)

        writes = _power_on_writes(link, radio)
        assert len(writes) == 1  # exactly one power-on write, no ACK wait
        assert writes[0] == b"\xfe" * 150 + expected
        assert link.connect_calls == 1  # no reopen
    finally:
        await radio.disconnect()


@pytest.mark.asyncio
async def test_power_on_7610_at_19200_sends_25_fe_wake_preamble() -> None:
    """IC-7610 with the link at 19200 baud: same mechanism, FE * 25.

    No per-radio branch: both profiles go through the one shared serial
    base path, keyed only by the link's baud rate (``_serial_baudrate`` is
    the source of truth for the wire rate here, as after a baud sweep).
    """
    link = _WakeFakeLink(answer_identity=False)
    radio = _wake_radio(link, Icom7610SerialRadio)
    try:
        await radio.connect()
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE
        radio._serial_baudrate = 19200

        expected = radio._commands.power_on(to_addr=radio._radio_addr)
        await radio.set_powerstat(True)

        writes = _power_on_writes(link, radio)
        assert len(writes) == 1
        assert writes[0] == b"\xfe" * 25 + expected
        assert link.connect_calls == 1
    finally:
        await radio.disconnect()


@pytest.mark.asyncio
async def test_power_on_unlisted_link_baud_rounds_up_on_the_wire() -> None:
    """A link rate between table entries uses the next higher count on wire."""
    link = _WakeFakeLink(answer_identity=False)
    radio = _wake_radio(link, Ic7300SerialRadio)
    try:
        await radio.connect()
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE
        radio._serial_baudrate = 100000  # between 57600 and 115200 -> 150

        expected = radio._commands.power_on(to_addr=radio._radio_addr)
        await radio.set_powerstat(True)

        writes = _power_on_writes(link, radio)
        assert len(writes) == 1
        assert writes[0] == b"\xfe" * 150 + expected
    finally:
        await radio.disconnect()


def test_lan_power_on_bytes_have_no_wake_preamble() -> None:
    """The LAN path sends the plain builder frame, byte for byte.

    The wake preamble lives only in the serial base override: the shared
    ``power_on`` builder still emits exactly
    ``FE FE <to> E0 18 01 FD`` (7 bytes, no FE run), so a LAN Icom sending
    builder bytes as-is is unchanged.
    """
    link = _WakeFakeLink(answer_identity=False)
    radio = _wake_radio(link, Ic7300SerialRadio)
    expected = radio._commands.power_on(to_addr=radio._radio_addr)
    assert expected == bytes((0xFE, 0xFE, radio._radio_addr, 0xE0, 0x18, 0x01, 0xFD))
    assert len(expected) == 7


def test_lan_radio_does_not_share_the_serial_power_path() -> None:
    """The LAN Icom class keeps the base power implementation.

    ``IcomRadio.set_powerstat`` is ``CoreRadio.set_powerstat`` itself (no
    override), and the LAN class is not a serial radio, so the serial wake
    preamble is unreachable from the network transport.
    """
    assert IcomRadio.set_powerstat is CoreRadio.set_powerstat
    assert not issubclass(IcomRadio, _IcomSerialRadioBase)


@pytest.mark.asyncio
async def test_wake_poll_radio_answers_goes_waking_then_on() -> None:
    """After POWER ON the hold reports waking until the radio answers."""
    link = _WakeFakeLink(answer_identity=False)
    radio = _wake_radio(link, Ic7300SerialRadio)
    try:
        await radio.connect()
        await radio.set_powerstat(True)

        # Waking: still no_response, but last_error says power is on its way.
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE
        assert radio.last_error is not None
        assert "wak" in radio.last_error.lower()

        # The radio boots and starts answering the identity read.
        link.policy_answer = True
        assert await await_until(lambda: radio.connected, timeout=5.0)
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.UNVERIFIED
        assert radio.last_error is None
    finally:
        await radio.disconnect()


@pytest.mark.asyncio
async def test_wake_poll_silent_radio_reports_did_not_wake() -> None:
    """A radio that never answers after POWER ON is a visible failure."""
    link = _WakeFakeLink(answer_identity=False)
    radio = _wake_radio(link, Ic7300SerialRadio)
    try:
        await radio.connect()
        await radio.set_powerstat(True)
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE

        # Past the compressed 1 s wake bound, still silent: no latch, and
        # the failure names the radio instead of staying silent.
        assert await await_until(
            lambda: radio.last_error is not None and "did not wake" in radio.last_error,
            timeout=5.0,
        )
        assert radio.connected is False
        assert radio.conn_state is not RadioConnectionState.CONNECTED
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE
    finally:
        await radio.disconnect()
