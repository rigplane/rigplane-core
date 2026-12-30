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
  a visible "did not wake" failure instead of silence; a wrong-model
  answer keeps the mismatch sentence and ends the wake tracking;
  disconnect retires the wake, and a second POWER ON restarts it.

All timing runs on the shared virtual clock (``rigplane.testing.timing``):
no wall-clock second passes, and no line is added to
``tests/realtime_baseline.txt``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, TypeVar

import pytest

from rigplane import IcomRadio, RadioConnectionState
from rigplane.backends import _icom_serial_base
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
from rigplane.testing.timing import VirtualClock

T = TypeVar("T")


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
        (40000, 75),  # above 38400: rounds UP to the 57600 count, never down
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
        # asyncio.timeout, not wait_for: on 3.11 wait_for can swallow a
        # cancellation, and the pump then never stops (MOR-3575).
        try:
            async with asyncio.timeout(timeout_s):
                return await self._responses.get()
        except asyncio.TimeoutError:
            return None


@pytest.fixture
def wake_clock(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> VirtualClock:
    """The shared virtual clock, scoped into the serial backend.

    The test loop already runs on ``virtual_clock`` (its ``loop.time``),
    so ``asyncio.sleep``/``wait_for`` in the backend and the fake link are
    virtual timers fired by ``elapse``. The backend also reads
    ``time.monotonic`` directly; point that read at the same clock,
    mirroring ``tests/test_serial_link_health.py``. No per-file clock,
    no real sleeps.
    """
    monkeypatch.setattr(
        _icom_serial_base, "time", SimpleNamespace(monotonic=virtual_clock)
    )
    return virtual_clock


async def _finish(
    clock: VirtualClock,
    operation: Coroutine[Any, Any, T],
    *,
    budget_s: float = 120.0,
) -> T:
    """Drive ``operation`` to completion on virtual time.

    The budgeted pump from ``tests/test_serial_link_health.py`` (whose own
    10-virtual-second cap cannot cover the 30 s wake bound): run the
    coroutine as a task, advancing ``clock`` in 0.5 s steps until it
    completes, and fail loudly instead of hanging a real watchdog.
    """
    task = asyncio.ensure_future(operation)
    try:
        elapsed = 0.0
        while True:
            if task.done():
                return task.result()
            if elapsed >= budget_s:
                pytest.fail(
                    f"serial operation did not complete in {budget_s:g} virtual seconds"
                )
            await clock.elapse(0.5)
            elapsed += 0.5
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _elapse_until(
    clock: VirtualClock,
    condition: Callable[[], bool],
    *,
    budget_s: float,
    description: str,
) -> None:
    """Advance ``clock`` in 0.5 s steps until ``condition`` holds.

    Virtual time only: every backend timer on the way fires in deadline
    order, and nothing wall-clock passes.
    """
    elapsed = 0.0
    while True:
        if condition():
            return
        if elapsed >= budget_s:
            pytest.fail(f"{description} did not happen in {budget_s:g} virtual seconds")
        await clock.elapse(0.5)
        elapsed += 0.5


def _wake_radio(
    link: _WakeFakeLink,
    cls: type = Ic7300SerialRadio,
    clock: VirtualClock | None = None,
) -> Ic7300SerialRadio:
    """A serial radio on a fake link, silent hold, real cadence, virtual time.

    The class constants stay at their shipped values (30 s wake bound,
    1/2/4/8 s re-read backoff then 15 s steady): ``clock.elapse`` drives
    them, so the suite spends no wall-clock second. ``clock`` feeds
    ``_civ_silence_time_source``, the seam the wake deadline reads.
    """
    radio = cls(
        device="/dev/ttyUSB0",
        civ_link=link,
        _enumerate_serial_ports_fn=lambda: [],
    )
    radio._profile = replace(radio._profile, expected_identity_ids=())
    if clock is not None:
        radio._civ_silence_time_source = clock
    return radio


def _power_on_writes(link: _WakeFakeLink, radio) -> list[bytes]:
    """Sent writes ending in this radio's own power-on frame."""
    expected_tail = radio._commands.power_on(to_addr=radio._radio_addr)
    return [frame for frame in link.sent_frames if frame.endswith(expected_tail)]


@pytest.mark.asyncio
async def test_power_on_7300_at_115200_sends_150_fe_wake_preamble(
    wake_clock: VirtualClock,
) -> None:
    """IC-7300 at 115200 baud: one power-on write, FE * 150, then the frame."""
    link = _WakeFakeLink(answer_identity=False)
    radio = _wake_radio(link, Ic7300SerialRadio, wake_clock)
    try:
        # Silent link: the connect is held, not latched.
        await _finish(wake_clock, radio.connect())
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE

        expected = radio._commands.power_on(to_addr=radio._radio_addr)
        assert _power_on_writes(link, radio) == []
        await _finish(wake_clock, radio.set_powerstat(True))

        writes = _power_on_writes(link, radio)
        assert len(writes) == 1  # exactly one power-on write, no ACK wait
        assert writes[0] == b"\xfe" * 150 + expected
        assert link.connect_calls == 1  # no reopen
    finally:
        await _finish(wake_clock, radio.disconnect())


@pytest.mark.asyncio
async def test_power_on_7610_at_19200_sends_25_fe_wake_preamble(
    wake_clock: VirtualClock,
) -> None:
    """IC-7610 with the link at 19200 baud: same mechanism, FE * 25.

    No per-radio branch: both profiles go through the one shared serial
    base path, keyed only by the link's baud rate (``_serial_baudrate`` is
    the source of truth for the wire rate here, as after a baud sweep).
    """
    link = _WakeFakeLink(answer_identity=False)
    radio = _wake_radio(link, Icom7610SerialRadio, wake_clock)
    try:
        await _finish(wake_clock, radio.connect())
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE
        radio._serial_baudrate = 19200

        expected = radio._commands.power_on(to_addr=radio._radio_addr)
        await _finish(wake_clock, radio.set_powerstat(True))

        writes = _power_on_writes(link, radio)
        assert len(writes) == 1
        assert writes[0] == b"\xfe" * 25 + expected
        assert link.connect_calls == 1
    finally:
        await _finish(wake_clock, radio.disconnect())


@pytest.mark.asyncio
async def test_power_on_unlisted_link_baud_rounds_up_on_the_wire(
    wake_clock: VirtualClock,
) -> None:
    """A link rate between table entries uses the next higher count on wire."""
    link = _WakeFakeLink(answer_identity=False)
    radio = _wake_radio(link, Ic7300SerialRadio, wake_clock)
    try:
        await _finish(wake_clock, radio.connect())
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE
        radio._serial_baudrate = 100000  # between 57600 and 115200 -> 150

        expected = radio._commands.power_on(to_addr=radio._radio_addr)
        await _finish(wake_clock, radio.set_powerstat(True))

        writes = _power_on_writes(link, radio)
        assert len(writes) == 1
        assert writes[0] == b"\xfe" * 150 + expected
    finally:
        await _finish(wake_clock, radio.disconnect())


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


def _did_not_wake(radio: Ic7300SerialRadio) -> bool:
    """The hold's visible failure sentence for a radio that never woke."""
    return radio.last_error is not None and "did not wake" in radio.last_error


@pytest.mark.asyncio
async def test_wake_poll_radio_answers_goes_waking_then_on(
    wake_clock: VirtualClock,
) -> None:
    """After POWER ON the hold reports waking until the radio answers.

    The fake answers the identity read from its third query on (the
    connect-time gate consumes the first), so the hold is observably
    waking for one re-read poll before the answer latches CONNECTED —
    on virtual time, against the real 30 s bound.
    """
    link = _WakeFakeLink(answer_identity=True, answer_after_queries=2)
    radio = _wake_radio(link, Ic7300SerialRadio, wake_clock)
    try:
        await _finish(wake_clock, radio.connect())
        await _finish(wake_clock, radio.set_powerstat(True))

        # Waking: still no_response, but last_error says power is on its way.
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE
        assert radio.last_error is not None
        assert "wak" in radio.last_error.lower()

        # The radio boots and starts answering the identity read.
        await _elapse_until(
            wake_clock,
            lambda: radio.connected,
            budget_s=120.0,
            description="wake latch on the identity answer",
        )
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.UNVERIFIED
        assert radio.last_error is None
    finally:
        await _finish(wake_clock, radio.disconnect())


@pytest.mark.asyncio
async def test_wake_poll_silent_radio_reports_did_not_wake(
    wake_clock: VirtualClock,
) -> None:
    """A radio that never answers after POWER ON is a visible failure.

    Past the real 30 s wake bound, still silent: no latch, and the
    failure names the radio instead of staying silent. Virtual time
    throughout — no wall-clock second passes.
    """
    link = _WakeFakeLink(answer_identity=False)
    radio = _wake_radio(link, Ic7300SerialRadio, wake_clock)
    try:
        await _finish(wake_clock, radio.connect())
        await _finish(wake_clock, radio.set_powerstat(True))
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE

        await _elapse_until(
            wake_clock,
            lambda: _did_not_wake(radio),
            budget_s=120.0,
            description="did-not-wake failure",
        )
        assert radio.connected is False
        assert radio.conn_state is not RadioConnectionState.CONNECTED
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE
    finally:
        await _finish(wake_clock, radio.disconnect())


@pytest.mark.asyncio
async def test_wake_poll_identity_mismatch_keeps_its_message(
    wake_clock: VirtualClock,
) -> None:
    """A wrong-model answer during the wake keeps the mismatch sentence.

    The fake answers every identity read past the connect-time gate with
    another model's id. The hold must never cover the mismatch with the
    waking or did-not-wake text, and the wake tracking must end (MOR-4964
    round 2: the old code overwrote ``last_error`` once the bound passed).
    """
    link = _WakeFakeLink(answer_identity=True, answer_after_queries=1)
    radio = _wake_radio(link, Ic7300SerialRadio, wake_clock)
    radio._profile = replace(radio._profile, expected_identity_ids=("AA",))
    try:
        await _finish(wake_clock, radio.connect())
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE
        await _finish(wake_clock, radio.set_powerstat(True))

        # The gate's query stayed silent; the re-read polls answer 0x94,
        # which is not the expected ("AA",) id.
        await _elapse_until(
            wake_clock,
            lambda: (
                radio.connection_identity is not None
                and radio.connection_identity.status
                is RadioIdentityStatus.IDENTITY_MISMATCH
            ),
            budget_s=120.0,
            description="identity mismatch",
        )
        assert radio.last_error is not None
        assert "does not match" in radio.last_error
        assert radio._serial_wake_deadline_monotonic is None
        assert radio._serial_wake_failed is False

        # Past the old 30 s bound the mismatch still owns last_error:
        # no waking revival, no did-not-wake failure.
        await wake_clock.elapse(40.0)
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.IDENTITY_MISMATCH
        assert radio.last_error is not None
        assert "does not match" in radio.last_error
        assert "did not wake" not in radio.last_error
    finally:
        await _finish(wake_clock, radio.disconnect())


@pytest.mark.asyncio
async def test_wake_poll_disconnect_clears_pending_wake(
    wake_clock: VirtualClock,
) -> None:
    """After "did not wake", disconnect retires the wake tracking."""
    link = _WakeFakeLink(answer_identity=False)
    radio = _wake_radio(link, Ic7300SerialRadio, wake_clock)
    try:
        await _finish(wake_clock, radio.connect())
        await _finish(wake_clock, radio.set_powerstat(True))
        await _elapse_until(
            wake_clock,
            lambda: _did_not_wake(radio),
            budget_s=120.0,
            description="did-not-wake failure",
        )
        assert radio.connected is False
        assert radio._serial_wake_failed is True

        await _finish(wake_clock, radio.disconnect())
        assert radio._serial_wake_failed is False
        assert radio._serial_wake_deadline_monotonic is None
    finally:
        await _finish(wake_clock, radio.disconnect())


@pytest.mark.asyncio
async def test_wake_poll_second_power_on_restarts_wake_after_failure(
    wake_clock: VirtualClock,
) -> None:
    """A second POWER ON after "did not wake" starts a fresh wake watch."""
    link = _WakeFakeLink(answer_identity=False)
    radio = _wake_radio(link, Ic7300SerialRadio, wake_clock)
    try:
        await _finish(wake_clock, radio.connect())
        await _finish(wake_clock, radio.set_powerstat(True))
        await _elapse_until(
            wake_clock,
            lambda: _did_not_wake(radio),
            budget_s=120.0,
            description="did-not-wake failure",
        )
        assert len(_power_on_writes(link, radio)) == 1

        # The hold still owns the open link, so POWER ON goes out again
        # and the wake tracking restarts from the waking sentence.
        await _finish(wake_clock, radio.set_powerstat(True))
        assert radio._serial_wake_failed is False
        assert radio._serial_wake_deadline_monotonic is not None
        assert radio.last_error is not None
        assert "wak" in radio.last_error.lower()
        assert "did not wake" not in radio.last_error
        assert len(_power_on_writes(link, radio)) == 2

        # And the fresh watch expires the same visible way.
        await _elapse_until(
            wake_clock,
            lambda: _did_not_wake(radio),
            budget_s=200.0,
            description="second did-not-wake failure",
        )
        assert radio.connected is False
        assert radio.connection_identity is not None
        assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE
    finally:
        await _finish(wake_clock, radio.disconnect())
