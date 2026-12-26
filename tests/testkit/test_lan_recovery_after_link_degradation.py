from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import struct
import traceback
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from rigplane.commands import CONTROLLER_ADDR
from rigplane.core import civ as civ_module, transport
from rigplane.core.exceptions import DiscoveryTimeout, RigplaneError
from rigplane.core.types import PacketType
from rigplane.profiles import resolve_radio_profile
from rigplane.runtime import (
    _civ_rx,
    _control_phase,
    _dual_rx_runtime,
    managed_tx_authority,
    managed_tx_effect_lane,
    radio as radio_module,
    radio_reconnect,
    session_lifecycle,
    startup_checks,
)
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.runtime.radio import IcomRadio
from rigplane.testing.timing import VirtualClock, await_until, await_until_released
from rigplane.web import server as web_server_module
from rigplane.web.runtime_helpers import classify_radio_health
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import (
    attach_managed_tx_composition,
    prepare_managed_tx_observation_generation,
)
from rigplane.web.state_schema import RadioHealthPublic
from rigplane_testkit.icom import FaultPlan, FaultRule, MockIcomRadio, simulator
from testkit.ic705_fakes import ic705_lan_fake
from testkit.ic7610_fakes import ic7610_lan_fake
from test_web_server_coverage import _FakeWriter, _response_json

pytestmark = pytest.mark.timeout(30)

_FREQUENCY_HZ = 14_074_000
_HEALTHY_RUN_S = 43 * 60
_INCIDENT_WINDOW_S = 150.0
_LAN_FAKES = {"IC-7610": ic7610_lan_fake, "IC-705": ic705_lan_fake}


@dataclass
class _DropCivPayload(FaultRule):
    def decide(
        self, packet: bytes, rng: random.Random, now: float
    ) -> list[tuple[float, bytes]] | None:
        packet_type = struct.unpack_from("<H", packet, 4)[0]
        if packet_type == PacketType.DATA and len(packet) > _civ_rx.CIV_HEADER_SIZE:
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
    control: list[tuple[float, str, bool]] = field(default_factory=list)
    lifecycle: list[tuple[float, str, str, int | None]] = field(default_factory=list)
    openclose_close_sends: list[str] = field(default_factory=list)
    last_read_hz: int | None = None

    def record_lifecycle(self, event: session_lifecycle.LifecycleEvent) -> None:
        self.lifecycle.append(
            (
                self.clock() - self.started_at,
                event.to_state.value,
                event.reason.value,
                event.recovery_attempt,
            )
        )

    async def poll(self) -> None:
        while True:
            try:
                self.last_read_hz = await self.radio.get_freq(bypass_cache=True)
            except (RigplaneError, OSError):
                self.last_read_hz = None
            await asyncio.sleep(0.5)

    # Sub-sample cadence used while civ_flow is on, and the freshness the
    # stream must show right after each substep: substep + margin stays
    # under the 2.0 s CI-V data watchdog trip (_CIV_DATA_WATCHDOG_TIMEOUT),
    # so a healthy link can never read as stalled while delivery lag is
    # being absorbed.
    _CIV_FLOW_SUBSTEP_S = 0.5
    _CIV_FLOW_MARGIN_S = 1.0

    async def _await_civ_delivery(self) -> None:
        """Wait out real loopback delivery lag without moving virtual time.

        ``clock.elapse()`` settles the loop's own callbacks, not bytes
        still in the kernel (rigplane.testing.timing). On a loaded host a
        datagram — or one leg of the retransmit round trip that repairs a
        lost one — can surface after the settle that raced it, so virtual
        time outruns the CI-V stream until the data watchdog reads a
        healthy link as stalled. Wait in REAL time (the virtual clock is
        frozen) until the last routed payload is fresh again; a genuine
        outage cannot satisfy this and still fails, bounded.
        """
        clock = self.clock
        radio = self.radio

        def fresh() -> bool:
            last = radio._last_civ_data_received
            return (
                isinstance(last, (int, float))
                and clock() - float(last) <= self._CIV_FLOW_MARGIN_S
            )

        if fresh():
            return
        await await_until(
            fresh,
            timeout=5.0,
            description="CI-V stream delivery on a healthy link",
        )

    async def observe(
        self, seconds: float, *, interval: float = 0.25, civ_flow: bool = False
    ) -> list[tuple[float, str, str, str]]:
        samples = []
        deadline = self.clock() + seconds
        while self.clock() < deadline:
            step = min(interval, deadline - self.clock())
            if civ_flow:
                step_deadline = self.clock() + step
                while self.clock() < step_deadline:
                    await self.clock.elapse(
                        min(
                            self._CIV_FLOW_SUBSTEP_S,
                            step_deadline - self.clock(),
                        )
                    )
                    await self._await_civ_delivery()
            else:
                await self.clock.elapse(step)
            health = RadioHealthPublic.model_validate(
                classify_radio_health(self.radio, now_monotonic=self.clock())
            )
            sample = (health.radioLink, health.readiness, health.likelyCause)
            elapsed = self.clock() - self.started_at
            samples.append((elapsed, *sample))
            if not self.health or self.health[-1][1:] != sample:
                self.health.append(samples[-1])
            control = (self.radio.conn_state.value, self.radio.control_connected)
            if not self.control or self.control[-1][1:] != control:
                self.control.append((elapsed, *control))
        return samples

    def diagnostic(self) -> str:
        return (
            f"health={self.health}, control={self.control}, "
            f"lifecycle={self.lifecycle}, logins={self.sim.login_count}, "
            f"busy_rejects={self.sim.busy_rejects}, last_read_hz={self.last_read_hz}\n"
            f"civ_openclose_history={list(self.sim.civ_openclose_history)!r}\n"
            "OpenClose(close) UDP sends:\n"
            + ("\n".join(self.openclose_close_sends) or "(none)")
        )

    @contextlib.contextmanager
    def failure_diagnostics(self) -> Iterator[None]:
        try:
            yield
        except BaseException:
            print(self.diagnostic())
            raise

    async def assert_ready_after_link_restored(self) -> None:
        self.sim.fault_plan = None
        restored_hz = self.frequency + 1_000
        self.sim.set_frequency(restored_hz)
        await self.observe(90.0)
        settled = await self.observe(6.0, civ_flow=True)
        assert all(row[1:3] == ("connected", "ready") for row in settled), (
            self.diagnostic()
        )
        assert self.last_read_hz == restored_hz, self.diagnostic()


@pytest.fixture
def initial_sim_civ_seq() -> int:
    return 1


@pytest.fixture
def radio_model() -> str:
    return "IC-7610"


@dataclass
class _WireLog:
    """What a press not seen keyed reads off the loopback (MOR-6617)."""

    #: (virtual time, who did what, CI-V frame) of every PTT SET datagram.
    ptt: list[tuple[float, str, str]] = field(default_factory=list)
    #: (virtual time, datagrams written off per destination port).
    gave_up: list[tuple[float, dict[int, int]]] = field(default_factory=list)


def _ptt_set_frame(data: bytes) -> str | None:
    """The CI-V frame of ``data`` if it carries a controller's PTT SET."""
    civ = data[0x15:]
    if (
        len(civ) == 8
        and data[0x10] == 0xC1
        and civ[3] == CONTROLLER_ADDR
        and civ[4:6] == b"\x1c\x00"
        and civ[6] in (0, 1)
    ):
        return civ.hex(" ")
    return None


@pytest.fixture
def wire_log() -> _WireLog:
    return _WireLog()


