from __future__ import annotations

import asyncio
import contextlib
import random
import struct
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal

import pytest

from rigplane.core import transport
from rigplane.core.exceptions import RigplaneError
from rigplane.core.types import PacketType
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
from rigplane.runtime.radio import IcomRadio
from rigplane.testing.timing import VirtualClock
from rigplane.web.runtime_helpers import classify_radio_health
from rigplane_testkit.icom import FaultPlan, FaultRule, MockIcomRadio, simulator
from rigplane_testkit.sim.serve import build_lan_personality
from testkit.ic705_fakes import ic705_lan_fake
from testkit.ic7610_fakes import ic7610_lan_fake

pytestmark = [
    pytest.mark.timeout(30),
    pytest.mark.parametrize("model", ["IC-7610", "IC-705", "IC-9700"]),
]

_FREQUENCIES = {"IC-7610": 14_074_000, "IC-705": 7_074_000, "IC-9700": 144_174_000}


@dataclass
class _ReplyFault(FaultRule):
    stream: Literal["civ", "control_ping"] = "civ"

    def decide(
        self, packet: bytes, rng: random.Random, now: float
    ) -> list[tuple[float, bytes]] | None:
        packet_type = struct.unpack_from("<H", packet, 4)[0]
        if self.stream == "civ":
            matches = (
                packet_type == PacketType.DATA and len(packet) > _civ_rx.CIV_HEADER_SIZE
            )
        else:
            matches = (
                packet_type == PacketType.PING
                and len(packet) == transport.PING_SIZE
                and packet[0x10] == 0x01
            )
        if matches:
            return super().decide(packet, rng, now)
        return [(0.0, packet)]


@dataclass
class _RunningRadio:
    sim: MockIcomRadio
    radio: IcomRadio
    clock: VirtualClock
    frequency: int
    started_at: float
    health: list[tuple[float, str, str, str]] = field(default_factory=list)
    attempts: list[tuple[float, dict[str, Any]]] = field(default_factory=list)
    last_read_hz: int | None = None

    def record_attempt(self, status: dict[str, Any]) -> None:
        self.attempts.append((self.clock() - self.started_at, status))

    async def poll(self) -> None:
        while True:
            try:
                self.last_read_hz = await self.radio.get_freq(bypass_cache=True)
            except (RigplaneError, OSError):
                self.last_read_hz = None
            await asyncio.sleep(0.5)

    async def observe(self, seconds: float) -> list[tuple[float, str, str, str]]:
        samples = []
        deadline = self.clock() + seconds
        while self.clock() < deadline:
            await self.clock.elapse(min(0.25, deadline - self.clock()))
            health = classify_radio_health(self.radio, now_monotonic=self.clock())
            sample = (health["radioLink"], health["readiness"], health["likelyCause"])
            samples.append((self.clock() - self.started_at, *sample))
            if not self.health or self.health[-1][1:] != sample:
                self.health.append(samples[-1])
        return samples

    def diagnostic(self) -> str:
        return (
            f"health={self.health}, resident={self.attempts}, "
            f"logins={self.sim.login_count}, last_read_hz={self.last_read_hz}"
        )

    async def assert_ready_after_link_restored(self) -> None:
        self.sim.fault_plan = None
        restored_hz = self.frequency + 1_000
        self.sim.set_frequency(restored_hz)
        await self.observe(90.0)
        settled = await self.observe(6.0)
        assert all(row[1:3] == ("connected", "ready") for row in settled), (
            self.diagnostic()
        )
        assert self.last_read_hz == restored_hz, self.diagnostic()


