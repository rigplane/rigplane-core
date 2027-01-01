"""IC-7110 receive over Wi-Fi (LAN), on the simulator (MOR-7006).

No IC-7110 has ever been on the bench: everything here is synthetic and
says so. The production LAN client (``create_radio`` through
``LanBackendConfig(model="IC-7110")``) talks to ``MockIcomRadio`` at the
profile's CI-V address 0xBA, on the virtual clock. ``_bounded`` is the
G7250 LAN journey's driver, imported from that module and not copied:
each step advances the virtual clock while real loopback I/O
interleaves, and only the audio drains wait on real time.

The simulator needs no extension for this radio: with no opt-in a 25/26
selector 00 already names the selected VFO, so MAIN reads work with the
defaults; ``enable_audio``, ``capture_civ_frames`` and
``capture_tx_audio`` are the existing knobs this test turns on.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from rigplane.backends.config import LanBackendConfig
from rigplane.backends.factory import create_radio
from rigplane.core.radio_protocol import RadioIdentityStatus
from rigplane.radio import IcomRadio
from rigplane.testing.timing import VirtualClock, await_until_released
from rigplane.types import AudioCodec

from rigplane_testkit.icom import MockIcomRadio
from rigplane_testkit.icom.simulator_audio import TxAudioFormat
from test_mor4436_g7250_lan_journey import _bounded

_ADDR = 0xBA
_FREQ_MAIN = 14_074_000
_FREQ_LATER = 14_100_000  # where the dial is moved while the link is down

# One 20 ms burst at 48 kHz mono s16 is 1920 bytes; the simulator keeps
# the recorded three-packet split, rounded down to whole sample frames:
# 1920 * 1364 // 3840 = 682, then 1920 - 2 * 682 = 556.
_RX_PACKET_LENS = (682, 682, 556)


def _bodies(sim: MockIcomRadio) -> list[bytes]:
    """Every CI-V body the client put on the wire, whole."""
    return [bytes(frame[4:-1]) for frame in sim.civ_frames_received]


def _drain(sub: Any) -> list[Any]:
    """The live packets queued now; gaps and concealments do not count."""
    got = []
    while True:
        try:
            packet = sub.get_nowait()
        except asyncio.QueueEmpty:
            return got
        if packet is not None and packet.data and not packet.concealed:
            got.append(packet)


async def _collect(
    clock: VirtualClock, sub: Any, count: int, description: str
) -> list[Any]:
    """The next *count* live packets; the simulator sends them on *clock*."""
    got: list[Any] = []

    def enough() -> bool:
        got.extend(_drain(sub))
        return len(got) >= count

    await await_until_released(
        enough, clock, timeout=10.0, step=0.02, description=description
    )
    return got


@pytest.mark.timeout(240)
async def test_ic7110_lan_receive(virtual_clock: VirtualClock) -> None:
    """Connect by name, hear MAIN, survive a drop, key and unkey: transmit
    works like on any other Icom now (the receive-only table is gone)."""
    clock = virtual_clock
    sim = MockIcomRadio(
        radio_addr=_ADDR,
        enable_audio=True,
        capture_civ_frames=True,
        capture_tx_audio=True,
        stateful_ptt=True,
    )
    radio: IcomRadio | None = None
    cleanup_error: BaseException | None = None
    try:
        await sim.start()
        radio = create_radio(
            LanBackendConfig(
                host="127.0.0.1",
                port=sim.control_port,
                username="ic7110",
                password="ic7110",
                # No radio_addr: it must come from the IC-7110 profile,
                # as in a real user's config.
                model="IC-7110",
                auto_reconnect=True,
                reconnect_delay=0.5,
            )
        )
        assert isinstance(radio, IcomRadio)

        # (1) explicit-name connect; MAIN reads by 25 00 / 26 00; S-meter.
        await _bounded(clock, "connect", radio.connect(), 60.0)
        assert radio.connected
        identity = radio.connection_identity
        assert identity is not None
        assert identity.status is RadioIdentityStatus.UNVERIFIED
        assert (
            await _bounded(clock, "get_freq", radio.get_freq(bypass_cache=True), 30.0)
            == _FREQ_MAIN
        )
        assert await _bounded(clock, "get_mode", radio.get_mode(), 30.0) == (
            "USB",
            1,
        )
        assert await _bounded(clock, "get_s_meter", radio.get_s_meter(), 30.0) == 120
        assert {
            b"\x25\x00",
            b"\x26\x00",
            b"\x15\x02",
        } <= set(_bodies(sim))

        # (2) receive sound: what codec_preference promises, on the wire.
        contract = radio.audio_stream_contract
        assert contract.rx_codec is AudioCodec.PCM_1CH_16BIT
        assert contract.rx_channels == 1
        assert contract.rx_sample_rate_hz == 48_000
        assert sim._audio_rx_format is not None  # noqa: SLF001
        assert sim._audio_rx_format.codec == int(AudioCodec.PCM_1CH_16BIT)
        assert sim._audio_rx_format.sample_rate == 48_000
        # The login still names a transmit format (the profile's [audio]
        # tx_codec is PCM mono, as the resolver had fallen back to).
        assert sim.audio_tx_format == TxAudioFormat(
            codec=int(AudioCodec.PCM_1CH_16BIT), sample_rate=48_000
        )
        sub = await _bounded(
            clock,
            "subscribe_rx",
            radio.audio_session.subscribe_rx("ic7110-lan-receive"),
            30.0,
        )
        try:
            first = await _collect(clock, sub, 9, "RX audio at the client")
            assert {len(packet.data) for packet in first} == set(_RX_PACKET_LENS)

            # (3) the link drops while sound runs, then returns: a second
            # login, not the first session living on. Keyed across the
            # drop, the fake ends unkeyed (power-off always releases
            # simulated PTT, in both session-loss modes).
            assert sim.login_count == 1
            await _bounded(clock, "set_ptt(True)", radio.set_ptt(True), 10.0)
            assert sim.ptt_on
            sim.reboot(at=0.0, down_for=2.0, busy_for=0.5)
            sim._frequency = _FREQ_LATER  # noqa: SLF001

            async def _wait_later() -> None:
                while True:
                    try:
                        freq = await radio.get_freq(bypass_cache=True)
                        if sim.login_count > 1 and freq == _FREQ_LATER:
                            return
                    except Exception:  # noqa: BLE001 — reads fail while down
                        pass
                    await asyncio.sleep(0.5)

            await _bounded(clock, "relogin after the drop", _wait_later(), 90.0)
            assert sim.reboot_count == 1
            assert not sim.ptt_on
            assert await _bounded(clock, "get_mode", radio.get_mode(), 30.0) == (
                "USB",
                1,
            )
            _drain(sub)  # what the first stream had delivered
            await _collect(clock, sub, 3, "RX audio after the return")
            # How old the sound is when it leaves the receive buffer.
            stats = radio.get_audio_stats()
            assert stats["state"] == "receiving"
            assert 0 < stats["estimated_latency_ms"] < 1000
            assert stats["tx_packets_sent"] == 0

            # (4) transmit works: key and unkey reach the radio, ptt
            # follows, and the PTT read-back agrees both times.
            baseline = set(_bodies(sim))
            await _bounded(clock, "set_ptt(True)", radio.set_ptt(True), 10.0)

            async def _keyed() -> None:
                while b"\x1c\x00\x01" not in _bodies(sim):
                    await asyncio.sleep(0.05)

            await _bounded(clock, "the key-down", _keyed(), 30.0)
            assert sim.ptt_on
            keyed_read = await _bounded(
                clock,
                "ptt read-back keyed",
                radio.send_civ(0x1C, sub=0x00),
                30.0,
            )
            assert keyed_read is not None and bytes(keyed_read.data) == b"\x01"
            await _bounded(clock, "set_ptt(False)", radio.set_ptt(False), 10.0)

            async def _released() -> None:
                while b"\x1c\x00\x00" not in _bodies(sim):
                    await asyncio.sleep(0.05)

            await _bounded(clock, "the transmit release", _released(), 30.0)
            assert not sim.ptt_on
            released_read = await _bounded(
                clock,
                "ptt read-back released",
                radio.send_civ(0x1C, sub=0x00),
                30.0,
            )
            assert released_read is not None and bytes(released_read.data) == b"\x00"
            assert radio.get_audio_stats()["state"] == "receiving"
        finally:
            await _bounded(clock, "sub.release", sub.release(), 10.0)

        await _bounded(clock, "disconnect", radio.disconnect(), 10.0)
        assert not radio.connected

        # Over connect, reconnect, key/unkey and disconnect, nothing left
        # beyond what the polls had already sent plus the two PTT frames
        # (a keyed radio also answers the TX-only meter polls).
        seen = _bodies(sim)
        assert seen, "the radio was never asked anything"
        key_frames = {b"\x1c\x00\x01", b"\x1c\x00\x00"}
        tx_meters = {bytes([0x15, sub]) for sub in (0x11, 0x12, 0x13, 0x14, 0x15, 0x16)}
        assert key_frames <= set(seen)
        other = set(seen) - baseline - key_frames - tx_meters
        assert not other, [body.hex() for body in other]
        assert sim.audio_tx_frames == []
        assert sim.audio_tx_pcm() == b""
    finally:
        if radio is not None:
            try:
                await _bounded(clock, "disconnect", radio.disconnect(), 10.0)
            except BaseException as exc:  # noqa: BLE001
                cleanup_error = exc
        await sim.stop()
    if cleanup_error is not None:
        raise cleanup_error