@pytest.fixture
async def loopback_delivery(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    wire_log: _WireLog,
) -> list[str]:
    loop = asyncio.get_running_loop()
    assert loop.time is virtual_clock
    create_endpoint = loop.create_datagram_endpoint
    selector = loop._selector
    real_select = selector.select
    in_flight: dict[int, int] = {}
    openclose_close_sends: list[str] = []

    # Let kernel loopback delivery catch up before virtual time advances (MOR-5785).
    def select(timeout: float | None = None) -> Any:
        events = real_select(timeout)
        if not events and timeout == 0 and any(in_flight.values()):
            events = real_select(0.5)
            if not events:
                wire_log.gave_up.append(
                    (virtual_clock(), {p: n for p, n in in_flight.items() if n})
                )
                for port in in_flight:
                    in_flight[port] = 0
        return events

    async def create_datagram_endpoint(*args: Any, **kwargs: Any) -> Any:
        transport, protocol = await create_endpoint(*args, **kwargs)
        port = transport.get_extra_info("sockname")[1]
        in_flight[port] = 0
        sendto = transport.sendto
        close = transport.close
        datagram_received = protocol.datagram_received
        side = "sim" if type(protocol).__qualname__ == "_MockProtocol" else "client"

        def note_ptt(verb: str, data: bytes) -> None:
            if frame := _ptt_set_frame(data):
                wire_log.ptt.append((virtual_clock(), f"{side} {verb}", frame))

        def tracked_sendto(data: bytes, addr: Any = None) -> None:
            destination = (
                addr if addr is not None else transport.get_extra_info("peername")
            )
            note_ptt("sends", data)
            sendto(data, addr)
            # Capture at the UDP boundary, including tx_buffer replays that
            # bypass the OpenClose builder. Keep all endpoints, labelled by
            # protocol and socket, so a sender is not filtered out in advance.
            if (
                len(data) == _control_phase.OPENCLOSE_SIZE
                and data[0x10:0x12] == b"\xc0\x01"
                and data[0x15] == 0
            ):
                openclose_close_sends.append(
                    f"time={virtual_clock():.6f} "
                    f"protocol={type(protocol).__qualname__} "
                    f"source={transport.get_extra_info('sockname')!r} "
                    f"destination={destination!r} "
                    f"seq={struct.unpack_from('<H', data, 6)[0]} "
                    f"sender_id={struct.unpack_from('<I', data, 8)[0]:#x} "
                    f"packet={data.hex()}\n" + "".join(traceback.format_stack())
                )
            if destination is not None and destination[1] in in_flight:
                in_flight[destination[1]] += 1

        def tracked_received(data: bytes, addr: Any) -> None:
            if port in in_flight and in_flight[port]:
                in_flight[port] -= 1
            note_ptt("receives", data)
            datagram_received(data, addr)

        def tracked_close() -> None:
            in_flight.pop(port, None)
            close()

        monkeypatch.setattr(transport, "sendto", tracked_sendto)
        monkeypatch.setattr(transport, "close", tracked_close)
        monkeypatch.setattr(protocol, "datagram_received", tracked_received)
        return transport, protocol

    monkeypatch.setattr(selector, "select", select)
    monkeypatch.setattr(loop, "create_datagram_endpoint", create_datagram_endpoint)
    return openclose_close_sends


@pytest.fixture
async def running_radio(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    loopback_delivery: list[str],
    initial_sim_civ_seq: int,
    radio_model: str,
) -> AsyncIterator[_RunningRadio]:
    assert asyncio.get_running_loop().time is virtual_clock
    # ``civ`` stamps each pending CI-V waiter and ``_civ_rx`` expires them, so
    # both must read the same clock (MOR-6648).
    for module in (
        _civ_rx,
        civ_module,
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

    sim = _LAN_FAKES[radio_model](single_owner=True, keepalive_hold_s=90.0)
    frequency = _FREQUENCY_HZ
    sim.set_frequency(frequency)
    sim._civ_seq = initial_sim_civ_seq
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        profile=resolve_radio_profile(model=radio_model),
        auto_reconnect=True,
    )
    running = _RunningRadio(sim, radio, virtual_clock, frequency, virtual_clock())
    running.openclose_close_sends = loopback_delivery
    radio._session_lifecycle.add_event_listener(running.record_lifecycle)
    connect = asyncio.create_task(radio.connect())
    poll = None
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
        # The tests below count from 20 s after the start (the first token
        # renewal is due at 60 s), so spend what the login left of them.
        login_s = virtual_clock() - running.started_at
        assert login_s <= 20.0, "initial LAN connection did not complete in 20 s"
        await virtual_clock.elapse(20.0 - login_s)
        poll = asyncio.create_task(running.poll())
        await running.observe(30.0)
        healthy = await running.observe(2.0, civ_flow=True)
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


@pytest.mark.timeout(60)
async def test_restart_connects_as_soon_as_the_radio_answers_discovery(
    running_radio: _RunningRadio, caplog: pytest.LogCaptureFixture
) -> None:
    """MOR-6463: a restart waits for the radio, not for a busy cooldown.

    After a clean disconnect the radio ignores control discovery for longer
    than one whole discovery (10 s), then answers. No login was refused, so
    the next discovery must follow at once: the client is connected well
    before the 40 s at which a 30 s cooldown would let it ask again.
    """
    run = running_radio
    stop = asyncio.create_task(run.radio.disconnect())
    await run.clock.elapse(5.0)
    assert stop.done()
    stop.result()
    assert not run.sim.session_held
    logins = run.sim.login_count

    run.sim.reboot(at=0.0, down_for=12.0, busy_for=0.0)
    await run.clock.elapse(0.0)
    caplog.clear()
    restarted = IcomRadio(
        "127.0.0.1",
        port=run.sim.control_port,
        username="testuser",
        password="testpass",
        profile=resolve_radio_profile(model="IC-7610"),
    )
    connect = asyncio.create_task(restarted.connect())
    try:
        with caplog.at_level("WARNING", logger="rigplane.runtime.session_lifecycle"):
            await run.clock.elapse(30.0)
        assert connect.done(), "still not connected 18 s after the radio answers"
        connect.result()
        assert run.sim.login_count == logins + 1
        assert [
            record.getMessage()
            for record in caplog.records
            if record.name == "rigplane.runtime.session_lifecycle"
        ] == ["discovery attempt 1/9 got no answer"]
    finally:
        if not connect.done():
            connect.cancel()
            await run.clock.elapse(10.0)
        close = asyncio.create_task(restarted.disconnect())
        await run.clock.elapse(10.0)
        assert close.done()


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
    # Longer than the 90 s for which recovery resumes the same session.
    degraded = await run.observe(110.0)
    assert plan.control_to_client.dropped > 0 and plan.civ_to_client.dropped > 0
    assert any(row[1] == "reconnecting" for row in degraded), run.diagnostic()
    await run.assert_ready_after_link_restored()
    assert run.sim.login_count > initial_logins, run.diagnostic()


@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ("cut_s", "new_logins", "back_within_s"),
    [
        (10.0, 0, 2.0),
        (42.0, 0, 2.0),
        (45.0, 0, 2.0),
        (60.0, 0, 2.0),
        (80.0, 0, 2.0),
        (110.0, 1, 15.0),
    ],
)
async def test_a_cut_link_resumes_the_session_the_radio_still_holds(
    running_radio: _RunningRadio, cut_s: float, new_logins: int, back_within_s: float
) -> None:
    """MOR-6378: no login while the radio may still hold ours.

    The radio keeps a session 85 s after its last packet. Until 90 s without
    a packet, recovery resumes that session, so a link that returns earlier
    is usable at once; only a longer cut costs one fresh login.
    """
    run = running_radio
    run.sim.keepalive_hold_s = 85.0
    await run.observe(2.0)
    logins, busy_rejects = run.sim.login_count, run.sim.busy_rejects
    run.sim.fault_plan = _cut_link()
    await run.observe(cut_s)

    took, stages = await _usable_after_return(run, 20.0)
    assert took <= back_within_s, stages
    assert run.sim.login_count == logins + new_logins, run.diagnostic()
    assert run.sim.busy_rejects == busy_rejects, run.diagnostic()


