"""MOR-4876: the web antenna on/off commands reach the radio as CI-V bytes.

The web command path calls the reviewed Radio method with the descriptor's
``argument_names`` keywords. ``CoreRadio`` declared those five antenna setters
with ``enabled`` while every descriptor passes ``on=``, so the call raised
``TypeError`` and no CI-V frame was ever sent. This module drives the real
production stack the way ``rigplane web`` starts it (the far end is the
simulated radio, the only fake) and asserts the exact bytes the simulated
radio received:

- IC-7610: ANT 1, ANT 2, RX ANT 1, RX ANT 2 and CI-V output, on;
- IC-7300MK2: only what its profile declares — ANT 1, RX ANT 1 and CI-V
  output go out, while ANT 2 and RX ANT 2 are refused before any wire
  traffic (``unsupported_command``).

Only the radio and the network are fake. Reverting the ``on`` rename in
``runtime/radio.py`` turns every passing row red: the command is refused with
``TypeError`` and the expected frame never arrives.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from rigplane.profiles import resolve_radio_profile
from rigplane.runtime.radio import IcomRadio
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.icom import MockIcomRadio
from test_web_server import _http_get
from test_web_split_writes import _request

_REALTIME = pytest.mark.realtime(
    reason="real UDP simulator and production poller timing"
)

_STARTUP_DEADLINE_S = 30.0
_WIRE_DEADLINE_S = 15.0


def _stack_for(model: str) -> Callable[[], AsyncIterator[tuple[WebServer, MockIcomRadio]]]:
    """The production stack against the simulated radio (MOR-3624's shape)."""
    profile = resolve_radio_profile(model=model)

    @contextlib.asynccontextmanager
    async def _stack() -> AsyncIterator[tuple[WebServer, MockIcomRadio]]:
        sim = MockIcomRadio(
            radio_addr=profile.civ_addr,
            dual_receiver=profile.receiver_count > 1,
            capture_civ_frames=True,
        )
        if profile.expected_identity_ids:
            sim.model_id = bytes.fromhex(profile.expected_identity_ids[0])
        await sim.start()
        radio = IcomRadio(
            host="127.0.0.1",
            port=sim.control_port,
            username="mor4876",
            password="mor4876",
            timeout=1.0,
            model=model,
        )
        web: WebServer | None = None
        try:
            await radio.connect()
            web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
            await web.start()
            yield web, sim
        finally:
            if web is not None:
                await web.stop()
            with contextlib.suppress(Exception):
                await radio.disconnect()
            await sim.stop()

    return _stack


async def _wait_for_server(web: WebServer) -> None:
    """Wait until the production HTTP surface answers."""
    deadline = time.monotonic() + _STARTUP_DEADLINE_S
    while True:
        try:
            status, _, _ = await _http_get("127.0.0.1", web.port, "/api/v1/state")
        except OSError:
            status = 0
        if status == 200:
            return
        if time.monotonic() >= deadline:
            raise AssertionError("timed out waiting for the web server to answer")
        await asyncio.sleep(0.1)


async def _wait_for_frame(
    sim: MockIcomRadio, expected: bytes, *, since: int
) -> None:
    """Fail loudly unless the exact frame arrives within the bound."""
    deadline = time.monotonic() + _WIRE_DEADLINE_S
    while True:
        if expected in [bytes(raw) for raw in sim.civ_frames_received[since:]]:
            return
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"timed out waiting for wire frame {expected.hex()!r}"
            )
        await asyncio.sleep(0.05)


# (public command name, client params, exact CI-V frame on the wire)
_IC7610_CASES: tuple[tuple[str, dict[str, Any], bytes], ...] = (
    ("set_antenna_1", {"on": True}, bytes.fromhex("FE FE 98 E0 12 00 01 FD")),
    ("set_antenna_2", {"on": True}, bytes.fromhex("FE FE 98 E0 12 01 01 FD")),
    ("set_rx_antenna_ant1", {"on": True}, bytes.fromhex("FE FE 98 E0 12 00 01 FD")),
    ("set_rx_antenna_ant2", {"on": True}, bytes.fromhex("FE FE 98 E0 12 01 01 FD")),
    (
        "set_rx_antenna",
        {"antenna": 2, "on": True},
        bytes.fromhex("FE FE 98 E0 12 01 01 FD"),
    ),
    ("set_civ_output_ant", {"on": True}, bytes.fromhex("FE FE 98 E0 1C 04 01 FD")),
)

_IC7300MK2_CASES: tuple[tuple[str, dict[str, Any], bytes], ...] = (
    ("set_antenna_1", {"on": True}, bytes.fromhex("FE FE B6 E0 12 00 01 FD")),
    ("set_rx_antenna_ant1", {"on": True}, bytes.fromhex("FE FE B6 E0 12 00 01 FD")),
    (
        "set_civ_output_ant",
        {"on": True},
        bytes.fromhex("FE FE B6 E0 1A 05 00 91 01 FD"),
    ),
)

# The MK2 profile declares no second antenna (guide p.4: only 12 00 RX-ANT).
_IC7300MK2_REFUSED: tuple[tuple[str, dict[str, Any], bytes], ...] = (
    ("set_antenna_2", {"on": True}, bytes.fromhex("FE FE B6 E0 12 01 01 FD")),
    ("set_rx_antenna_ant2", {"on": True}, bytes.fromhex("FE FE B6 E0 12 01 01 FD")),
)


@_REALTIME
@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize("name,params,expected", _IC7610_CASES)
async def test_ic7610_antenna_command_reaches_the_wire(
    protocol: str, name: str, params: dict[str, Any], expected: bytes
) -> None:
    """Each IC-7610 antenna command arrives as its exact CI-V frame."""
    async with _stack_for("IC-7610")() as (web, sim):
        await _wait_for_server(web)
        before = len(sim.civ_frames_received)
        status, result = await _request(web, protocol, name, dict(params))
        assert status == (200 if protocol == "http" else None), result
        assert result["ok"] is True, result
        await _wait_for_frame(sim, expected, since=before)


@_REALTIME
@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize("name,params,expected", _IC7300MK2_CASES)
async def test_ic7300mk2_declared_antenna_command_reaches_the_wire(
    protocol: str, name: str, params: dict[str, Any], expected: bytes
) -> None:
    """Each antenna command the MK2 profile declares arrives as CI-V bytes."""
    async with _stack_for("IC-7300MK2")() as (web, sim):
        await _wait_for_server(web)
        before = len(sim.civ_frames_received)
        status, result = await _request(web, protocol, name, dict(params))
        assert status == (200 if protocol == "http" else None), result
        assert result["ok"] is True, result
        await _wait_for_frame(sim, expected, since=before)


@_REALTIME
@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["http", "ws"])
@pytest.mark.parametrize("name,params,absent", _IC7300MK2_REFUSED)
async def test_ic7300mk2_absent_antenna_alias_refused_before_wire(
    protocol: str, name: str, params: dict[str, Any], absent: bytes
) -> None:
    """ANT 2 is absent on the MK2: refused, and nothing reaches the wire."""
    async with _stack_for("IC-7300MK2")() as (web, sim):
        await _wait_for_server(web)
        before = len(sim.civ_frames_received)
        status, result = await _request(web, protocol, name, dict(params))
        if protocol == "http":
            assert status == 409, result
        assert result["ok"] is False, result
        assert result["error"] == "unsupported_command", result
        # The background poller keeps reading while we assert: only the
        # refused write's own frame must be absent, never any frame at all.
        assert absent not in [bytes(raw) for raw in sim.civ_frames_received[before:]]
