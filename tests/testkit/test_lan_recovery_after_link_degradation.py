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

pytestmark = pytest.mark.timeout(30)

_ALL_MODELS = pytest.mark.parametrize("model", ["IC-7610", "IC-705", "IC-9700"])
_IC7610 = pytest.mark.parametrize("model", ["IC-7610"])
_FREQUENCIES = {"IC-7610": 14_074_000, "IC-705": 7_074_000, "IC-9700": 144_174_000}
_HEALTHY_RUN_S = 43 * 60
_INCIDENT_WINDOW_S = 150.0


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
    control: list[tuple[float, str, bool]] = field(default_factory=list)
    attempts: list[tuple[float, dict[str, Any]]] = field(default_factory=list)
    lifecycle: list[tuple[float, str, str, int | None]] = field(default_factory=list)
    last_read_hz: int | None = None

    def record_attempt(self, status: dict[str, Any]) -> None:
        self.attempts.append((self.clock() - self.started_at, status))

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

    async def observe(
        self, seconds: float, *, interval: float = 0.25
    ) -> list[tuple[float, str, str, str]]:
        samples = []
        deadline = self.clock() + seconds
        while self.clock() < deadline:
            await self.clock.elapse(min(interval, deadline - self.clock()))
            health = classify_radio_health(self.radio, now_monotonic=self.clock())
            sample = (health["radioLink"], health["readiness"], health["likelyCause"])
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
            f"health={self.health}, control={self.control}, resident={self.attempts}, "
            f"lifecycle={self.lifecycle}, logins={self.sim.login_count}, "
            f"busy_rejects={self.sim.busy_rejects}, last_read_hz={self.last_read_hz}"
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
def initial_sim_civ_seq() -> int:
    return 1


