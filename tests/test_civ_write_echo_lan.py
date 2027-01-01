"""Writes confirmed by the radio's echo, end to end (MOR-4436).

Against the LAN simulator in ``write_confirmation="echo"`` mode a SET is
answered by the byte-identical echo instead of FB: a blocking write
succeeds, a fire-and-forget sink drains, and the echo still feeds the
state store. The default FB mode is pinned unchanged.
"""

from __future__ import annotations

import logging
from typing import Literal

import pytest

from rigplane import IC_7610_ADDR
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_ack_nak
from rigplane.core.tx_observation import (
    OBSERVED_PTT_PATH,
    ObservedPtt,
    TxMeterLog,
    project_observed_ptt,
)
from rigplane.core.tx_safety import TxOwner, TxSource
from rigplane.profiles import get_radio_profile
from rigplane.exceptions import TimeoutError as CivTimeoutError
from rigplane.radio import IcomRadio
from rigplane.runtime.managed_radio_runtime import ManagedRadioRuntime
from rigplane.runtime.tx_interlock import RfState, resolve_rf_state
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
            # The wire byte itself: ``get_rf_power`` converts it for a radio
            # with its own LAN power scale (G7250, MOR-6506).
            readback = await radio.send_civ(0x14, 0x0A)
            assert readback is not None
            assert readback.data == _bcd2(200)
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
            assert field.source.source == "write_echo"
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
@pytest.mark.parametrize(
    ("model", "confirmation", "stays_keyed"),
    [
        pytest.param("IC-7610", "ack", False, id="fb"),
        pytest.param("G7250", "echo", False, id="echo-releases"),
        pytest.param("G7250", "echo", True, id="echo-stays-keyed"),
    ],
)
async def test_ptt_write_confirmation_and_readback_have_distinct_sources(
    model: str,
    confirmation: Literal["ack", "echo"],
    stays_keyed: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    profile = get_radio_profile(model)
    sim = MockIcomRadio(
        radio_addr=profile.civ_addr,
        write_confirmation=confirmation,
        stateful_ptt=True,
        unsolicited_civ=False,
    )
    sim.model_id = bytes([profile.civ_addr])
    await sim.start()
    try:
        radio = await _connect(sim, model=model)
        caplog.set_level(logging.INFO, logger="rigplane.core.tx_observation")
        meter_log = TxMeterLog()
        unsubscribe = radio.state_store.subscribe_observations(meter_log.on_observation)
        try:
            keyed = await radio.send_civ(0x1C, 0x00, data=b"\x01")
            assert keyed is not None and parse_ack_nak(keyed) is True
            assert sim.ptt_on
            if confirmation == "echo":
                snapshot = radio.state_store.snapshot()
                assert project_observed_ptt(snapshot) is ObservedPtt.ON
                assert snapshot.field(OBSERVED_PTT_PATH).source.source == "write_echo"
            if stays_keyed:
                sim.ignored_civ_commands.add((0x1C, 0x00))
            released = await radio.send_civ(0x1C, 0x00, data=b"\x00")
            sim.ignored_civ_commands.clear()
            assert released is not None and parse_ack_nak(released) is True
            assert sim.ptt_on is stays_keyed
            if confirmation == "echo":
                # MOR-7035: the echo says that the OFF arrived, not that the
                # radio obeyed. Only the radio's own answer below clears TX.
                snapshot = radio.state_store.snapshot()
                assert project_observed_ptt(snapshot) is ObservedPtt.ON
                assert resolve_rf_state(snapshot) is RfState.TX
            assert "tx.meters.start" not in caplog.text
            reading = await radio.read_transmit_state()
            assert reading.verified_readback and reading.value is stays_keyed
            snapshot = radio.state_store.snapshot()
            assert project_observed_ptt(snapshot) is (
                ObservedPtt.ON if stays_keyed else ObservedPtt.OFF
            )
            assert snapshot.field(OBSERVED_PTT_PATH).source.source == "poll_response"
            assert resolve_rf_state(snapshot) is (
                RfState.TX if stays_keyed else RfState.RX
            )
            assert ("tx.meters.start" in caplog.text) is stays_keyed
        finally:
            unsubscribe()
            sim._set_simulated_ptt(False, wire_set=False)  # noqa: SLF001
            await radio.disconnect()
    finally:
        await sim.stop()


@pytest.mark.asyncio
async def test_the_old_ptt_mirror_is_cleared_by_the_radios_answer_only() -> None:
    """MOR-7035: ``RadioState.ptt`` never ages, so an echoed off may not clear it.

    rigctld falls back to it, and the scope session waits for its receive.
    """
    profile = get_radio_profile("G7250")
    sim = MockIcomRadio(
        radio_addr=profile.civ_addr,
        write_confirmation="echo",
        stateful_ptt=True,
        unsolicited_civ=False,
    )
    sim.model_id = bytes([profile.civ_addr])
    await sim.start()
    try:
        radio = await _connect(sim, model="G7250")
        try:
            await radio.send_civ(0x1C, 0x00, data=b"\x01")
            assert sim.ptt_on and radio.radio_state.ptt
            await radio.send_civ(0x1C, 0x00, data=b"\x00")
            assert not sim.ptt_on
            assert radio.radio_state.ptt
            assert (await radio.read_transmit_state()).value is False
            assert not radio.radio_state.ptt
        finally:
            sim._set_simulated_ptt(False, wire_set=False)  # noqa: SLF001
            await radio.disconnect()
    finally:
        await sim.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("stays_keyed", [False, True], ids=["releases", "stays-keyed"])
async def test_a_lost_echo_of_the_off_never_shows_receive_early(
    stays_keyed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOR-7035: without the echo, too, only the radio's answer clears TX.

    The answer to a PTT read in receive has the same bytes as the echo of the
    OFF, so a lost echo must neither swallow that answer nor stand in for it.
    """
    profile = get_radio_profile("G7250")
    sim = MockIcomRadio(
        radio_addr=profile.civ_addr,
        write_confirmation="echo",
        stateful_ptt=True,
        unsolicited_civ=False,
    )
    sim.model_id = bytes([profile.civ_addr])
    dispatch = sim._dispatch_civ  # noqa: SLF001

    def lose_the_echo(cmd: int, payload: bytes, from_addr: int) -> bytes | None:
        reply = dispatch(cmd, payload, from_addr)
        return None if (cmd, payload) == (0x1C, b"\x00\x00") else reply

    monkeypatch.setattr(sim, "_dispatch_civ", lose_the_echo)
    await sim.start()
    try:
        radio = await _connect(sim, model="G7250")
        try:
            await radio.send_civ(0x1C, 0x00, data=b"\x01")
            assert sim.ptt_on
            if stays_keyed:
                sim.ignored_civ_commands.add((0x1C, 0x00))
            with pytest.raises(CivTimeoutError):
                await radio.send_civ(0x1C, 0x00, data=b"\x00")
            sim.ignored_civ_commands.clear()
            assert sim.ptt_on is stays_keyed
            snapshot = radio.state_store.snapshot()
            assert project_observed_ptt(snapshot) is not ObservedPtt.OFF
            assert resolve_rf_state(snapshot) is not RfState.RX

            reading = await radio.read_transmit_state()

            assert reading.verified_readback and reading.value is stays_keyed
            snapshot = radio.state_store.snapshot()
            assert project_observed_ptt(snapshot) is (
                ObservedPtt.ON if stays_keyed else ObservedPtt.OFF
            )
            assert snapshot.field(OBSERVED_PTT_PATH).source.source == "poll_response"
        finally:
            sim._set_simulated_ptt(False, wire_set=False)  # noqa: SLF001
            await radio.disconnect()
    finally:
        await sim.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("confirmation", "stays_keyed"),
    [
        pytest.param("ack", False, id="ack-releases"),
        pytest.param("ack", True, id="ack-stays-keyed"),
        pytest.param("echo", False, id="echo-releases"),
        pytest.param("echo", True, id="echo-stays-keyed"),
    ],
)
async def test_managed_release_waits_for_the_radios_own_answer(
    confirmation: Literal["ack", "echo"], stays_keyed: bool
) -> None:
    """MOR-7059: without the transmit authority the off goes out
    fire-and-forget and the supervisor reads PTT right after it. On a
    radio that echoes the off, the echo has the same bytes as a receive
    readback: it must neither be stored as one nor settle that read, so
    a radio that keeps transmitting is not shown as receiving and its
    release stays owed until the radio's own answer arrives. A radio
    that confirms with FB behaves as before.
    """
    profile = get_radio_profile("G7250")
    sim = MockIcomRadio(
        radio_addr=profile.civ_addr,
        write_confirmation=confirmation,
        stateful_ptt=True,
        unsolicited_civ=False,
    )
    sim.model_id = bytes([profile.civ_addr])
    await sim.start()
    try:
        radio = await _connect(sim, model="G7250")
        try:
            # The supervisor the connection itself armed, as ``serve`` uses it.
            runtime = radio.managed_tx
            assert isinstance(runtime, ManagedRadioRuntime)
            owner = TxOwner(TxSource.WEBSOCKET, "web-1")
            await runtime.request_on(owner)
            assert sim.ptt_on
            lease_id = runtime.tx_snapshot.lease_id
            assert lease_id is not None
            # The radio also repeats the key itself. Let that settle, so that
            # only the off is counted below.
            ledger = radio._civ_runtime._ptt_reply_ledger  # noqa: SLF001
            await await_until(ledger.eligible, timeout=5.0)
            orphans_before_off = ledger.orphan_count
            if stays_keyed:
                sim.ignored_civ_commands.add((0x1C, 0x00))
            await runtime.request_off(owner, lease_id)
            assert sim.ptt_on is stays_keyed
            snapshot = radio.state_store.snapshot()
            assert project_observed_ptt(snapshot) is (
                ObservedPtt.ON if stays_keyed else ObservedPtt.OFF
            )
            if stays_keyed:
                # The echo counted for nothing: the release is still owed.
                assert runtime.tx_snapshot.lease_id is not None
                sim.ignored_civ_commands.clear()
                await await_until(
                    lambda: runtime.tx_snapshot.lease_id is None,
                    timeout=10.0,
                    description="release confirms after the radio obeys",
                )
            else:
                assert runtime.tx_snapshot.lease_id is None
                assert resolve_rf_state(snapshot) is RfState.RX
                assert (
                    snapshot.field(OBSERVED_PTT_PATH).source.source == "poll_response"
                )
                assert ledger.orphan_count == orphans_before_off
        finally:
            sim.ignored_civ_commands.clear()
            sim._set_simulated_ptt(False, wire_set=False)  # noqa: SLF001
            await radio.disconnect()
    finally:
        await sim.stop()
