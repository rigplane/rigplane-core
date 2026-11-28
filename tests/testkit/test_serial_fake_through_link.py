"""The production ``SerialCivLink`` against ``CivSerialFake`` (MOR-3218).

These tests drive the unmodified link through its ``open_serial_connection``
seam: the fake owns the far end of the wire, the link owns framing, writer
serialization, health flags and reconnect-open error propagation. Identity
gate characterization on ``CoreRadio``/``IcomRadio`` is MOR-3211, not here.

All waiting is virtual (MOR-3920, MOR-4075): the ``virtual_clock`` fixture owns
``loop.time``, the link's and the fake's own ``time.monotonic`` reads are
scoped to it, and every reply delay, silence window and vanish switch fires on
``clock.elapse``. No wall-clock sleep, no wall-clock measurement.
"""

from __future__ import annotations

import asyncio
import errno

import pytest

from rigplane.backends.icom7610.drivers import serial_civ_link as link_module
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.core.serial_open import serial_open_diagnostic
from rigplane.testing.timing import VirtualClock
from rigplane.types import CivFrame

from rigplane_testkit.serial import CivSerialFake
from rigplane_testkit.serial import civ_serial as fake_module

_DEVICE = "civ-serial-fake"  # synthetic node name; no real path is opened

# Virtual seconds advanced per drive step: small enough to land on every
# reply delay, silence edge and vanish switch, large enough to cross a
# 1.5 s receive bound in a few hundred steps.
_DRIVE_STEP_S = 0.01
# Backstop for a driven receive: the link's own virtual timeout always fires
# first, so reaching this means the test (not the code) is stuck.
_STUCK_LIMIT_S = 30.0
# Bound for one reply: the round trip is immediate on the in-memory wire, and
# the longest scripted fault in this file answers after 0.4 s of silence.
_REPLY_TIMEOUT_S = 2.0
# The injected identity-answer delay and how far short of it the "not yet"
# probe elapses: the probe must land strictly before the reply is due.
_IDENTITY_DELAY_S = 0.15
_EARLY_MARGIN_S = 0.01


def _link_for(fake: CivSerialFake) -> SerialCivLink:
    return SerialCivLink(
        device=_DEVICE, open_serial_connection=fake.open_serial_connection
    )


def _scope_virtual_time(
    monkeypatch: pytest.MonkeyPatch, clock: VirtualClock
) -> None:
    """Point the link's and the fake's own ``time`` reads at the virtual clock.

    Loop timers are already virtual (the ``virtual_clock`` fixture installs the
    clock as ``loop.time``); only each module's own ``time.monotonic`` needs
    redirecting, so ``asyncio`` stays real and timer-driven — the
    ``test_sim_cw_text_usb_recovery`` pattern — and ``elapse()`` fires every
    reply, silence window and vanish switch in order.
    """
    for module in (link_module, fake_module):
        clock.scope_to(monkeypatch, module)
        monkeypatch.setattr(module, "asyncio", asyncio)


async def _drive_task(
    task: asyncio.Task[bytes | None], clock: VirtualClock
) -> bytes | None:
    """Drive virtual time until a parked ``link.receive`` task completes.

    Timers are virtual, so ``elapse`` fires every reply, silence edge and
    vanish switch in order; the link's own virtual timeout fires instead of
    hanging when no answer is due.
    """
    spent = 0.0
    while not task.done():
        assert spent < _STUCK_LIMIT_S, "virtual-clock drive made no progress"
        await clock.elapse(_DRIVE_STEP_S)
        spent += _DRIVE_STEP_S
    result: bytes | None = task.result()
    return result


async def _drive_receive(
    link: SerialCivLink, clock: VirtualClock, *, timeout: float
) -> bytes | None:
    """Run one ``link.receive`` to completion, driving virtual time past timers.

    Immediate bytes (the echo, an undelayed answer) need no elapse; a delayed
    or missing answer fires the link's own virtual timeout instead of hanging.
    """
    task = asyncio.ensure_future(link.receive(timeout=timeout))
    return await _drive_task(task, clock)


async def _receive_reply(
    link: SerialCivLink, clock: VirtualClock, *, timeout: float = _REPLY_TIMEOUT_S
) -> CivFrame | None:
    """Receive until the radio's reply arrives, skipping the USB CI-V echo.

    The echo carries ``to_addr == civ_addr`` (it is our own frame returned
    verbatim); the reply is addressed to the controller.
    """
    deadline = clock() + timeout
    while clock() < deadline:
        raw = await _drive_receive(link, clock, timeout=deadline - clock())
        if raw is None:
            return None
        frame = parse_civ_frame(raw)
        if frame.to_addr == CONTROLLER_ADDR:
            return frame
    return None