@pytest.fixture
async def running_radio(
    model: str, virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_RunningRadio]:
    assert asyncio.get_running_loop().time is virtual_clock
    for module in (
        _civ_rx,
        _control_phase,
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

    profile = resolve_radio_profile(model=model)
    if model == "IC-7610":
        sim = ic7610_lan_fake(single_owner=True, keepalive_hold_s=90.0)
    elif model == "IC-705":
        sim = ic705_lan_fake(single_owner=True, keepalive_hold_s=90.0)
    else:
        sim = build_lan_personality(profile, single_owner=True, keepalive_hold_s=90.0)
    frequency = _FREQUENCIES[model]
    sim.set_frequency(frequency)
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        profile=profile,
        auto_reconnect=True,
    )
    running = _RunningRadio(sim, radio, virtual_clock, frequency, virtual_clock())
    radio.set_reconnect_status_callback(running.record_attempt)
    connect = asyncio.create_task(radio.connect())
    poll = None
    try:
        await virtual_clock.elapse(20.0)
        assert connect.done(), "initial LAN connection did not complete"
        connect.result()
        poll = asyncio.create_task(running.poll())
        await running.observe(30.0)
        healthy = await running.observe(2.0)
        assert all(row[1:3] == ("connected", "ready") for row in healthy), (
            running.diagnostic()
        )
        assert running.last_read_hz == frequency, running.diagnostic()
        yield running
    finally:
        sim.fault_plan = None
        try:
            if poll is not None:
                poll.cancel()
                await virtual_clock.elapse(0)
                with contextlib.suppress(asyncio.CancelledError):
                    await poll
        finally:
            try:
                if not connect.done():
                    connect.cancel()
                    await virtual_clock.elapse(10.0)
                disconnect = asyncio.create_task(radio.disconnect())
                await virtual_clock.elapse(10.0)
                if disconnect.done():
                    disconnect.result()
                else:
                    disconnect.cancel()
                    await virtual_clock.elapse(10.0)
                    pytest.fail("LAN test teardown did not complete")
            finally:
                await sim.stop()


@pytest.mark.parametrize(
    "fault, outage_s",
    [
        ("civ-drop", 6.0),
        ("control-ping-drop", 10.0),
        ("both-drop", 4.0),
        ("both-drop", 6.0),
        ("both-drop", 10.0),
        ("both-delay", 10.0),
    ],
)
async def test_running_lan_radio_returns_to_ready_after_udp_reply_degradation(
    running_radio: _RunningRadio, fault: str, outage_s: float
) -> None:
    run = running_radio
    loss = 0.0 if fault == "both-delay" else 1.0
    delay = 5.5 if fault == "both-delay" else 0.0
    plan = FaultPlan(
        civ_to_client=_ReplyFault(drop_probability=loss, delay_s=delay)
        if fault != "control-ping-drop"
        else FaultRule(),
        control_to_client=_ReplyFault(
            stream="control_ping", drop_probability=loss, delay_s=delay
        )
        if fault != "civ-drop"
        else FaultRule(),
    )
    run.sim.fault_plan = plan
    degraded = await run.observe(outage_s)
    for rule in (plan.civ_to_client, plan.control_to_client):
        if not rule.is_noop():
            assert rule.matched > 0
            assert rule.dropped == (rule.matched if loss else 0)
    if fault == "control-ping-drop":
        assert all(row[1:3] == ("connected", "ready") for row in degraded), (
            run.diagnostic()
        )
    else:
        assert any(row[2] != "ready" for row in degraded), run.diagnostic()
    await run.assert_ready_after_link_restored()


async def test_running_lan_radio_returns_to_ready_after_civ_port_flaps_during_reconnect(
    running_radio: _RunningRadio,
) -> None:
    run = running_radio
    saw_reconnect = False
    for outage_s in (10.0, 6.0, 8.0):
        drop = FaultRule(drop_probability=1.0)
        run.sim.fault_plan = FaultPlan(civ_to_client=drop)
        degraded = await run.observe(outage_s)
        assert drop.dropped > 0, run.diagnostic()
        saw_reconnect |= any(row[1] == "reconnecting" for row in degraded)
        run.sim.fault_plan = None
        await run.observe(1.0)
    assert saw_reconnect, run.diagnostic()
    await run.assert_ready_after_link_restored()


async def test_running_lan_radio_returns_to_ready_after_udp_blackhole_blocks_reconnect(
    running_radio: _RunningRadio,
) -> None:
    run = running_radio
    initial_logins = run.sim.login_count
    plan = FaultPlan(
        control_to_client=FaultRule(drop_probability=1.0),
        civ_to_client=FaultRule(drop_probability=1.0),
    )
    run.sim.fault_plan = plan
    degraded = await run.observe(50.0)
    assert plan.control_to_client.dropped > 0 and plan.civ_to_client.dropped > 0
    assert any(row[1] == "reconnecting" for row in degraded), run.diagnostic()
    await run.assert_ready_after_link_restored()
    assert run.sim.login_count > initial_logins, run.diagnostic()
    assert any(status["state"] == "reconnecting" for _, status in run.attempts), (
        run.diagnostic()
    )