@pytest.fixture
async def running_radio(
    model: str,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    initial_sim_civ_seq: int,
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
    sim._civ_seq = initial_sim_civ_seq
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
    radio._session_lifecycle.add_event_listener(running.record_lifecycle)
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


@_ALL_MODELS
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


@_ALL_MODELS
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


@_ALL_MODELS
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


@_IC7610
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
    run.sim.fault_plan = FaultPlan(civ_to_client=_ReplyFault(drop_probability=1.0))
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
    await run.observe(20.0)
    assert reconnect.done(), run.diagnostic()
    reconnect.result()
    assert discovery_drop.dropped > 0, run.diagnostic()
    assert any(row[1:3] == ("reconnecting", "recovering") for row in during_race), (
        run.diagnostic()
    )
    renewal_after_rebuild = phase._renewal_sent_at
    await run.observe(_INCIDENT_WINDOW_S)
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


@_IC7610
async def test_lan_periodic_token_reject_recovers_control_with_live_civ(
    running_radio: _RunningRadio,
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
    await run.observe(_INCIDENT_WINDOW_S)
    assert replies.rejected > 0, run.diagnostic()
    assert run.sim.login_count > logins and run.radio._token != initial_token, (
        f"periodic renewal rejects={replies.rejected}, "
        f"CI-V read after rejection={run.last_read_hz}; {run.diagnostic()}"
    )


@_IC7610
# Start the radio's reply sequence so normal CI-V traffic crosses 0xffff.
@pytest.mark.parametrize("initial_sim_civ_seq", [0x10000 - 9_500])
async def test_lan_token_hold_expires_after_43_minutes_and_control_recovers(
    running_radio: _RunningRadio,
    initial_sim_civ_seq: int,
) -> None:
    run = running_radio
    initial_token = run.radio._token
    ctrl = run.radio._ctrl_transport
    logins = run.sim.login_count
    replies = _TokenReplies()
    drop = _DropControlRefresh(drop_probability=1.0, sender_id=ctrl.my_id)
    plan = FaultPlan(control_to_client=replies)
    run.sim.fault_plan = plan
    expiry = run.started_at + _HEALTHY_RUN_S
    healthy = await run.observe(
        expiry - run.sim.keepalive_hold_s - run.clock(), interval=2.0
    )
    assert all(row[1:3] == ("connected", "ready") for row in healthy), run.diagnostic()
    assert replies.accepted >= 40, run.diagnostic()
    assert run.sim.login_count == logins and run.sim.token == initial_token
    assert run.sim._civ_seq < initial_sim_civ_seq, (
        "simulator CI-V sequence did not wrap"
    )

    # Lose only the old control socket's lease refreshes. Let the existing
    # radio timer expire the session at ~43 minutes while CI-V still answers.
    plan.control_from_client = drop
    before_expiry = await run.observe(expiry - 1.0 - run.clock(), interval=0.5)
    assert all(row[1:3] == ("connected", "ready") for row in before_expiry), (
        run.diagnostic()
    )
    assert run.sim.session_held, run.diagnostic()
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


@_IC7610
async def test_lan_reboot_recovers_after_busy_window_and_radio_id_change(
    running_radio: _RunningRadio,
) -> None:
    run = running_radio
    previous = run.radio._ctrl_transport.remote_id
    # Use the existing previous-session-active response during reboot recovery.
    run.sim.reboot(at=0, down_for=1.0, busy_for=75.0)
    run.sim.radio_id ^= 1
    run.sim.set_frequency(run.frequency + 1_000)
    samples = await run.observe(_INCIDENT_WINDOW_S)
    assert run.sim.reboot_count == 1 and run.sim.busy_rejects > 0, run.diagnostic()
    assert any(row[1] == "reconnecting" for row in samples), run.diagnostic()
    assert run.radio._ctrl_transport.remote_id == run.sim.radio_id != previous, (
        run.diagnostic()
    )
    assert run.radio.radio_ready and run.last_read_hz == run.frequency + 1_000, (
        run.diagnostic()
    )


@_IC7610
async def test_lan_reconnect_after_reboot_with_rebound_control_reply_port(
    running_radio: _RunningRadio, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = running_radio
    healthy = await run.observe(
        run.started_at + _HEALTHY_RUN_S - run.clock(), interval=2.0
    )
    assert all(row[1:3] == ("connected", "ready") for row in healthy), run.diagnostic()

    ctrl = run.sim._ctrl_proto
    assert ctrl is not None
    # Model asymmetric NAT rebinding: requests still arrive at the configured
    # port, but the healthy radio's responses leave a different UDP port.
    loop = asyncio.get_running_loop()
    reply_endpoint, _ = await loop.create_datagram_endpoint(
        asyncio.DatagramProtocol, local_addr=("127.0.0.1", 0)
    )
    assert reply_endpoint.get_extra_info("sockname")[1] != run.sim.control_port
    sent = 0

    def reply_from_rebound_port(packet: bytes, addr: tuple[str, int]) -> None:
        nonlocal sent
        reply_endpoint.sendto(packet, addr)
        sent += 1

    try:
        with monkeypatch.context() as patch:
            patch.setattr(ctrl, "send", reply_from_rebound_port)
            run.sim.reboot(at=0, down_for=0.25, busy_for=0.0)
            for _ in range(40):
                (sample,) = await run.observe(0.25)
                if sample[2] != "ready":
                    break
            else:
                pytest.fail(
                    f"radio never lost readiness after reboot; {run.diagnostic()}"
                )
            outage = await run.observe(_INCIDENT_WINDOW_S)
    finally:
        reply_endpoint.close()

    assert sent > 0 and run.sim.reboot_count == 1, run.diagnostic()
    assert any(row[3] == "radio_network_lost" for row in outage), run.diagnostic()
    assert outage[-1][1:3] == ("connected", "ready"), (
        f"sent {sent} control replies from the rebound port; "
        f"ready samples in the 150s window={sum(row[2] == 'ready' for row in outage)}, "
        f"final health={outage[-1]}; {run.diagnostic()}"
    )


@_IC7610
@pytest.mark.parametrize("delivery", ["receive_callback", "send_exception"])
async def test_lan_connected_udp_continues_after_wsaeconnreset(
    running_radio: _RunningRadio, monkeypatch: pytest.MonkeyPatch, delivery: str
) -> None:
    run = running_radio
    ctrl = run.radio._ctrl_transport
    assert ctrl._udp_transport is not None
    protocol = ctrl._udp_transport.get_protocol()
    ping_task = ctrl._ping_task
    assert ping_task is not None and not ping_task.done()
    raw_send = ctrl._raw_send
    injected = False

    def send_with_one_udp_reset(packet: bytes) -> None:
        nonlocal injected
        if not injected and _is_ping_request(packet):
            injected = True
            error = ConnectionResetError(10054, "WSAECONNRESET")
            if delivery == "receive_callback":
                protocol.error_received(error)
                return  # the ping whose reply was replaced by the error
            raise error
        raw_send(packet)

    rx_before = ctrl.rx_packet_count
    errors_before = ctrl._udp_error_total
    with monkeypatch.context() as patch:
        patch.setattr(ctrl, "_raw_send", send_with_one_udp_reset)
        await run.observe(3.0)
    assert injected
    if delivery == "receive_callback":
        assert ctrl._udp_error_total == errors_before + 1
        assert ctrl._udp_error_count == 0 and ctrl.rx_packet_count > rx_before, (
            f"control UDP stopped delivering datagrams after error_received; "
            f"{run.diagnostic()}"
        )
    else:
        # Send one more ping explicitly to distinguish a dead periodic sender
        # from a receive path that can no longer deliver the reply.
        rx_before = ctrl.rx_packet_count
        ctrl._send_ping()
        await run.observe(1.0)
        assert ctrl.rx_packet_count > rx_before, run.diagnostic()
    stopped_by = ping_task.exception() if ping_task.done() else None
    assert not ping_task.done(), f"control ping loop stopped with {stopped_by!r}"
    assert run.radio.radio_ready, run.diagnostic()