@pytest.mark.timeout(60)
async def test_frequency_get_set_round_trip_through_the_link(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scope_virtual_time(monkeypatch, virtual_clock)
    fake = CivSerialFake(frequency_hz=14_074_000)
    link = _link_for(fake)
    await link.connect()
    try:
        await link.send_written(build_civ_frame(fake.civ_addr, CONTROLLER_ADDR, 0x03))
        reply = await _receive_reply(link, virtual_clock)
        assert reply is not None
        assert reply.command == 0x03
        assert reply.data == b"\x00\x40\x07\x14\x00"

        await link.send_written(
            build_civ_frame(
                fake.civ_addr, CONTROLLER_ADDR, 0x05, data=b"\x00\x50\x13\x07\x00"
            )
        )
        ack = await _receive_reply(link, virtual_clock)
        assert ack is not None
        assert ack.command == 0xFB
        assert fake.frequency_hz == 7_135_000

        await link.send_written(build_civ_frame(fake.civ_addr, CONTROLLER_ADDR, 0x03))
        reply = await _receive_reply(link, virtual_clock)
        assert reply is not None
        assert reply.data == b"\x00\x50\x13\x07\x00"
    finally:
        await link.disconnect()
    assert not link.connected


@pytest.mark.timeout(60)
async def test_identity_read_through_the_link(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scope_virtual_time(monkeypatch, virtual_clock)
    fake = CivSerialFake()
    link = _link_for(fake)
    await link.connect()
    try:
        await link.send_written(
            build_civ_frame(fake.civ_addr, CONTROLLER_ADDR, 0x19, sub=0x00)
        )
        reply = await _receive_reply(link, virtual_clock)
        assert reply is not None
        assert (reply.command, reply.sub) == (0x19, 0x00)
        assert reply.from_addr == fake.civ_addr
        assert reply.data == fake.model_id
    finally:
        await link.disconnect()


@pytest.mark.timeout(60)
async def test_delayed_identity_answer_through_the_link(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scope_virtual_time(monkeypatch, virtual_clock)
    fake = CivSerialFake()
    fake.delay_identity_answer(_IDENTITY_DELAY_S)
    link = _link_for(fake)
    await link.connect()
    try:
        await link.send_written(
            build_civ_frame(fake.civ_addr, CONTROLLER_ADDR, 0x19, sub=0x00)
        )
        # The write has landed, so the reply is due exactly
        # ``_IDENTITY_DELAY_S`` later on the virtual clock; the echo is
        # already on the wire. The probe instant is measured from here, so
        # the drive step the echo consume takes stays inside the budget.
        request_t = virtual_clock()
        echo_raw = await _drive_receive(
            link, virtual_clock, timeout=_REPLY_TIMEOUT_S
        )
        assert echo_raw is not None
        assert parse_civ_frame(echo_raw).to_addr == fake.civ_addr
        # Park a real positive-timeout receive before the reply is due: a
        # zero-timeout probe only checks already-parsed frames and would miss
        # an early answer still sitting in the fake's reader, but this task
        # completes as soon as the reply lands. Just short of the injected
        # delay — the bound the old wall-clock ``elapsed >= 0.15`` pinned —
        # it must still be pending; past the delay the answer lands with the
        # model id intact.
        reply_task = asyncio.ensure_future(
            link.receive(timeout=_REPLY_TIMEOUT_S)
        )
        try:
            probe_t = request_t + _IDENTITY_DELAY_S - _EARLY_MARGIN_S
            while virtual_clock() < probe_t:
                await virtual_clock.elapse(
                    min(_DRIVE_STEP_S, probe_t - virtual_clock())
                )
            assert not reply_task.done(), (
                "identity reply arrived before its delay"
            )
            reply_raw = await _drive_task(reply_task, virtual_clock)
        finally:
            if not reply_task.done():
                reply_task.cancel()
        assert reply_raw is not None
        assert parse_civ_frame(reply_raw).data == fake.model_id
    finally:
        await link.disconnect()


@pytest.mark.timeout(60)
async def test_silent_link_reads_as_no_answer_while_staying_connected(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOR-2861: silence is a receive timeout, not a disconnect or an error."""
    _scope_virtual_time(monkeypatch, virtual_clock)
    fake = CivSerialFake()
    link = _link_for(fake)
    await link.connect()
    try:
        silence_s = 0.4
        fake.silence(silence_s)
        await link.send_written(build_civ_frame(fake.civ_addr, CONTROLLER_ADDR, 0x03))
        assert await _receive_reply(link, virtual_clock, timeout=0.3) is None
        assert link.connected
        assert link.healthy

        # A write issued during the window is swallowed with the rest, so the
        # recovery probe must go out only after the silence has lapsed.
        await virtual_clock.elapse(0.2)
        await link.send_written(build_civ_frame(fake.civ_addr, CONTROLLER_ADDR, 0x03))
        reply = await _receive_reply(link, virtual_clock, timeout=1.0)
        assert reply is not None  # the window lapsed; the radio answers again
        assert reply.command == 0x03
    finally:
        await link.disconnect()


@pytest.mark.timeout(60)
async def test_usb_vanish_unhealthy_then_reopen_reports_serial_not_found(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scope_virtual_time(monkeypatch, virtual_clock)
    fake = CivSerialFake()
    link = _link_for(fake)
    await link.connect()
    fake.usb_vanish(at=0.02)
    try:
        # The vanished device raises ENODEV on the wire: the link's read path
        # treats it as recoverable, drops healthy, and receive() times out.
        assert await _drive_receive(link, virtual_clock, timeout=1.5) is None
        assert not link.healthy
    finally:
        await link.disconnect()

    # Reopening while the device is still gone surfaces the OSError that
    # serial_open_diagnostic maps for a disappeared device.
    with pytest.raises(OSError) as exc_info:
        await link.connect()
    assert exc_info.value.errno == errno.ENODEV
    assert serial_open_diagnostic(exc_info.value) == "serial_not_found: ENODEV"

    fake.usb_reappear(after=0.05)
    await virtual_clock.elapse(0.1)  # let the device reappear
    await link.connect()
    try:
        await link.send_written(
            build_civ_frame(fake.civ_addr, CONTROLLER_ADDR, 0x19, sub=0x00)
        )
        reply = await _receive_reply(link, virtual_clock)
        assert reply is not None
        assert reply.data == fake.model_id
    finally:
        await link.disconnect()