@pytest.mark.timeout(60)
@pytest.mark.parametrize("radio_model", tuple(_LAN_FAKES))
async def test_a_resume_running_when_the_link_returns_costs_no_login(
    running_radio: _RunningRadio,
) -> None:
    """MOR-6716: a resume that spans the link's return proves nothing.

    It started on a silent link and fails, the next one resumes the session
    the radio still holds.
    """
    run = running_radio
    run.sim.keepalive_hold_s = 85.0
    await run.observe(2.0)
    logins = run.sim.login_count
    run.sim.fault_plan = _cut_link()

    def resumes() -> int:
        return sum(state == "recovering" for _, state, _, _ in run.lifecycle)

    await run.clock.elapse_until(
        lambda: resumes() >= 2, limit=40.0, description="a second resume"
    )
    await run.clock.elapse(5.0)
    # The control channel is back, CI-V not yet: the running resume fails.
    run.sim.fault_plan = FaultPlan(
        civ_to_client=FaultRule(drop_probability=1.0),
        civ_from_client=FaultRule(drop_probability=1.0),
    )
    running = resumes()
    await run.clock.elapse_until(
        lambda: resumes() > running, limit=15.0, description="the next resume"
    )
    await _usable_after_return(run, 20.0)

    assert resumes() == running + 1, run.diagnostic()
    assert run.sim.login_count == logins, run.diagnostic()


@pytest.mark.timeout(60)
@pytest.mark.parametrize("radio_model", tuple(_LAN_FAKES))
async def test_a_civ_only_outage_costs_no_login(
    running_radio: _RunningRadio,
) -> None:
    """MOR-6716: a control channel that never went silent keeps its session."""
    run = running_radio
    run.sim.keepalive_hold_s = 85.0
    await run.observe(2.0)
    logins = run.sim.login_count
    run.sim.fault_plan = FaultPlan(
        civ_to_client=FaultRule(drop_probability=1.0),
        civ_from_client=FaultRule(drop_probability=1.0),
    )
    await run.clock.elapse_until(
        lambda: sum(state == "recovering" for _, state, _, _ in run.lifecycle) >= 2,
        limit=40.0,
        description="a failed resume",
    )
    await _usable_after_return(run, 20.0)

    assert run.sim.login_count == logins, run.diagnostic()


async def _ready_after_power_on(run: _RunningRadio, down_for: float) -> float:
    """Virtual seconds from power-on until a frequency is read again."""
    restored_hz = run.frequency + 1_000
    run.sim.set_frequency(restored_hz)
    await run.observe(down_for)
    powered_on_at = run.clock()
    with run.failure_diagnostics():
        await run.clock.elapse_until(
            lambda: run.radio.radio_ready and run.last_read_hz == restored_hz,
            limit=150.0,
            description="usable radio after power-on",
        )
    return run.clock() - powered_on_at


@pytest.mark.timeout(60)
@pytest.mark.parametrize("stale_renewal", ["refused", "accepted"])
@pytest.mark.parametrize("radio_model", tuple(_LAN_FAKES))
async def test_a_restarted_radio_gets_a_fresh_login_after_one_failed_resume(
    running_radio: _RunningRadio,
    monkeypatch: pytest.MonkeyPatch,
    stale_renewal: str,
) -> None:
    """MOR-6716: a radio that answers but forgot the session is logged in anew.

    The radio is off for 42 s and comes back without our session. One failed
    resume shows that; three of them kept the sound away for about 30 s. A
    refused token renewal already ends the resume early; a radio that answers
    the old token with OK gives no such sign.
    """
    run = running_radio
    await run.observe(2.0)
    logins = run.sim.login_count
    if stale_renewal == "accepted":
        monkeypatch.setattr(run.sim, "_renewal_live", lambda token: True)
    run.sim.reboot(at=0.0, down_for=42.0, busy_for=0.0)

    took = await _ready_after_power_on(run, 42.0)

    print(f"took={took} {run.diagnostic()}")
    assert took <= 15.0, run.diagnostic()
    assert run.sim.login_count == logins + 1, run.diagnostic()


@pytest.mark.timeout(60)
@pytest.mark.parametrize("radio_model", tuple(_LAN_FAKES))
async def test_a_radio_switched_on_during_a_long_pause_is_back_within_seconds(
    running_radio: _RunningRadio, caplog: pytest.LogCaptureFixture
) -> None:
    """MOR-6716: the reconnect pause ends as soon as the radio answers again.

    A radio switched off by its button says the session is free and goes
    silent. The pause between attempts doubles up to 60 s, so one switched on
    just after an attempt waited most of a minute.
    """
    run = running_radio
    await run.observe(2.0)
    logins = run.sim.login_count
    with caplog.at_level("WARNING", logger="rigplane.runtime.radio_reconnect"):
        run.sim.reboot(at=0.0, down_for=3600.0, busy_for=0.0, notice=True)
        await run.clock.elapse_until(
            lambda: "Reconnect attempt 5 failed" in caplog.text,
            limit=300.0,
            description="the fifth reconnect attempt to fail",
        )
    restored_hz = run.frequency + 1_000
    run.sim.set_frequency(restored_hz)
    powered_on_at = run.clock() + 2.0
    run.sim._down_until = run.sim._busy_until = powered_on_at

    with run.failure_diagnostics():
        # The discovery question crosses a worker thread, so the clock is
        # given out at about the pace of real time.
        await await_until_released(
            lambda: run.radio.radio_ready and run.last_read_hz == restored_hz,
            run.clock,
            timeout=45.0,
            step=0.05,
            interval=0.05,
            description="usable radio after power-on",
        )

    print(f"took={run.clock() - powered_on_at} {run.diagnostic()}")
    assert run.clock() - powered_on_at <= 10.0, run.diagnostic()
    assert run.sim.login_count == logins + 1, run.diagnostic()


@pytest.mark.timeout(60)
@pytest.mark.parametrize("busy_for", [20.0, 40.0, 60.0])
@pytest.mark.parametrize("radio_model", tuple(_LAN_FAKES))
async def test_a_restarted_radio_that_answers_busy_is_asked_every_cooldown(
    running_radio: _RunningRadio, busy_for: float
) -> None:
    """MOR-6716 keeps MOR-6378: a refused fresh login waits the busy cooldown."""
    run = running_radio
    await run.observe(2.0)
    logins, refusals = run.sim.login_count, run.sim.busy_rejects
    run.sim.reboot(at=0.0, down_for=42.0, busy_for=busy_for)

    took = await _ready_after_power_on(run, 42.0)

    print(
        f"took={took} logins={run.sim.login_count - logins} "
        f"refusals={run.sim.busy_rejects - refusals} {run.diagnostic()}"
    )
    cooldown = _control_phase.ControlPhaseRuntime._STATUS_REJECT_COOLDOWN
    assert took <= busy_for + cooldown + 5.0, run.diagnostic()
    assert run.sim.login_count - logins <= busy_for // cooldown + 2, run.diagnostic()


def _cut_link() -> FaultPlan:
    return FaultPlan(
        control_to_client=FaultRule(drop_probability=1.0),
        control_from_client=FaultRule(drop_probability=1.0),
        civ_to_client=FaultRule(drop_probability=1.0),
        civ_from_client=FaultRule(drop_probability=1.0),
    )


async def _usable_after_return(
    run: _RunningRadio, limit: float
) -> tuple[float, dict[str, float]]:
    """Restore the link; virtual seconds until a frequency is read over it.

    Also returns when each stage was first seen, for the failure message.
    """
    restored_hz = run.frequency + 1_000
    run.sim.set_frequency(restored_hz)
    run.sim.fault_plan = None
    returned_at = run.clock()
    old_data = run.radio._last_civ_data_received
    stages: dict[str, float] = {}

    def usable() -> bool:
        radio = run.radio
        gaps = [len(gap.missing) for gap in run.sim._civ_gap.values()]
        for stage, reached in {
            "session connected": radio.conn_state.value == "connected",
            "CI-V data": radio._last_civ_data_received != old_data,
            f"radio waits for {sum(gaps)} lost packets": True,
            "ready": radio.radio_ready,
            "frequency read": run.last_read_hz == restored_hz,
        }.items():
            if reached:
                stages.setdefault(stage, round(run.clock() - returned_at, 2))
        return radio.radio_ready and run.last_read_hz == restored_hz

    with run.failure_diagnostics():
        await run.clock.elapse_until(
            usable, limit=limit, description="usable radio after the link returned"
        )
    return run.clock() - returned_at, stages


