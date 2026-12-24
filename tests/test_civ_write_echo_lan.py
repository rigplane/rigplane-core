"""Writes confirmed by the radio's echo, end to end (MOR-4436).

Against the LAN simulator in ``write_confirmation="echo"`` mode a SET is
answered by the byte-identical echo instead of FB: a blocking write
succeeds, a fire-and-forget sink drains, and the echo still feeds the
state store. The default FB mode is pinned unchanged.
"""

from __future__ import annotations

from typing import Literal

import pytest

from rigplane import IC_7610_ADDR
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_ack_nak
from rigplane.profiles import get_radio_profile
from rigplane.radio import IcomRadio
from rigplane.runtime.managed_tx_state import (
    ActuationOperation,
    ActuationResult,
    EffectToken,
)
from rigplane.testing.timing import await_until
from rigplane_testkit.icom import MockIcomRadio

from _perf_helpers import fast_connect


def _bcd2(value: int) -> bytes:
    """Encode a 0-255 value as 2-byte BCD, the 0x14 level wire format."""
    digits = f"{value:04d}"
    return bytes(
        [(int(digits[0]) << 4) | int(digits[1]), (int(digits[2]) << 4) | int(digits[3])]
    )


async def _connect(sim: MockIcomRadio, model: str = "IC-7610") -> IcomRadio:
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        timeout=2.0,
        model=model,
    )
    with fast_connect():
        await radio.connect()
    return radio


@pytest.mark.asyncio
async def test_blocking_write_succeeds_against_echo_radio() -> None:
    sim = MockIcomRadio(write_confirmation="echo")
    await sim.start()
    try:
        radio = await _connect(sim)
        try:
            result = await radio.send_civ_transaction(
                0x14, 0x0A, data=_bcd2(200), expect="ack", timeout=2.0
            )
        finally:
            await radio.disconnect()
    finally:
        await sim.stop()
    assert result.status == "ack"
    # The synthesized FB was never on the wire: its bytes are the
    # canonical rebuild, never another frame's remembered bytes.
    assert result.frame_bytes == build_civ_frame(CONTROLLER_ADDR, IC_7610_ADDR, 0xFB)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-7610", "G7250"])
async def test_blocking_write_via_send_civ_succeeds_against_echo_radio(
    model: str,
) -> None:
    """The commander's blocking write path resolves an echo-confirmed SET.

    ``send_civ`` with ``wait_response=True`` registers the write identity on
    the commander's ACK waiter (``_execute_civ_raw``); the radio's
    byte-identical echo resolves it, the returned frame parses as an ACK,
    and a readback shows the applied value. Parametrized over the IC-7610
    and G7250 CI-V addresses from the loaded profiles: the mechanism is
    address-agnostic.
    """
    profile = get_radio_profile(model)
    sim = MockIcomRadio(write_confirmation="echo", radio_addr=profile.civ_addr)
    await sim.start()
    try:
        radio = await _connect(sim, model=model)
        try:
            result = await radio.send_civ(
                0x14, 0x0A, data=_bcd2(200), wait_response=True
            )
            assert result is not None
            assert parse_ack_nak(result) is True
            assert await radio.get_rf_power() == 200
        finally:
            await radio.disconnect()
    finally:
        await sim.stop()


@pytest.mark.asyncio
async def test_fire_and_forget_write_sink_retired_by_echo() -> None:
    sim = MockIcomRadio(write_confirmation="echo")
    await sim.start()
    try:
        radio = await _connect(sim)
        try:
            await radio.set_rf_power(200)
            await await_until(
                lambda: radio._civ_request_tracker.ack_sink_count == 0,  # noqa: SLF001
                timeout=2.0,
                description="echo retires the fire-and-forget write sink",
            )
            assert await radio.get_rf_power() == 200
        finally:
            await radio.disconnect()
    finally:
        await sim.stop()


@pytest.mark.asyncio
async def test_answer_without_pending_write_updates_state() -> None:
    sim = MockIcomRadio()
    await sim.start()
    try:
        radio = await _connect(sim)
        try:
            assert await radio.get_rf_power() == 100
            field = radio._state_store.snapshot().field(  # noqa: SLF001
                "global.operator_controls.power_level"
            )
            assert field.value == pytest.approx(100 / 255)
        finally:
            await radio.disconnect()
    finally:
        await sim.stop()


@pytest.mark.asyncio
async def test_echo_confirming_write_also_updates_state() -> None:
    sim = MockIcomRadio(write_confirmation="echo")
    await sim.start()
    try:
        radio = await _connect(sim)
        try:
            result = await radio.send_civ_transaction(
                0x14, 0x0A, data=_bcd2(200), expect="ack", timeout=2.0
            )
            assert result.status == "ack"
            field = radio._state_store.snapshot().field(  # noqa: SLF001
                "global.operator_controls.power_level"
            )
            assert field.value == pytest.approx(200 / 255)
            assert await radio.get_rf_power() == 200
        finally:
            await radio.disconnect()
    finally:
        await sim.stop()


@pytest.mark.asyncio
async def test_blocking_write_still_acks_with_fb() -> None:
    sim = MockIcomRadio()
    await sim.start()
    try:
        radio = await _connect(sim)
        try:
            result = await radio.send_civ_transaction(
                0x14, 0x0A, data=_bcd2(200), expect="ack", timeout=2.0
            )
        finally:
            await radio.disconnect()
    finally:
        await sim.stop()
    assert result.status == "ack"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-7610", "G7250"])
@pytest.mark.parametrize("confirmation", ["ack", "echo"])
async def test_a_confirmed_unkey_is_accepted_while_the_radio_keeps_transmitting(
    confirmation: Literal["ack", "echo"], model: str
) -> None:
    """A confirmed PTT-off says the write arrived, not that TX ended (MOR-6459).

    The radio confirms the unkey, by FB or by its echo, and stays keyed. The
    actuator reports ACCEPTED, which clears the owed release; only the TX-state
    read tells the truth. This records today's behaviour; a release that is
    read back must change it.
    """
    profile = get_radio_profile(model)
    sim = MockIcomRadio(
        write_confirmation=confirmation,
        radio_addr=profile.civ_addr,
        stateful_ptt=True,
    )
    honour = sim._set_simulated_ptt  # noqa: SLF001
    unkeys: list[bool] = []

    def confirmed_but_kept(on: bool, *, wire_set: bool) -> None:
        if wire_set and not on:
            unkeys.append(on)
            return
        honour(on, wire_set=wire_set)

    sim._set_simulated_ptt = confirmed_but_kept  # type: ignore[method-assign]  # noqa: SLF001
    await sim.start()
    try:
        radio = await _connect(sim, model=model)
        try:
            for attempt, operation in enumerate(
                (ActuationOperation.PTT_ON, ActuationOperation.FORCE_RECEIVE)
            ):
                result = await radio.actuate(
                    EffectToken(1, 1, str(attempt)), operation, is_current=lambda: True
                )
                assert result is ActuationResult.ACCEPTED
            assert unkeys == [False]
            assert sim.ptt_on

            reply = await radio.send_civ(0x1C, 0x00, wait_response=True)
            assert reply is not None
            assert (reply.command, reply.sub, reply.data) == (0x1C, 0x00, b"\x01")
        finally:
            await radio.disconnect()
    finally:
        await sim.stop()
