"""MOR-5731: the real scope websocket survives an ACK-only reboot write."""

from __future__ import annotations

import asyncio

import aiohttp
import pytest

from rigplane.runtime.radio import IcomRadio
from rigplane.scope.models import FollowView, Subscription
from rigplane.testing.timing import await_until
from rigplane.web.protocol import decode_scope_frame_v2, encode_scope_subscription
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.icom import MockIcomRadio

from testkit.ic7610_fakes import _answer_table

_PROFILES = [("IC-705", 0xA4, b"\xa4"), ("IC-7300", 0x94, b"\x94")]


class _RebootScopeRadio(MockIcomRadio):
    def __init__(self, address: int, model_id: bytes) -> None:
        super().__init__(
            radio_addr=address,
            recorded_answers=_answer_table("lan"),
            dual_receiver=True,
            vfo_ab=True,
            single_owner=True,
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
@pytest.mark.timeout(90)
@pytest.mark.parametrize(
    ("model", "address", "model_id"), _PROFILES, ids=[p[0] for p in _PROFILES]
)
async def test_scope_frames_return_after_power_cycle_without_enable(
    model: str, address: int, model_id: bytes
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
    try:
        await radio.connect()
        server = WebServer(
            radio,
            WebConfig(
                host="127.0.0.1",
                port=0,
                discovery=False,
                await_initial_state=True,
                radio_model=model,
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

                async def receive() -> None:
                    nonlocal frames
                    async for message in ws:
                        if message.type is aiohttp.WSMsgType.BINARY:
                            decode_scope_frame_v2(message.data)
                            frames += 1
                        elif message.type is aiohttp.WSMsgType.TEXT:
                            assert '"type":"error"' not in message.data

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
                sim.reboot(at=0, down_for=6, notice=False)
                await await_until(lambda: sim.reboot_count == 1)
                await await_until(lambda: not radio.radio_ready, timeout=20)
                await await_until(lambda: radio.radio_ready, timeout=40)
                await await_until(lambda: sim.ignored_output_writes == 1, timeout=10)
                await await_until(lambda: sim._scope_11 == 1, timeout=25)
                before_recovered_frame = frames
                await await_until(lambda: frames > before_recovered_frame, timeout=10)
                await await_until(
                    lambda: (
                        server.build_public_state()["radioHealth"]["scopeHidden"]
                        is False
                    ),
                    timeout=15,
                )
                health = server.build_public_state()["radioHealth"]
                assert health["scopeHiddenCause"] is None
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
                assert b"\x27\x11" in wire[output_sets[0] + 1 : output_sets[1]]
    finally:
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
