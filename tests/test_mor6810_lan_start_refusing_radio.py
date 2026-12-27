"""MOR-6810: a LAN radio refusing every request at start-up is served not-ready.

Production stack over the IC-7610 LAN simulator, in the ``rigplane web``
order: connect first, then serve. The radio keeps its session and answers
each CI-V request ``FA`` — what a switched-off radio does on USB
(MOR-5777) and what one customer's IC-7610 did over LAN. The start-up gate
used to abort that start as if the radio answered other reads and refused
one, so the station never came up. It now serves not-ready, says the radio
looks switched off, and is ready again by itself when the radio answers.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator

import pytest

from rigplane.core.acquisition_scheduler import AcquisitionScheduler
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.runtime.radio import IcomRadio
from rigplane.testing.timing import await_until
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import _observed_paths
from rigplane_testkit.icom import MockIcomRadio
from test_mor4382_lan_reconnect_state import _DEADLINE_S, _wait_state
from testkit.ic7610_fakes import ic7610_lan_fake

FREQ = FieldPath.active("main", "freq_mode", "freq_hz")
MODE = FieldPath.active("main", "freq_mode", "mode")


@contextlib.asynccontextmanager
async def _served_while_refusing() -> AsyncIterator[
    tuple[WebServer, IcomRadio, MockIcomRadio]
]:
    """Connect, then serve, against a radio that refuses every CI-V request.

    The answer window is the ``rigplane web`` default (``--timeout 5``,
    capped at 2 s for reads), so the refusal latch trips 4 s after the
    first ``FA``.
    """

    sim = ic7610_lan_fake()
    sim.refused_civ_commands = {(command, None) for command in range(256)}
    await sim.start()
    radio = IcomRadio(
        host="127.0.0.1",
        port=sim.control_port,
        username="mor6810",
        password="mor6810",
        timeout=5.0,
        model="IC-7610",
        auto_reconnect=True,
        reconnect_delay=0.5,
    )
    web: WebServer | None = None
    try:
        await radio.connect()
        web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        await web.start()
        yield web, radio, sim
    finally:
        if web is not None:
            await web.stop()
        with contextlib.suppress(Exception):
            await radio.disconnect()
        await sim.stop()


@pytest.mark.asyncio
@pytest.mark.timeout(120)
@pytest.mark.realtime(reason="real UDP simulator and real answer-window timers")
async def test_start_against_a_radio_refusing_every_request_serves_not_ready() -> None:
    async with _served_while_refusing() as (web, radio, sim):
        state = await _wait_state(
            web,
            lambda s: s["radioHealth"]["likelyCause"] == "radio_powered_off_likely",
            deadline_s=10.0,
            what="served, with the radio looking switched off",
        )
        assert state["radioHealth"]["readiness"] == "stalled"
        assert state["connection"]["rigConnected"] is True
        assert state["connection"]["radioReady"] is False
        assert radio.radio_refusing is True
        assert web._served_with_silent_link is True

        # The radio is switched on (or finishes starting): it answers again,
        # and the station is ready again with no one reconnecting it.
        sim.refused_civ_commands = set()
        state = await _wait_state(
            web,
            lambda s: s["radioHealth"]["readiness"] == "ready",
            deadline_s=_DEADLINE_S,
            what="ready again once the radio answers",
        )
        assert state["radioHealth"]["likelyCause"] == "unknown"
        assert state["connection"]["radioReady"] is True
        assert radio.radio_refusing is False
        scheduler = radio._acquisition_scheduler
        assert isinstance(scheduler, AcquisitionScheduler)
        await await_until(
            lambda: {FREQ, MODE} <= set(_observed_paths(web, scheduler)),
            timeout=_DEADLINE_S,
            description="the frequency and mode observed once the radio answers",
        )
