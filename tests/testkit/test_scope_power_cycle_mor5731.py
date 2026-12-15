"""MOR-5731: the real scope websocket survives an ACK-only reboot write."""

from __future__ import annotations

import asyncio

import aiohttp
import pytest

from rigplane.commands import parse_civ_frame
from rigplane.core.types import CivFrame
from rigplane.profiles import resolve_radio_profile
from rigplane.runtime import _civ_rx
from rigplane.runtime.radio import IcomRadio
from rigplane.runtime.scope_session import (
    SCOPE_RECOVERY_FRAME_WAIT_SECONDS,
    SCOPE_RECOVERY_SILENCE_SECONDS,
    ScopeSession,
    ScopeState,
)
from rigplane.scope.models import FollowView, ScopeDemand, Subscription
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web.protocol import (
    ScopeEnableRequest,
    decode_scope_enable_result,
    decode_scope_frame_v2,
    encode_scope_enable,
    encode_scope_subscription,
)
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.icom.scope_control import ScopeControlSimulator
from rigplane_testkit.leaked_radio_guard import fake_connected

_PROFILES = [("IC-7610", 0x98, b"\x98"), ("IC-7300", 0x94, b"\x94")]


class _RebootScopeRadio(ScopeControlSimulator):
    def __init__(self, address: int, model_id: bytes) -> None:
        super().__init__(
            radio_addr=address,
            scope_stream=True,
            capture_civ_frames=True,
        )
        self.model_id = model_id
        self.reboot_wire_start = 0
        self.ignored_output_writes = 0
        self._ignore_next_output = False

    def _begin_reboot(
        self,
        down_for: float,
        busy_for: float,
        notice: bool = False,
        hold_notice_window: bool = False,
    ) -> None:
        self.reboot_wire_start = len(self.civ_frames_received)
        super()._begin_reboot(down_for, busy_for, notice, hold_notice_window)
        self._scope_10 = self._scope_11 = 0
        self._ignore_next_output = True

    def _dispatch_scope(self, payload: bytes, from_addr: int) -> bytes | None:
        if payload == b"\x11\x01" and self._ignore_next_output:
            self._ignore_next_output = False
            self.ignored_output_writes += 1
            return self._civ_ack(from_addr, self._radio_addr)
        return super()._dispatch_scope(payload, from_addr)


