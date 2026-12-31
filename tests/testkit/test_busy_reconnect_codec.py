"""A busy refusal after the first connect is a held session, not a codec verdict.

MOR-6438: the rx codec already worked once, so it must survive the refusal,
and the refused login must go back to the radio. The simulator runs in its
default (not single-owner) mode, where a token-remove carrying the live token
retires it: ``sim.token`` changing after a refusal is the login coming back.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator
from typing import Any

import pytest

from rigplane.audio.route import AudioConfigSource
from rigplane.core.exceptions import RadioSessionBusyError
from rigplane.profiles import RadioProfile
from rigplane.radio import IcomRadio
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.testing.timing import await_until
from rigplane.types import AudioCodec

from rigplane_testkit.icom import MockIcomRadio

from _perf_helpers import fast_connect

pytestmark = pytest.mark.realtime(
    reason="real UDP sockets and reboot timers of the simulator"
)

_STEREO = AudioCodec.PCM_2CH_16BIT
_BUSY_UNTIL_FREED_S = 3600.0


@pytest.fixture
async def sim() -> AsyncGenerator[MockIcomRadio]:
    server = MockIcomRadio()
    await server.start()
    yield server
    await server.stop()


def _client(sim: MockIcomRadio, source: AudioConfigSource, **kwargs: Any) -> IcomRadio:
    """A stereo client whose codec comes from ``source``."""
    if source is AudioConfigSource.EXPLICIT:
        kwargs |= {"model": "IC-7610", "audio_codec_explicit": True}
    else:
        # No codec preference in the profile: the stereo is the global default.
        kwargs["profile"] = RadioProfile(
            id="test-lan",
            model="Test LAN",
            civ_addr=0x98,
            receiver_count=1,
            capabilities=frozenset({"lan"}),
            cmd29_routes=frozenset(),
            has_lan=True,
        )
    radio = IcomRadio(
        host="127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        timeout=5.0,
        audio_codec=_STEREO,
        **kwargs,
    )
    assert radio.audio_stream_contract.rx_codec_source is source
    return radio


async def _reboot(sim: MockIcomRadio, *, busy_for: float) -> None:
    before = sim.reboot_count
    sim.reboot(at=0.0, down_for=0.0, busy_for=busy_for)
    await await_until(
        lambda: sim.reboot_count > before,
        timeout=10.0,
        description="the simulator to reboot",
    )


_SOURCES = pytest.mark.parametrize(
    "source", [AudioConfigSource.GLOBAL_DEFAULT, AudioConfigSource.EXPLICIT]
)


@_SOURCES
async def test_user_connect_refused_busy_keeps_codec_and_returns_login(
    sim: MockIcomRadio, source: AudioConfigSource
) -> None:
    radio = _client(sim, source)
    with fast_connect():
        await radio.connect()
        await radio.disconnect()
        await _reboot(sim, busy_for=_BUSY_UNTIL_FREED_S)
        logins, refused = sim.login_count, sim.token

        with pytest.raises(RadioSessionBusyError):
            await radio.connect()

        assert sim.login_count == logins + 1
        assert sim.busy_rejects == 1
        await await_until(
            lambda: sim.token != refused,
            timeout=5.0,
            description="the refused login to come back to the radio",
        )

        await _reboot(sim, busy_for=0.0)
        try:
            await radio.connect()
            assert radio.audio_stream_contract.rx_codec is _STEREO
            assert radio.audio_stream_contract.rx_codec_source is source
        finally:
            await radio.disconnect()


@_SOURCES
async def test_automatic_reconnect_refused_busy_logs_in_afresh_same_codec(
    sim: MockIcomRadio,
    source: AudioConfigSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "rigplane.runtime._control_phase.ControlPhaseRuntime._STATUS_REJECT_COOLDOWN",
        1.0,
    )
    radio = _client(
        sim, source, auto_reconnect=True, reconnect_delay=0.2, reconnect_max_delay=0.5
    )

    async def _poll() -> None:
        while True:
            with contextlib.suppress(Exception):
                await radio.get_freq()
            await asyncio.sleep(0.2)  # real-time: stands in for the web poller

    with fast_connect():
        await radio.connect()
        logins, token = sim.login_count, sim.token
        poller = asyncio.create_task(_poll())
        try:
            # The radio stays busy until the test has seen a refusal. A
            # clock-sized window had to outlive the client's own 2 s wait for
            # a login the dark phase swallowed, and a loaded runner can
            # stretch that wait past any window (MOR-6908).
            sim.reboot(at=0.0, down_for=0.5, busy_for=_BUSY_UNTIL_FREED_S, notice=True)
            # One 20 s budget for the whole recovery, refusal and grant together.
            async with asyncio.timeout(20.0):
                await await_until(
                    lambda: sim.busy_rejects >= 1,
                    timeout=20.0,
                    description="the automatic reconnect to be refused busy",
                )
                # The radio is free to hold a session now.
                sim._busy_until = 0.0  # noqa: SLF001
                await await_until(
                    lambda: (
                        sim.token != token
                        and radio._token == sim.token
                        and radio.conn_state is RadioConnectionState.CONNECTED
                    ),
                    timeout=20.0,
                    description="the automatic reconnect to be granted",
                )
            # One conninfo per login: every refusal was followed by a fresh
            # login, never by a second request on the refused one.
            assert sim.busy_rejects >= 1
            assert sim.login_count - logins == sim.busy_rejects + 1
            assert radio.audio_stream_contract.rx_codec is _STEREO
            assert radio.audio_stream_contract.rx_codec_source is source
        finally:
            poller.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await poller
            await radio.disconnect()