@pytest.mark.timeout(60)
@pytest.mark.parametrize("radio_model", tuple(_LAN_FAKES))
async def test_a_cut_link_to_a_switched_off_radio_resumes_and_stays(
    running_radio: _RunningRadio,
) -> None:
    """MOR-6378 with MOR-5777: a radio that refuses everything is still linked.

    A radio switched off by its button keeps its session and answers ``FA``.
    After a short cut, recovery must resume that session and stay on it, so
    the page keeps saying "switched off" and power-on can reach the radio.
    """
    run = running_radio
    run.sim.refused_civ_commands = {(command, None) for command in range(256)}
    await run.clock.elapse_until(
        lambda: run.radio.radio_refusing,
        limit=30.0,
        description="the radio to be seen refusing",
    )
    logins = run.sim.login_count
    run.sim.fault_plan = _cut_link()
    await run.observe(45.0)
    run.sim.fault_plan = None
    await run.clock.elapse(30.0)
    stream = run.radio._civ_transport
    await run.clock.elapse(30.0)

    assert run.radio.conn_state.value == "connected", run.diagnostic()
    assert stream is not None and run.radio._civ_transport is stream, run.diagnostic()
    assert run.radio.radio_refusing, run.diagnostic()
    assert run.sim.login_count == logins, run.diagnostic()

    run.sim.refused_civ_commands = set()
    await run.clock.elapse_until(
        lambda: run.radio.radio_ready and run.last_read_hz is not None,
        limit=15.0,
        description="ready after power-on",
    )