@pytest.mark.realtime(reason="real LAN simulator, reconnect and scope websocket")
@pytest.mark.timeout(180)
@pytest.mark.parametrize(
    ("model", "address", "model_id"), _PROFILES, ids=[p[0] for p in _PROFILES]
)
@pytest.mark.parametrize("enable_before_reboot", [False, True])
async def test_scope_frames_return_after_power_cycle_without_enable(
    model: str,
    address: int,
    model_id: bytes,
    monkeypatch: pytest.MonkeyPatch,
    enable_before_reboot: bool,
) -> None:
    sim = _RebootScopeRadio(address, model_id)
    await sim.start()
    radio = IcomRadio(
        host="127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model=model,
        auto_reconnect=True,
    )
    server: WebServer | None = None
    reader: asyncio.Task[None] | None = None
    allow_verification = asyncio.Event()
    try:
        await radio.connect()
        server = WebServer(
            radio,
            WebConfig(
                host="127.0.0.1",
                port=0,
            ),
        )
        await server.start()
        await await_until(lambda: radio.radio_ready, timeout=30)
        assert server._radio_scope_session is radio.scope_session()
        assert sim._scope_11 == 0
        async with aiohttp.ClientSession(trust_env=False) as client:
            async with client.ws_connect(
                f"http://127.0.0.1:{server.port}/api/v1/scope"
            ) as ws:
                frames = 0
                enable_received = asyncio.Event()

                async def receive() -> None:
                    nonlocal frames
                    async for message in ws:
                        if message.type is aiohttp.WSMsgType.BINARY:
                            decode_scope_frame_v2(message.data)
                            frames += 1
                        elif message.type is aiohttp.WSMsgType.TEXT:
                            assert '"type":"error"' not in message.data
                            if message.json().get("type") == "enable_result":
                                result = decode_scope_enable_result(message.data)
                                assert result.scope_on and result.output_on
                                enable_received.set()

                reader = asyncio.create_task(receive())
                await ws.send_str(
                    encode_scope_subscription(
                        Subscription("radio", 0, FollowView("vfo", 50_000), 475, 20)
                    )
                )
                await await_until(
                    lambda: (
                        radio.scope_session().active
                        and sim._scope_10 == sim._scope_11 == 1
                    ),
                    timeout=10,
                    description="scope subscription enables the radio session output",
                )
                await await_until(lambda: frames > 0, timeout=10)
                session = radio.scope_session()
                if enable_before_reboot:
                    await ws.send_str(encode_scope_enable(ScopeEnableRequest()))
                    await await_until(enable_received.is_set, timeout=10)
                    assert session._desired[0, "scope_on"] is True
                read_flags = session._read

                async def gated_read_flags() -> ScopeState:
                    if sim.ignored_output_writes == 1 and sim._scope_11 == 0:
                        await allow_verification.wait()
                    return await read_flags()

                monkeypatch.setattr(session, "_read", gated_read_flags)
                ready_states: list[tuple[bool, bool, bool]] = []
                scope_session_ready = radio._scope_session_ready

                async def record_scope_ready() -> None:
                    ready_states.append(
                        (
                            session.observed is not None,
                            (0, "mode") in session._applied,
                            session._reread_pending,
                        )
                    )
                    await scope_session_ready()

                monkeypatch.setattr(radio, "_scope_session_ready", record_scope_ready)
                sim.reboot(at=0, down_for=35, notice=False)
                await await_until(lambda: sim.reboot_count == 1)
                await await_until(lambda: not radio.radio_ready, timeout=20)
                await await_until(lambda: radio.radio_ready, timeout=70)
                recovery_timeout = 2 * server._scope_health_interval + 5
                await await_until(
                    lambda: (
                        sim.ignored_output_writes == 1
                        and session._unverified_writes == 1
                        and not session._writing
                    ),
                    timeout=recovery_timeout,
                )
                assert sim._scope_11 == 0
                assert session.enabled is True
                fact = session.health(civ_flowing=True)
                assert fact.hidden is None
                assert fact.cause is None
                assert (
                    server.build_public_state()["radioHealth"].get("scopeHidden")
                    is not True
                )
                allow_verification.set()
                await await_until(lambda: sim._scope_11 == 1, timeout=recovery_timeout)
                assert sim._scope_10 == sim._scope_11 == 1
                if enable_before_reboot:
                    assert session._desired[0, "scope_on"] is True
                # Soft reconnect; full: test_acked_but_unapplied_enable_is_retried.
                assert ready_states[-1][2] is True
                before_recovered_frame = frames
                await await_until(lambda: frames > before_recovered_frame, timeout=10)
                await await_until(
                    lambda: (
                        server.build_public_state()["radioHealth"].get("scopeHidden")
                        is not True
                    ),
                    timeout=recovery_timeout,
                )
                health = server.build_public_state()["radioHealth"]
                assert health.get("scopeHiddenCause") is None
                assert not reader.done()
                wire = [
                    frame[4:-1]
                    for frame in sim.civ_frames_received[sim.reboot_wire_start :]
                ]
                panel_read = wire.index(b"\x27\x10")
                output_read = wire.index(b"\x27\x11")
                panel_set = wire.index(b"\x27\x10\x01")
                output_sets = [
                    index
                    for index, command in enumerate(wire)
                    if command == b"\x27\x11\x01"
                ]
                assert panel_read < output_read < panel_set < output_sets[0]
                assert len(output_sets) == 2
                retry_reads = [
                    command
                    for command in wire[output_sets[0] + 1 : output_sets[1]]
                    if command in (b"\x27\x10", b"\x27\x11")
                ]
                assert retry_reads == [b"\x27\x10", b"\x27\x11"]
    finally:
        allow_verification.set()
        if reader is not None:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        try:
            if server is not None:
                await server.stop()
        finally:
            try:
                await radio.disconnect()
            finally:
                await sim.stop()
    assert all(frame[4:-1] != b"\x1c\x00\x01" for frame in sim.civ_frames_received)


