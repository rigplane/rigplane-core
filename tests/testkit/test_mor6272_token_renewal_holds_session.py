"""MOR-6272: a live production client keeps its LAN session across renewals.

The Pro packaged simulator builds its IC-7610 personality through
``MockIcomRadio`` without tuning the keepalive hold, so the session lives
under the constructor default. That default must hold a live, pinging
client past the production 60 s token-renewal cadence the way the
recorded IC-7610 does (dead-session hold 83.4-85.9 s, MOR-3391; a renewal
with the live token answered 00000000, MOR-3349): otherwise the hold
expires on ordinary ping jitter, the token epoch ends, and the first
renewal comes back ffffffff — the client escalates to a full reconnect,
tearing down CI-V and audio and releasing managed transmit, about every
61 seconds.

The test below holds a connected production client with CI-V flowing for
three virtual minutes across several renewal intervals and pins no
reconnect: one login, the token never retired, every renewal answered OK.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from rigplane.core import civ as civ_module, transport
from rigplane.core.exceptions import RigplaneError
from rigplane.profiles import resolve_radio_profile
from rigplane.runtime import (
    _civ_rx,
    _control_phase,
    _dual_rx_runtime,
    radio as radio_module,
    radio_reconnect,
    session_lifecycle,
    startup_checks,
)
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.runtime.radio import IcomRadio
from rigplane.testing.timing import VirtualClock, await_until, await_until_released
from rigplane_testkit.icom import MockIcomRadio, simulator
from testkit.ic7610_fakes import ic7610_lan_fake

pytestmark = pytest.mark.timeout(120)

_FREQUENCY_HZ = 14_074_000
_THREE_MINUTES_S = 180.0
_POLL_STEP_S = 5.0


@pytest.fixture
async def held_radio(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[IcomRadio, MockIcomRadio, VirtualClock, float, float]]:
    """A production client on the packaged-sim shape: default hold.

    ``single_owner`` models the real radio's one session, while the hold
    stays at the constructor default — the configuration the Pro packaged
    simulator runs with. Same virtual-clock scoping as the
    ``running_radio`` fixture in
    ``test_lan_recovery_after_link_degradation.py``.
    """
    # The CI-V tracker stamps waiters with time.monotonic() while _civ_rx
    # prunes them on the virtual clock, so both sides need the one clock.
    # (civ has a plain `import asyncio`, so the rebind below is harmless.)
    for module in (
        _civ_rx,
        _control_phase,
        civ_module,
        _dual_rx_runtime,
        radio_module,
        radio_reconnect,
        session_lifecycle,
        simulator,
        startup_checks,
        transport,
    ):
        virtual_clock.scope_to(monkeypatch, module)
        monkeypatch.setattr(module, "asyncio", asyncio)

    sim = ic7610_lan_fake(single_owner=True)
    sim.set_frequency(_FREQUENCY_HZ)
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        profile=resolve_radio_profile(model="IC-7610"),
        auto_reconnect=True,
        # A timed-out read must count as lost, not be answered from the cache.
        cache_ttl_s={"freq": 0.0},
    )
    connect = asyncio.create_task(radio.connect())
    try:
        # The replies cross real UDP sockets. A jump of 20 virtual seconds
        # spends the login deadline while a late reply is still in the kernel,
        # so the clock is given out at about the pace of real time instead.
        await await_until_released(
            connect.done,
            virtual_clock,
            timeout=60.0,
            step=0.01,
            interval=0.01,
            description="the initial LAN connection",
        )
        connect.result()
        token = sim.token
        started_at = virtual_clock()
        yield radio, sim, virtual_clock, started_at, token
    finally:
        try:
            disconnect = asyncio.create_task(radio.disconnect())
            await virtual_clock.elapse(10.0)
            if disconnect.done():
                disconnect.result()
            else:
                disconnect.cancel()
                await virtual_clock.elapse(10.0)
        finally:
            await sim.stop()


async def test_live_session_survives_three_token_renewals(held_radio) -> None:
    """Three virtual minutes, several renewals, no reconnect, CI-V flowing."""
    radio, sim, clock, started_at, token = held_radio
    phase = radio._control_phase

    # Keep CI-V flowing while virtual time advances: a poll that lands
    # inside a reconnect window may fail, so count successes and pin the
    # total below. A healthy session answers every poll.
    reads = 0
    steps = int(_THREE_MINUTES_S / _POLL_STEP_S)
    for step_index in range(steps):
        # The poll parks on virtual timers (the pacing gap, the answer
        # window) while this body holds the clock: release virtual time
        # until it lands, for every poll, so no poll waits on a clock
        # nobody moves, at about the pace of real time, so a late reply is
        # not taken for a lost one. The wait is bounded in real time.
        poll = asyncio.create_task(radio.get_freq(bypass_cache=True))
        try:
            await await_until_released(
                poll.done,
                clock,
                timeout=30.0,
                step=0.01,
                interval=0.01,
                description=f"the CI-V poll {step_index + 1}/{steps} answering",
            )
        except AssertionError:
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)
            raise
        try:
            hz = await poll
        except (ConnectionError, TimeoutError, OSError, RigplaneError):
            hz = None
        reads += hz == _FREQUENCY_HZ
        await clock.elapse(_POLL_STEP_S)
    assert reads == steps, f"CI-V did not flow the whole window ({reads}/{steps})"

    # Several renewal intervals passed on a live session: the radio still
    # holds the original session, so nothing re-logged-in and the token
    # epoch never ended.
    assert sim.session_held is True
    assert sim.login_count == 1, (
        f"the session reconnected mid-window (logins={sim.login_count})"
    )
    assert sim.token == token, "the token epoch ended mid-window"
    assert radio._token == token

    # The renewals themselves went out and were answered OK: the last
    # answer is at least as fresh as the last send.
    sent = phase._renewal_sent_at
    assert sent is not None, "no token renewal was sent in three minutes"
    # The last renewal may have left during the last step: its reply is still
    # on the socket, so wait for it with the clock held.
    await await_until(
        lambda: (phase._renewal_answered_at or -1.0) >= sent,
        timeout=60.0,
        description="the answer to the last token renewal",
    )
    assert sent - started_at >= 2 * phase.TOKEN_RENEWAL_INTERVAL, (
        f"fewer than two renewal intervals elapsed (sent_at={sent - started_at:.1f}s)"
    )
    answered = phase._renewal_answered_at
    assert answered is not None and answered >= sent, (
        "the last token renewal was not answered OK"
    )

    assert radio.conn_state == RadioConnectionState.CONNECTED