@pytest.mark.timeout(60)
@pytest.mark.parametrize("radio_model", tuple(_LAN_FAKES))
async def test_echoes_alone_do_not_complete_a_resume(
    running_radio: _RunningRadio,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """MOR-6378: our own frames coming back are not an answer from the radio."""
    run = running_radio
    run.sim.fault_plan = _cut_link()
    await run.observe(45.0)
    with monkeypatch.context() as patched:
        patched.setattr(run.sim, "_dispatch_civ", lambda *_: None)
        run.sim.fault_plan = None
        with caplog.at_level(logging.INFO, "rigplane.runtime._control_phase"):
            await run.clock.elapse(30.0)
    assert "Soft reconnect to" not in caplog.text, run.diagnostic()

    heard = run.last_read_hz = None
    await run.clock.elapse_until(
        lambda: run.radio.radio_ready and run.last_read_hz is not heard,
        limit=60.0,
        description="ready once the radio answers again",
    )


async def _press(run: _RunningRadio, server: WebServer, action: str) -> tuple[int, Any]:
    """POST /api/v1/radio/<action>; the answer must come at once."""
    writer = _FakeWriter()
    request = asyncio.create_task(
        server._handle_radio_control(f"/api/v1/radio/{action}", writer)  # type: ignore[arg-type]
    )
    await run.clock.elapse(2.0)
    assert request.done(), f"{action} did not answer within 2 s"
    request.result()
    return _response_json(writer)


@pytest.mark.timeout(60)
async def test_connect_during_the_hold_joins_the_running_recovery(
    running_radio: _RunningRadio,
) -> None:
    """MOR-6378: Connect on a dead link is answered, and logs in nowhere."""
    run = running_radio
    run.sim.keepalive_hold_s = 85.0
    server = WebServer(run.radio, WebConfig(port=0))
    logins = run.sim.login_count
    generations: list[int] = []
    run.radio._state_store.subscribe_provider_generation(generations.append)
    run.sim.fault_plan = _cut_link()
    await run.observe(10.0)

    assert await _press(run, server, "connect") == (200, {"status": "reconnecting"})
    await run.observe(28.0)
    # MOR-6111: only a new provider generation can end the clients' keys.
    assert generations == [], run.diagnostic()

    took, stages = await _usable_after_return(run, 20.0)
    assert took <= 2.0, stages
    assert len(generations) == 1, run.diagnostic()
    await run.observe(30.0)
    assert run.sim.login_count == logins, run.diagnostic()
    assert run.sim.busy_rejects == 0, run.diagnostic()


@pytest.mark.timeout(60)
@pytest.mark.parametrize("control_alive", [False, True])
async def test_disconnect_ends_the_hold_at_once(
    running_radio: _RunningRadio, control_alive: bool
) -> None:
    """MOR-6378: Disconnect during the hold stops it for good.

    With the control channel still up (only CI-V dead) the session is also
    given back to the radio. Disconnect is also the "Stop trying" of
    MOR-6437: "Try again" after it logs in once.
    """
    run = running_radio
    run.sim.keepalive_hold_s = 85.0
    server = WebServer(run.radio, WebConfig(port=0))
    logins = run.sim.login_count
    plan = _cut_link()
    if control_alive:
        plan.control_to_client = plan.control_from_client = FaultRule()
    run.sim.fault_plan = plan
    await run.observe(10.0)
    assert run.radio._session_lifecycle.recovery_in_flight(), run.diagnostic()

    assert await _press(run, server, "disconnect") == (200, {"status": "disconnected"})
    assert run.radio.conn_state.value == "disconnected"
    assert not run.radio._session_lifecycle.recovery_in_flight()
    if control_alive:
        assert not run.sim.session_held

    run.sim.fault_plan = None
    await run.clock.elapse(120.0)
    assert run.radio.conn_state.value == "disconnected"
    assert run.sim.login_count == logins, run.diagnostic()
    assert _operator_stop(server) == "stopped"

    writer = _FakeWriter()
    retry = asyncio.create_task(
        server._handle_radio_control("/api/v1/radio/connect", writer)  # type: ignore[arg-type]
    )
    await run.clock.elapse_until(retry.done, limit=30.0, description="Try again")
    retry.result()
    assert _response_json(writer) == (200, {"status": "connecting"})
    await run.observe(30.0)
    assert run.radio.conn_state.value == "connected", run.diagnostic()
    assert run.sim.login_count == logins + 1, run.diagnostic()
    assert _operator_stop(server) is None


def _operator_stop(server: WebServer) -> str | None:
    """``connection.session.operatorStop`` of the state every page reads."""
    state = server._build_public_state_for_delivery()[1]
    return state["connection"]["session"]["operatorStop"]


@pytest.mark.parametrize("radio_model", ["IC-705"])
async def test_waiting_get_freq_leaves_login_to_resident_reconnect_loop(
    running_radio: _RunningRadio, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = running_radio
    radio = run.radio
    runtime = radio._civ_runtime
    phase = radio._control_phase
    release_started = asyncio.Event()
    command_waiting = asyncio.Event()
    resume_command = asyncio.Event()
    discovery_started = asyncio.Event()
    radio_returned = asyncio.Event()
    reconnect_discoveries = 0
    initial_logins = run.sim.login_count
    release = phase.release
    wait_for_recovery = runtime._wait_for_civ_transport_recovery
    discover = transport.IcomTransport._discover

    async def release_with_waiting_command() -> None:
        if asyncio.current_task() is runtime._reconnect_task:
            release_started.set()
            await command_waiting.wait()
        await release()

    async def read_during_release() -> int:
        await release_started.wait()
        return await radio.get_freq(bypass_cache=True)

    async def wait_during_handoff(timeout: float | None = None) -> None:
        if asyncio.current_task() is command:
            command_waiting.set()
            await resume_command.wait()
        await wait_for_recovery(timeout=timeout)

    async def observe_discovery(ctrl: transport.IcomTransport) -> None:
        nonlocal reconnect_discoveries
        loop_task = radio._reconnect_task
        if (
            ctrl is radio._ctrl_transport
            and loop_task is not None
            and not loop_task.done()
        ):
            reconnect_discoveries += 1
            if reconnect_discoveries == 1:
                discovery_started.set()
                await radio_returned.wait()
        await discover(ctrl)

    monkeypatch.setattr(phase, "release", release_with_waiting_command)
    monkeypatch.setattr(
        runtime, "_wait_for_civ_transport_recovery", wait_during_handoff
    )
    monkeypatch.setattr(transport.IcomTransport, "_discover", observe_discovery)
    command = asyncio.create_task(read_during_release())
    try:
        run.sim.fault_plan = FaultPlan(
            control_to_client=FaultRule(drop_probability=1.0),
            civ_to_client=FaultRule(drop_probability=1.0),
        )
        assert runtime.request_recovery_now("LAN session lost")
        await run.clock.elapse_until(
            discovery_started.is_set,
            limit=90.0,
            description="lifecycle exhaustion and resident control discovery",
        )
        assert any(
            reason == session_lifecycle.LifecycleErrorReason.RECOVERY_EXHAUSTED.value
            for _, _, reason, _ in run.lifecycle
        ), run.diagnostic()
        assert command_waiting.is_set() and not command.done()
        loop_task = radio._reconnect_task
        assert loop_task is not None and not loop_task.done()

        # The command sees an open control socket while the loop owns login.
        resume_command.set()
        await run.clock.elapse(0)
        assert runtime._fast_reconnect_task is None, "get_freq started a second login"
        assert not command.done()

        restored_hz = run.frequency + 1_000
        run.sim.set_frequency(restored_hz)
        run.sim.fault_plan = None
        radio_returned.set()
        await run.clock.elapse_until(
            lambda: loop_task.done() and command.done(),
            limit=12.0,
            description="resident reconnect and waiting frequency read",
        )
        loop_task.result()
        assert command.result() == restored_hz
        assert radio.connected and radio.radio_ready
        assert reconnect_discoveries == 1
        assert run.sim.login_count == initial_logins + 1
    finally:
        command.cancel()
        command_waiting.set()
        radio_returned.set()
        await asyncio.gather(command, return_exceptions=True)


async def _poll_frequency(radio: IcomRadio, interval: float) -> None:
    """Keep reading the frequency, like one more client of the same radio."""
    while True:
        await asyncio.sleep(interval)
        with contextlib.suppress(RigplaneError, OSError):
            await radio.get_freq(bypass_cache=True)


@pytest.mark.parametrize("radio_model", ["IC-705"])
async def test_waiting_get_freq_recovers_during_resident_reconnect_audio_tail(
    running_radio: _RunningRadio,
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    run = running_radio
    radio = run.radio
    runtime = radio._civ_runtime
    lifecycle = radio._session_lifecycle
    audio_started = asyncio.Event()
    finish_audio = asyncio.Event()

    async def hold_audio(snapshot: object, owner_stop_epoch: int) -> None:
        audio_started.set()
        await finish_audio.wait()

    monkeypatch.setattr(radio, "_recover_audio_after_connect", hold_audio)
    # The blackhole also drops logout packets. Let the simulated radio's
    # keepalive lease expire during the outage so it can accept the next login.
    run.sim.keepalive_hold_s = 15.0
    loop_task = asyncio.create_task(radio._reconnect_loop())
    radio._reconnect_task = loop_task
    pollers: list[asyncio.Task[None]] = []
    try:
        with run.failure_diagnostics():
            await run.clock.elapse_until(
                audio_started.is_set, limit=20.0, description="resident audio recovery"
            )
            assert radio.connected
            assert not lifecycle.connect_in_flight()
            assert radio._reconnect_task is loop_task and not loop_task.done()

            logins = run.sim.login_count
            run.sim.fault_plan = FaultPlan(
                control_to_client=FaultRule(drop_probability=1.0),
                control_from_client=FaultRule(drop_probability=1.0),
                civ_to_client=FaultRule(drop_probability=1.0),
                civ_from_client=FaultRule(drop_probability=1.0),
            )
            # Stagger the additional reads so their recovery wait deadlines
            # are spread across the watchdog's final attempt. The fixture's
            # original poll keeps running and supplies the final readback.
            pollers = [
                asyncio.create_task(_poll_frequency(radio, interval))
                for interval in (0.11, 0.23, 0.37, 0.47)
            ]
            watchdog_recovery = await run.clock.elapse_until(
                lambda: runtime._reconnect_task,
                limit=30.0,
                description="data watchdog starting recovery after the second outage",
            )
            assert watchdog_recovery is not None
            await run.clock.elapse_until(
                watchdog_recovery.done,
                # 90 s without a packet, plus the discovery then under way.
                limit=110.0,
                description="data watchdog exhausting its recovery attempts",
            )
            watchdog_recovery.result()
            assert not radio.connected
            assert not run.sim.session_held
            assert radio._reconnect_task is loop_task and not loop_task.done()

            restored_hz = run.frequency + 1_000
            run.sim.set_frequency(restored_hz)
            run.sim.fault_plan = None
            await run.clock.elapse_until(
                lambda: radio.radio_ready and run.last_read_hz == restored_hz,
                limit=20.0,
                description="fresh frequency read during the held audio recovery",
            )
            assert radio.connected and all(not poller.done() for poller in pollers)
            assert run.sim.login_count == logins + 1
            assert radio._reconnect_task is loop_task and not loop_task.done()
            assert not finish_audio.is_set()
    finally:
        run.sim.fault_plan = None
        for poller in pollers:
            poller.cancel()
        finish_audio.set()
        loop_task.cancel()
        await asyncio.gather(loop_task, *pollers, return_exceptions=True)


@pytest.mark.parametrize("outcome", ["cancelled", "raises"])
async def test_lifecycle_connect_failure_clears_handoff_guard(
    running_radio: _RunningRadio, outcome: str
) -> None:
    run = running_radio
    radio = run.radio
    lifecycle = radio._session_lifecycle
    runtime = radio._civ_runtime

    disconnect = asyncio.create_task(radio.disconnect())
    await run.clock.elapse_until(
        disconnect.done, limit=10.0, description="disconnect before failed connect"
    )
    disconnect.result()

    drop_replies = FaultRule(drop_probability=1.0)
    run.sim.fault_plan = FaultPlan(control_to_client=drop_replies)
    connect = asyncio.create_task(lifecycle.connect())
    try:
        await run.clock.elapse_until(
            lambda: drop_replies.dropped > 0,
            limit=2.0,
            description="lifecycle connect waiting for control discovery",
        )
        assert lifecycle.connect_in_flight()
        assert runtime._handoff_in_progress()

        expected_error: type[BaseException] = DiscoveryTimeout
        if outcome == "cancelled":
            connect.cancel()
            expected_error = asyncio.CancelledError
        await run.clock.elapse_until(
            connect.done, limit=20.0, description=f"connect outcome {outcome}"
        )
        with pytest.raises(expected_error):
            connect.result()

        assert not lifecycle.connect_in_flight()
        assert not runtime._handoff_in_progress()
    finally:
        run.sim.fault_plan = None
        if not connect.done():
            connect.cancel()
            await run.clock.elapse_until(
                connect.done, limit=10.0, description="cancelled connect cleanup"
            )
        await asyncio.gather(connect, return_exceptions=True)


@dataclass
class _TokenReplies(FaultRule):
    accepted: int = 0
    rejected: int = 0

    def is_noop(self) -> bool:
        return False

    def decide(
        self, packet: bytes, rng: random.Random, now: float
    ) -> list[tuple[float, bytes]]:
        if len(packet) == 0x40 and packet[0x14:0x16] == b"\x02\x05":
            result = struct.unpack_from("<I", packet, 0x30)[0]
            self.accepted += result == 0
            self.rejected += result == 0xFFFFFFFF
        return [(0.0, packet)]


def _is_ping_request(packet: bytes) -> bool:
    return (
        len(packet) == transport.PING_SIZE
        and struct.unpack_from("<H", packet, 4)[0] == PacketType.PING
        and packet[0x10] == 0
    )


@dataclass
class _DropControlRefresh(FaultRule):
    sender_id: int = 0

    def decide(
        self, packet: bytes, rng: random.Random, now: float
    ) -> list[tuple[float, bytes]] | None:
        is_renewal = len(packet) == 0x40 and packet[0x14:0x16] == b"\x01\x05"
        if (_is_ping_request(packet) or is_renewal) and (
            struct.unpack_from("<I", packet, 8)[0] == self.sender_id
        ):
            return super().decide(packet, rng, now)
        return [(0.0, packet)]


@pytest.mark.parametrize("radio_model", tuple(_LAN_FAKES))
async def test_lan_soft_recovery_rearms_watchdog_and_token_renewal(
    running_radio: _RunningRadio,
) -> None:
    run = running_radio
    radio = run.radio
    ctrl = radio._ctrl_transport
    old_civ = radio._civ_transport
    watchdog, renewal = radio._watchdog_task, radio._token_task
    assert watchdog is not None and renewal is not None
    assert not watchdog.done() and not renewal.done()
    phase = radio._control_phase
    await run.observe(20.0)
    last_renewal = phase._renewal_sent_at
    assert last_renewal is not None, run.diagnostic()
    due_in = last_renewal + phase.TOKEN_RENEWAL_INTERVAL - run.clock()

    # Make CI-V stale enough that soft_reconnect really rebuilds it. Leave
    # control pings and the token reply path intact through the entire race.
    stale_for = radio._civ_ready_idle_timeout + 0.5
    await run.observe(due_in - stale_for - 0.75)
    run.sim.fault_plan = FaultPlan(civ_to_client=_DropCivPayload(drop_probability=1.0))
    await run.observe(stale_for)

    discovery_drop = FaultRule(drop_probability=1.0)
    run.sim.fault_plan = FaultPlan(civ_to_client=discovery_drop)
    reconnect = asyncio.create_task(radio.soft_reconnect())
    try:
        # The first discovery cannot finish before both original sleepers
        # wake. Restore the path for the next real Are-You-There retry.
        during_race = await run.observe(1.0)
    finally:
        run.sim.fault_plan = None

    restored_hz = run.frequency + 1_000
    run.sim.set_frequency(restored_hz)
    # The first attempt dies inside the drop window by design, so the
    # lifecycle backs off 10 s before the rebuild that must succeed. Its
    # handshakes wait on real loopback replies under virtual timeouts; on
    # a loaded host a reply can land after the virtual deadline it raced
    # and the attempt then takes the slow path (discovery retry, the
    # best-effort audio re-arm tail). Await completion with a bounded
    # virtual budget — 120 s covers the backoff plus the rebuild tail
    # many times over — instead of asserting done at a fixed instant. A
    # recovery that never completes still fails here.
    for _ in range(240):
        if reconnect.done():
            break
        await run.observe(0.5)
    assert reconnect.done(), run.diagnostic()
    reconnect.result()
    assert discovery_drop.dropped > 0, run.diagnostic()
    assert any(row[1:3] == ("reconnecting", "recovering") for row in during_race), (
        run.diagnostic()
    )
    renewal_after_rebuild = phase._renewal_sent_at
    await run.observe(_INCIDENT_WINDOW_S, civ_flow=True)
    assert radio._ctrl_transport is ctrl and radio._civ_transport is not old_civ
    assert radio.radio_ready and run.last_read_hz == restored_hz, run.diagnostic()
    assert radio._civ_data_watchdog_task is not None
    assert not radio._civ_data_watchdog_task.done()
    assert (
        radio._watchdog_task is not None
        and not radio._watchdog_task.done()
        and radio._token_task is not None
        and not radio._token_task.done()
        and phase._renewal_sent_at != renewal_after_rebuild
    ), (
        f"CI-V recovered on the original control session, "
        f"original watchdog done={watchdog.done()}, "
        f"original renewal done={renewal.done()}, "
        f"last renewal={phase._renewal_sent_at}, "
        f"at rebuild={renewal_after_rebuild}; {run.diagnostic()}"
    )


@pytest.mark.parametrize("radio_model", tuple(_LAN_FAKES))
async def test_lan_periodic_token_reject_recovers_control_with_live_civ(
    running_radio: _RunningRadio, caplog: pytest.LogCaptureFixture
) -> None:
    run = running_radio
    initial_token = run.radio._token
    logins = run.sim.login_count
    replies = _TokenReplies()
    run.sim.fault_plan = FaultPlan(control_to_client=replies)

    # Rotate only the control credential. The simulator's normal renewal
    # handler emits the recorded reject; CI-V remains owned and still answers.
    run.sim._retire_token()
    hz = run.frequency + 1_000
    run.sim.set_frequency(hz)
    await run.observe(2.0)
    assert run.last_read_hz == hz and run.radio.radio_ready, run.diagnostic()
    event_start = len(run.lifecycle)
    await run.observe(_INCIDENT_WINDOW_S)
    assert replies.rejected > 0, run.diagnostic()
    assert run.sim.login_count > logins and run.radio._token != initial_token, (
        f"periodic renewal rejects={replies.rejected}, "
        f"CI-V read after rejection={run.last_read_hz}; {run.diagnostic()}"
    )
    assert run.radio.radio_ready and run.last_read_hz == hz, run.diagnostic()
    states = [state for _, state, _, _ in run.lifecycle[event_start:]]
    assert "recovering" in states and states[-1] == "connected", run.diagnostic()
    assert "control token renewal rejected, escalating to full reconnect" in caplog.text


async def test_lan_close_diagnostics_include_tracked_retransmission(
    running_radio: _RunningRadio, capsys: pytest.CaptureFixture[str]
) -> None:
    run = running_radio
    civ = run.radio._civ_transport
    first_send = len(run.openclose_close_sends)
    await run.radio._send_open_close(open_stream=False)
    seq = (civ.send_seq - 1) & 0xFFFF
    civ._retransmit(seq)
    await await_until(
        lambda: any(
            event["decision"] == "accepted_close"
            for event in run.sim.civ_openclose_history
        ),
        description="injected stream-owner close received by simulator",
    )
    sends = run.openclose_close_sends[first_send:]
    assert len(sends) == 2
    assert "in _send_open_close_on_transport\n" in sends[0]
    assert "in _retransmit\n" in sends[1]
    assert all(f"seq={seq} " in send for send in sends)
    with (
        pytest.raises(AssertionError, match="injected close"),
        run.failure_diagnostics(),
    ):
        assert run.sim.session_held, "injected close released the session"
    output = capsys.readouterr().out
    assert "civ_openclose_history=" in output and "accepted_close" in output
    assert all(send in output for send in sends)


# Start the radio's reply sequence so normal CI-V traffic crosses 0xffff.
@pytest.mark.parametrize("initial_sim_civ_seq", [0x10000 - 9_500])
# 43 virtual minutes of real socket round trips: 11 s on a host under load 5-21,
# over the module's 30 s under load 27.
@pytest.mark.timeout(120)
async def test_lan_token_hold_expires_after_43_minutes_and_control_recovers(
    running_radio: _RunningRadio,
    initial_sim_civ_seq: int,
) -> None:
    run = running_radio
    with run.failure_diagnostics():
        initial_token = run.radio._token
        ctrl = run.radio._ctrl_transport
        logins = run.sim.login_count
        replies = _TokenReplies()
        drop = _DropControlRefresh(drop_probability=1.0, sender_id=ctrl.my_id)
        plan = FaultPlan(control_to_client=replies)
        run.sim.fault_plan = plan
        expiry = run.started_at + _HEALTHY_RUN_S
        healthy = await run.observe(
            expiry - run.sim.keepalive_hold_s - run.clock(),
            interval=2.0,
            civ_flow=True,
        )
        assert all(row[1:3] == ("connected", "ready") for row in healthy), (
            run.diagnostic()
        )
        assert replies.accepted >= 40, run.diagnostic()
        assert run.sim.login_count == logins and run.sim.token == initial_token
        assert run.sim._civ_seq < initial_sim_civ_seq, (
            "simulator CI-V sequence did not wrap"
        )

        # Lose only the old control socket's lease refreshes. Let the existing
        # radio timer expire the session at ~43 minutes while CI-V still answers.
        plan.control_from_client = drop
        before_expiry = await run.observe(
            expiry - 1.0 - run.clock(), interval=0.5, civ_flow=True
        )
        assert all(row[1:3] == ("connected", "ready") for row in before_expiry), (
            run.diagnostic()
        )
        assert run.sim.session_held and run.sim.login_count == logins, run.diagnostic()
        await run.observe(2.0)
        assert drop.dropped > 0, run.diagnostic()
        assert run.sim.last_release_reason == "keepalive_timeout", run.diagnostic()
        assert run.sim.token != initial_token, run.diagnostic()
        plan.control_from_client = FaultRule()
        hz = run.frequency + 2_000
        run.sim.set_frequency(hz)
        await run.observe(_INCIDENT_WINDOW_S)
        assert replies.rejected > 0, run.diagnostic()
        assert run.sim.login_count > logins and run.radio._token == run.sim.token, (
            f"hold expired at ~43 min, accepted renewals={replies.accepted}, "
            f"rejected renewals={replies.rejected}, "
            f"CI-V read after expiry={run.last_read_hz}; {run.diagnostic()}"
        )
        assert run.radio.radio_ready and run.last_read_hz == hz, run.diagnostic()


@pytest.mark.parametrize(
    ("radio_model", "delivery"),
    [
        ("IC-7610", "receive_callback"),
        ("IC-7610", "send_exception"),
        ("IC-705", "send_exception"),
    ],
)
async def test_lan_connected_udp_continues_after_wsaeconnreset(
    running_radio: _RunningRadio,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    delivery: str,
) -> None:
    run = running_radio
    ctrl = run.radio._ctrl_transport
    assert ctrl._udp_transport is not None
    protocol = ctrl._udp_transport.get_protocol()
    ping_task = ctrl._ping_task
    assert ping_task is not None and not ping_task.done()
    raw_send = ctrl._raw_send
    injected = False
    resumed = False

    def send_with_one_udp_reset(packet: bytes) -> None:
        nonlocal injected, resumed
        if _is_ping_request(packet):
            if not injected:
                injected = True
                error = ConnectionResetError(10054, "WSAECONNRESET")
                if delivery == "receive_callback":
                    protocol.error_received(error)
                    return
                raise error
            resumed = True
        raw_send(packet)

    rx_before = ctrl.rx_packet_count
    errors_before = ctrl._udp_error_total
    with monkeypatch.context() as patch:
        patch.setattr(ctrl, "_raw_send", send_with_one_udp_reset)
        await run.clock.elapse(3 * transport.PING_PERIOD)
    assert injected
    stopped_by = (
        ping_task.exception()
        if ping_task.done() and not ping_task.cancelled()
        else None
    )
    assert not ping_task.done(), f"control ping loop stopped with {stopped_by!r}"
    assert resumed, run.diagnostic()
    await await_until(
        lambda: ctrl._udp_error_count == 0 and ctrl.rx_packet_count > rx_before,
        description="control UDP traffic after the reset",
    )
    assert ctrl._udp_error_total == errors_before + 1
    assert "WSAECONNRESET" in caplog.text
    with caplog.at_level(logging.INFO, logger=radio_reconnect.__name__):
        await run.clock.elapse(
            run.radio._WATCHDOG_HEALTH_LOG_INTERVAL + run.radio.WATCHDOG_CHECK_INTERVAL
        )
    assert any(
        f"ctrl_udp_errors={errors_before + 1}" in message for message in caplog.messages
    )
    assert run.radio._ctrl_transport is ctrl and run.radio.radio_ready, run.diagnostic()


# ---------------------------------------------------------------------------
# MOR-6378: a transmit press right after a cut link returns.
#
# The radio either refuses the press visibly or keys; an accepted press
# that no radio ever hears is the defect. The LAN station below is the
# ``running_radio`` fixture's shape plus a stateful-PTT simulator, the
# production managed-TX composition and a started web server, so the
# press goes through the real managed-transmit web handler.
# ---------------------------------------------------------------------------

_PTT_ON_PAYLOAD = b"\x1c\x00\x01"
_OPENCLOSE_OPEN_OPERATION = 0x04


@dataclass
class _TxStation:
    run: _RunningRadio
    server: WebServer
    composition: ManagedTxComposition
    wire: _WireLog
    #: Why and when the last wait for the simulator to key gave up, if it did.
    keyed_wait_error: str | None = None
    keyed_wait_ended_at: float | None = None

    def provider_generation(self) -> int | None:
        return self.composition.authority.snapshot_nowait().provider_generation

    def press_snapshot(self) -> dict[str, Any]:
        """Client session identity/generation as the press is made."""
        radio = self.run.radio
        return {
            "at": round(self.run.clock() - self.run.started_at, 3),
            "civ_epoch": radio._civ_epoch,
            "provider_generation": self.provider_generation(),
            "sim_owner": self.run.sim.owner,
            "connection_identity": radio.connection_identity,
        }

    def ptt_history(self) -> str:
        """What happened to PTT, for a press the simulator was not seen keyed on.

        MOR-6617: an ON frame was received and ``ptt_on`` was never seen True.
        ``elapse_until`` looks only between timer steps, so the times tell a
        key-then-unkey from a late delivery, and the authority tells who sent
        an OFF. All times are virtual seconds from the start of the run.
        """
        sim = self.run.sim
        start = self.run.started_at
        tx = self.composition.authority.snapshot_nowait()
        state = tx.state

        def timed(events: list[tuple[float, bool]]) -> list[tuple[float, bool]]:
            return [(round(at - start, 3), on) for at, on in events]

        frames = [(round(at - start, 3), what, civ) for at, what, civ in self.wire.ptt]
        gave_up = [(round(at - start, 3), ports) for at, ports in self.wire.gave_up]
        ended = self.keyed_wait_ended_at
        return (
            f"sim_ptt_on={sim.ptt_on}, "
            f"ptt_set_writes={timed(sim.ptt_set_writes)}, "
            f"ptt_transitions={timed(sim.ptt_transitions)}, "
            f"ptt_datagrams={frames[-20:]}, "
            f"wait_ended_at={None if ended is None else round(ended - start, 3)}, "
            f"keyed_wait_error={self.keyed_wait_error!r}, "
            f"select_gave_up={len(gave_up)} last={gave_up[-8:]}, "
            f"authority=(intent={state.intent.kind.value}, "
            f"release_plan={state.release_plan}, "
            f"pending_effect={state.pending_effect}, "
            f"last_actuation={state.last_actuation}, "
            f"last_error={state.last_error!r}, notice={state.notice!r}, "
            f"last_release={tx.last_release})"
        )

    def diagnostic(self, status: int, body: Any, at_press: dict[str, Any]) -> str:
        radio = self.run.radio
        sim = self.run.sim
        return (
            f"http_status={status}, http_body={body!r}, "
            f"radio_ready={radio.radio_ready}, "
            f"conn_state={radio.conn_state.value}, "
            f"logins={sim.login_count}, "
            f"ptt_on_frame_received={_ptt_on_frame_received(sim)}, "
            f"{self.ptt_history()}, "
            f"last_open_decision={_last_open_decision(sim)}, "
            f"at_press={at_press!r}; {self.run.diagnostic()}"
        )


def _ptt_on_frame_received(sim: MockIcomRadio) -> bool:
    return any(_PTT_ON_PAYLOAD in frame for frame in sim.civ_frames_received)


def _last_open_decision(sim: MockIcomRadio) -> str | None:
    opens = [
        event
        for event in sim.civ_openclose_history
        if event.get("operation") == _OPENCLOSE_OPEN_OPERATION
    ]
    return str(opens[-1].get("decision")) if opens else None


async def _await_provider(station: _TxStation, *, present: bool) -> None:
    await station.run.clock.elapse_until(
        lambda: (station.provider_generation() is not None) is present,
        limit=600.0,
        description=("TX admission published" if present else "TX admission revoked"),
    )


async def _press_transmit(station: _TxStation, operation: str) -> tuple[int, Any]:
    """One press through the real managed-transmit web handler."""
    body = json.dumps({"operation": operation}).encode()
    reader = asyncio.StreamReader()
    reader.feed_data(body)
    reader.feed_eof()
    writer = _FakeWriter()
    request = asyncio.create_task(
        station.server._handle_http_managed_tx(
            "/api/v1/managed-transmit/command",
            writer,  # type: ignore[arg-type]
            {"content-length": str(len(body))},
            reader,
        )
    )
    await station.run.clock.elapse_until(
        request.done, limit=30.0, description=f"{operation} answer"
    )
    request.result()
    return _response_json(writer)


async def _press_and_keyed(station: _TxStation) -> tuple[int, Any, bool]:
    """Press transmit_on; when accepted, give the radio 5 s to key."""
    status, body = await _press_transmit(station, "transmit_on")
    if status != 202:
        return status, body, False
    try:
        await station.run.clock.elapse_until(
            lambda: station.run.sim.ptt_on,
            limit=5.0,
            description="simulated radio keyed",
        )
    except AssertionError as error:
        station.keyed_wait_error = str(error)
        station.keyed_wait_ended_at = station.run.clock()
        return status, body, False
    return status, body, True


async def _release_if_keyed(station: _TxStation) -> None:
    if not station.run.sim.ptt_on:
        return
    await _press_transmit(station, "force_off")
    with contextlib.suppress(AssertionError):
        await station.run.clock.elapse_until(
            lambda: not station.run.sim.ptt_on,
            limit=5.0,
            description="simulated radio unkeyed",
        )


@pytest.fixture
async def tx_station(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    loopback_delivery: list[str],
    initial_sim_civ_seq: int,
    radio_model: str,
    tmp_path: Path,
    wire_log: _WireLog,
) -> AsyncIterator[_TxStation]:
    assert asyncio.get_running_loop().time is virtual_clock
    # ``civ`` stamps each pending CI-V waiter and ``_civ_rx`` expires them, so
    # both must read the same clock (MOR-6648).
    for module in (
        _civ_rx,
        civ_module,
        _control_phase,
        _dual_rx_runtime,
        radio_module,
        radio_reconnect,
        session_lifecycle,
        simulator,
        startup_checks,
        transport,
        managed_tx_authority,
        managed_tx_effect_lane,
        web_server_module,
    ):
        virtual_clock.scope_to(monkeypatch, module)
        monkeypatch.setattr(module, "asyncio", asyncio)

    sim = _LAN_FAKES[radio_model](
        single_owner=True,
        keepalive_hold_s=90.0,
        stateful_ptt=True,
        capture_civ_frames=True,
    )
    frequency = _FREQUENCY_HZ
    sim.set_frequency(frequency)
    sim._civ_seq = initial_sim_civ_seq
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        profile=resolve_radio_profile(model=radio_model),
        auto_reconnect=True,
    )
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    running = _RunningRadio(sim, radio, virtual_clock, frequency, virtual_clock())
    running.openclose_close_sends = loopback_delivery
    radio._session_lifecycle.add_event_listener(running.record_lifecycle)
    connect = asyncio.create_task(radio.connect())
    poll = None
    server: WebServer | None = None
    try:
        await virtual_clock.elapse(20.0)
        assert connect.done(), "initial LAN connection did not complete"
        connect.result()
        poll = asyncio.create_task(running.poll())
        await running.observe(30.0)
        healthy = await running.observe(2.0, civ_flow=True)
        assert all(row[1:3] == ("connected", "ready") for row in healthy), (
            running.diagnostic()
        )
        assert running.last_read_hz == frequency, running.diagnostic()
        server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
        prepare_managed_tx_observation_generation(server)
        bind = asyncio.create_task(
            composition.bind_state_store(server.command_state_store)
        )
        await virtual_clock.elapse_until(
            bind.done, limit=30.0, description="TX state bind"
        )
        bind.result()
        attach_managed_tx_composition(server, composition)
        start = asyncio.create_task(server.start())
        # Start and stop wait on worker threads (a real deadline) and on CI-V
        # send pacing (virtual time, released by the wait itself).
        await await_until_released(
            start.done, virtual_clock, timeout=30.0, description="web server start"
        )
        start.result()
        station = _TxStation(running, server, composition, wire_log)
        await _await_provider(station, present=True)
        yield station
    finally:
        sim.fault_plan = None
        try:
            if server is not None:
                stop = asyncio.create_task(server.stop())
                await await_until_released(
                    stop.done,
                    virtual_clock,
                    timeout=30.0,
                    description="web server stop",
                )
                stop.result()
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
                    pytest.fail("LAN TX test teardown did not complete")
            finally:
                await sim.stop()


async def _cut_with_reboot(station: _TxStation) -> None:
    """Cut the link while the radio forgets the session (``sim.reboot``)."""
    station.run.sim.reboot(at=0.0, down_for=3600.0, busy_for=0.0)
    await station.run.observe(10.0)
    await _await_provider(station, present=False)


def _restore_rebooted(station: _TxStation) -> None:
    station.run.sim._down_until = 0.0
    station.run.sim._busy_until = 0.0


@pytest.mark.timeout(120)
@pytest.mark.parametrize("radio_model", tuple(_LAN_FAKES))
async def test_tx_press_right_after_reboot_restore_is_refused_or_keys(
    tx_station: _TxStation,
) -> None:
    """MOR-6378: after a reboot cut, the first press is refused or keys.

    On the broken code the soft reconnect reports success with no data
    from the radio, TX admission is published while ``radio_ready`` is
    false, and this press is answered 202 while the simulator's fence
    drops the PTT-on frame: neither refusal nor keying.
    """
    station = tx_station
    await _cut_with_reboot(station)
    _restore_rebooted(station)
    await _await_provider(station, present=True)

    at_press = station.press_snapshot()
    status, body, keyed = await _press_and_keyed(station)
    assert status != 202 or keyed, station.diagnostic(status, body, at_press)
    await _release_if_keyed(station)


@pytest.mark.timeout(120)
@pytest.mark.parametrize("radio_model", tuple(_LAN_FAKES))
async def test_tx_press_right_after_held_session_restore_keys(
    tx_station: _TxStation,
) -> None:
    """MOR-6378: a plain cut the radio holds the session through still keys.

    The press goes out as soon as TX admission returns after the link,
    with no new login: the hold case the soft reconnect exists for.
    """
    station = tx_station
    run = station.run
    logins = run.sim.login_count
    run.sim.fault_plan = _cut_link()
    await run.observe(10.0)
    await _await_provider(station, present=False)
    run.sim.fault_plan = None
    await _await_provider(station, present=True)
    assert run.sim.login_count == logins, run.diagnostic()

    at_press = station.press_snapshot()
    status, body, keyed = await _press_and_keyed(station)
    assert status == 202 and keyed, station.diagnostic(status, body, at_press)
    await _release_if_keyed(station)


@pytest.mark.timeout(120)
@pytest.mark.parametrize("radio_model", tuple(_LAN_FAKES))
async def test_tx_press_ten_seconds_after_reboot_recovery_keys(
    tx_station: _TxStation,
) -> None:
    """Control for the reboot cut: a press after recovery has settled keys.

    Same cut and restore as the immediate-press row, but the press waits
    until TX admission is back and the link has had ~10 s to settle, so
    only the timing differs.
    """
    station = tx_station
    await _cut_with_reboot(station)
    _restore_rebooted(station)
    await _await_provider(station, present=True)
    await station.run.observe(10.0)
    assert station.run.radio.radio_ready, station.run.diagnostic()

    at_press = station.press_snapshot()
    status, body, keyed = await _press_and_keyed(station)
    assert status == 202 and keyed, station.diagnostic(status, body, at_press)
    await _release_if_keyed(station)