class _RetainedFlagsScopeRadio(ScopeControlSimulator):
    def __init__(self, address: int, clock: VirtualClock) -> None:
        super().__init__(radio_addr=address, scope_stream=True, clock=clock)
        self.commands: list[bytes] = []
        self.stopped = False

    def cycle(self, *, stopped: bool = False) -> None:
        self._scope_10 = self._scope_11 = 1
        self.stopped = stopped
        self.commands.clear()

    def _dispatch_scope(self, payload: bytes, from_addr: int) -> bytes | None:
        self.commands.append(payload)
        return super()._dispatch_scope(payload, from_addr)

    async def deliver_frames(self, radio: IcomRadio) -> None:
        if self.stopped:
            return
        # Replay the recorded MAIN templates unchanged on every delivery.
        for raw in self._scope_templates[0]:
            await radio._civ_runtime._route_civ_frame(
                parse_civ_frame(raw),
                generation=radio._civ_epoch,
            )

    async def flow_for(
        self, radio: IcomRadio, clock: VirtualClock, seconds: float
    ) -> None:
        deadline = clock() + seconds
        while clock() < deadline:
            clock.advance(min(1, deadline - clock()))
            await self.deliver_reply(radio)
            await self.deliver_frames(radio)

    async def deliver_reply(self, radio: IcomRadio) -> None:
        reply = self._dispatch_civ(0x03, b"", 0xE0)
        assert reply is not None
        await radio._civ_runtime._route_civ_frame(
            parse_civ_frame(reply), generation=radio._civ_epoch
        )


async def _retained_flags_session(
    model: str,
    address: int,
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[_RetainedFlagsScopeRadio, IcomRadio, ScopeSession]:
    sim = _RetainedFlagsScopeRadio(address, clock)
    sim.profile = resolve_radio_profile(model=model)
    radio = IcomRadio("unused", model=model)
    fake_connected(radio)
    monkeypatch.setattr(radio, "_check_connected", lambda: None)
    clock.scope_to(monkeypatch, _civ_rx)

    async def send(raw: bytes, **kwargs: object) -> CivFrame:
        request = parse_civ_frame(raw)
        assert request.command == 0x27
        assert request.sub is not None
        answer = sim._dispatch_civ(
            request.command, bytes([request.sub]) + request.data, request.from_addr
        )
        assert answer is not None
        frame = parse_civ_frame(answer)
        await radio._civ_runtime._route_civ_frame(frame, generation=radio._civ_epoch)
        return frame

    monkeypatch.setattr(radio, "_send_civ_raw", send)
    session = radio.scope_session()
    monkeypatch.setattr(session, "_clock", clock)
    await session.set_output(True)
    await session.user_enable()
    await sim.deliver_frames(radio)
    fact = session.health(civ_flowing=True)
    assert fact.last_frame_at == clock()
    assert fact.hidden is False
    sim.commands.clear()
    return sim, radio, session


@pytest.mark.parametrize(
    ("model", "address"),
    [(p[0], p[1]) for p in _PROFILES],
    ids=[p[0] for p in _PROFILES],
)
@pytest.mark.parametrize("frame_state", ["flowing", "stopped"])
async def test_retained_on_flags_recover_only_without_frame_arrival(
    model: str,
    address: int,
    frame_state: str,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG", logger="rigplane.runtime.scope_session")
    sim, radio, session = await _retained_flags_session(
        model, address, virtual_clock, monkeypatch
    )
    caplog.clear()
    epoch = radio._state_store.provider_generation
    virtual_clock.advance(SCOPE_RECOVERY_SILENCE_SECONDS + 1)
    needs_enable = frame_state == "stopped"
    sim.cycle(stopped=needs_enable)
    await radio._civ_runtime._route_civ_frame(
        parse_civ_frame(sim._civ_nak(0xE0, address)), generation=radio._civ_epoch
    )
    assert not session._reread_pending
    # The first valid reply after silence, with no transport reconnect.
    await sim.deliver_reply(radio)
    assert radio._state_store.provider_generation == epoch
    assert session._reread_pending
    await session.reconcile()
    assert sim.commands == [b"\x10", b"\x11"]
    assert not session._reread_pending
    assert session.health(civ_flowing=True).hidden is None

    await sim.deliver_frames(radio)
    await sim.flow_for(radio, virtual_clock, SCOPE_RECOVERY_SILENCE_SECONDS + 1)
    await session.reconcile()
    if needs_enable:
        assert sim.commands == [b"\x10", b"\x11", b"\x10\x01", b"\x11\x01"]
        assert session._last_frame_at is None
        assert session.health(civ_flowing=True).hidden is None
        assert "event=scope_recovery_started" in caplog.text
        assert "event=scope_flags_read at=" in caplog.text
        assert "event=scope_flag_write at=" in caplog.text
        assert "event=scope_flag_write_acked at=" in caplog.text
        assert "scope_on=True output_on=True" in caplog.text
        assert "desired_scope_on=True desired_output_on=True" in caplog.text
        assert " at=" in caplog.text
        sim.stopped = False
        virtual_clock.advance(1)
        await sim.deliver_frames(radio)
        assert session.health(civ_flowing=True).hidden is False
        assert session._recovery_at is session._recovery_deadline is None
    else:
        assert sim.commands == [b"\x10", b"\x11"]

    before = list(sim.commands)
    for _ in range(3):
        await sim.flow_for(radio, virtual_clock, 1)
        await session.reconcile()
        assert session.health(civ_flowing=True).hidden is False
    assert sim.commands == before
    assert session._desired[0, "scope_on"] is True
    assert session._recovery_at is session._recovery_deadline is None
    assert "event=scope_guard_refused" not in caplog.text


@pytest.mark.parametrize(
    ("model", "address"),
    [(p[0], p[1]) for p in _PROFILES],
    ids=[p[0] for p in _PROFILES],
)
async def test_frames_keep_flowing_through_notified_civ_gap(
    model: str,
    address: int,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger="rigplane.runtime.scope_session")
    sim, radio, session = await _retained_flags_session(
        model, address, virtual_clock, monkeypatch
    )
    gap_started = virtual_clock()
    for _ in range(int(SCOPE_RECOVERY_SILENCE_SECONDS) + 1):
        virtual_clock.advance(1)
        await sim.deliver_frames(radio)
        assert session.health(civ_flowing=True).hidden is False

    session.on_civ_activity(gap_started, virtual_clock())
    assert session._recovery_at == virtual_clock()
    assert session.health(civ_flowing=True).hidden is None
    await session.reconcile()
    assert sim.commands == [b"\x10", b"\x11"]
    for _ in range(
        int(SCOPE_RECOVERY_SILENCE_SECONDS + SCOPE_RECOVERY_FRAME_WAIT_SECONDS) + 1
    ):
        virtual_clock.advance(1)
        await sim.deliver_frames(radio)
        await session.reconcile()
        assert session.health(civ_flowing=True).hidden is False
        assert sim.commands == [b"\x10", b"\x11"]
    assert session._recovery_at is session._recovery_deadline is None
    assert "event=scope_guard_refused" not in caplog.text


@pytest.mark.parametrize(
    ("model", "address"),
    [(p[0], p[1]) for p in _PROFILES],
    ids=[p[0] for p in _PROFILES],
)
async def test_recovery_requires_frame_arrival_after_start(
    model: str,
    address: int,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim, radio, session = await _retained_flags_session(
        model, address, virtual_clock, monkeypatch
    )
    virtual_clock.advance(SCOPE_RECOVERY_SILENCE_SECONDS + 1)
    await sim.deliver_reply(radio)
    await session.reconcile()
    started = virtual_clock()
    await sim.deliver_frames(radio)
    assert session._last_frame_at == started
    assert session._recovery_at == started
    assert session.health(civ_flowing=True).hidden is None
    virtual_clock.advance(1)
    await sim.deliver_frames(radio)
    assert session._last_frame_at == virtual_clock()
    assert session._recovery_at is session._recovery_deadline is None
    assert session.health(civ_flowing=True).hidden is False
    await sim.flow_for(radio, virtual_clock, SCOPE_RECOVERY_SILENCE_SECONDS + 1)
    await session.reconcile()
    assert sim.commands == [b"\x10", b"\x11"]


@pytest.mark.parametrize(
    ("model", "address"),
    [(p[0], p[1]) for p in _PROFILES],
    ids=[p[0] for p in _PROFILES],
)
async def test_recovery_wait_is_bounded_and_does_not_keep_writing(
    model: str,
    address: int,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger="rigplane.runtime.scope_session")
    sim, radio, session = await _retained_flags_session(
        model, address, virtual_clock, monkeypatch
    )
    virtual_clock.advance(SCOPE_RECOVERY_SILENCE_SECONDS + 1)
    sim.cycle(stopped=True)
    await sim.deliver_reply(radio)
    await session.reconcile()
    await sim.flow_for(radio, virtual_clock, SCOPE_RECOVERY_SILENCE_SECONDS + 1)
    await session.reconcile()
    before = list(sim.commands)
    assert before == [b"\x10", b"\x11", b"\x10\x01", b"\x11\x01"]
    deadline = virtual_clock() + SCOPE_RECOVERY_FRAME_WAIT_SECONDS
    assert session._recovery_deadline == deadline
    while virtual_clock() < deadline - 1:
        await sim.flow_for(radio, virtual_clock, 1)
        await session.reconcile()
        assert session.health(civ_flowing=True).hidden is None
        assert sim.commands == before
    assert "event=scope_guard_refused" not in caplog.text
    await sim.flow_for(radio, virtual_clock, 1)
    assert virtual_clock() == deadline
    await session.reconcile()
    fact = session.health(civ_flowing=True)
    assert fact.hidden is True and fact.cause == "silent"
    assert session.menu_guard_active()
    for _ in range(3):
        await sim.flow_for(radio, virtual_clock, 1)
        await session.reconcile()
        fact = session.health(civ_flowing=True)
        assert fact.hidden is True and fact.cause == "silent"
    assert sim.commands == before
    guard_events = [
        record
        for record in caplog.records
        if "event=scope_guard_refused" in record.getMessage()
    ]
    assert len(guard_events) == 1
    assert guard_events[0].levelname == "INFO"
    event = guard_events[0].getMessage()
    assert "cause=silent" in event
    assert "scope_on=True output_on=True" in event
    assert "desired_scope_on=True desired_output_on=True" in event
    sim.stopped = False
    await sim.deliver_frames(radio)
    assert session.health(civ_flowing=True).hidden is False
    assert not session.menu_guard_active()
    assert session._recovery_at is session._recovery_deadline is None


@pytest.mark.parametrize(
    ("model", "address"),
    [(p[0], p[1]) for p in _PROFILES],
    ids=[p[0] for p in _PROFILES],
)
async def test_front_panel_stall_without_civ_gap_is_silent_without_write(
    model: str,
    address: int,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger="rigplane.runtime.scope_session")
    sim, radio, session = await _retained_flags_session(
        model, address, virtual_clock, monkeypatch
    )
    sim.cycle(stopped=True)
    await sim.flow_for(radio, virtual_clock, SCOPE_RECOVERY_SILENCE_SECONDS + 1)
    assert session.observed is not None
    assert session.observed.scope_on and session.observed.output_on
    fact = session.health(civ_flowing=True)
    assert fact.hidden is True and fact.cause == "silent"
    assert session.menu_guard_active()
    assert session._recovery_at is session._recovery_deadline is None
    assert "event=scope_guard_refused" in caplog.text
    assert "cause=silent" in caplog.text
    for _ in range(3):
        await sim.flow_for(radio, virtual_clock, 1)
        await session.reconcile()
        assert session.health(civ_flowing=True).hidden is True
    assert sim.commands == []


@pytest.mark.parametrize(
    ("model", "address"),
    [(p[0], p[1]) for p in _PROFILES],
    ids=[p[0] for p in _PROFILES],
)
@pytest.mark.parametrize("release", [False, True], ids=["paused", "released"])
async def test_pending_power_cycle_recovery_cannot_revive_withdrawn_output(
    model: str,
    address: int,
    release: bool,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim, radio, session = await _retained_flags_session(
        model, address, virtual_clock, monkeypatch
    )
    virtual_clock.advance(SCOPE_RECOVERY_SILENCE_SECONDS + 1)
    sim.cycle(stopped=True)
    await sim.deliver_reply(radio)
    await session.reconcile()
    assert session._recovery_at == virtual_clock()
    assert session.health(civ_flowing=True).hidden is None
    sim.commands.clear()

    await session.set_demand(ScopeDemand(0 if release else 1, 0))
    await session.flush_pending_restore()
    await sim.flow_for(radio, virtual_clock, SCOPE_RECOVERY_FRAME_WAIT_SECONDS + 1)
    await session.reconcile()

    assert not session.enabled
    assert session._recovery_at is session._recovery_deadline is None
    sim.stopped = False
    await sim.flow_for(radio, virtual_clock, 1)
    await session.reconcile()
    assert not session.enabled
    assert b"\x10\x01" not in sim.commands
    assert b"\x11\x01" not in sim.commands
