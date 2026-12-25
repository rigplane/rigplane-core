import pytest
from rigplane_testkit.leaked_radio_guard import fake_connected


@pytest.mark.usefixtures("no_web_scope_grace")
@pytest.mark.realtime(reason="local simulator and real server websocket integration")
@pytest.mark.timeout(30)
async def test_server_simulator_pause_resume_release_counts_scope_writes(monkeypatch):
    import aiohttp
    from rigplane.radio import IcomRadio
    from rigplane.commands import parse_civ_frame
    from rigplane.scope.models import Subscription, View
    from rigplane.testing.timing import await_until
    from rigplane.web.protocol import encode_scope_subscription
    from rigplane.web.server import WebConfig, WebServer
    from rigplane_testkit.icom.scope_control import ScopeControlSimulator
    from test_web_server import _addr

    sim = ScopeControlSimulator(scope_stream=True)
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model="IC-7610",
    )
    await radio.connect()
    writes = []
    send = radio._send_civ_raw

    async def record(payload, **kwargs):
        frame = parse_civ_frame(payload)
        if frame.command == 0x27 and frame.sub in (0x10, 0x11) and frame.data:
            writes.append((frame.sub, frame.data))
        return await send(payload, **kwargs)

    monkeypatch.setattr(radio, "_send_civ_raw", record)
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    await server.start()
    host, port = _addr(server)
    try:
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(f"http://{host}:{port}/api/v1/scope") as ws:

                async def subscribe(fps):
                    await ws.send_str(
                        encode_scope_subscription(
                            Subscription(
                                "radio", 0, View(14_090_000, 14_110_000), 100, fps
                            )
                        )
                    )
                    seen: list[str] = []
                    try:
                        while True:
                            message = await ws.receive(timeout=5)
                            if message.type is aiohttp.WSMsgType.TEXT:
                                assert '"type":"error"' not in message.data
                                if '"granted"' in message.data:
                                    return
                            seen.append(message.type.name)
                    except TimeoutError:
                        # MOR-5523: a grant follows the radio writes its request
                        # needs (one for a pause, ~20 ms on a running loop), and
                        # a lost reply is an explicit error after ~2.5 s. Every
                        # message restarts the 5 s window, so five seconds with
                        # no message at all means the loop itself did not run (a
                        # starved CI host): name what the socket saw.
                        output_on = radio.scope_session().enabled
                        raise AssertionError(
                            f"no granted document for maxFps={fps} within 5 s: "
                            f"{len(seen)} message(s) since the request "
                            f"({', '.join(seen[:4]) or 'none'}); scope output "
                            f"writes sent: {writes}; scope output on the radio: "
                            f"{'on' if output_on else 'off'}"
                        ) from None

                await subscribe(20)
                await await_until(lambda: writes.count((0x11, b"\x01")) == 1)
                initial = list(writes)
                await subscribe(0)
                assert writes == initial + [(0x11, b"\x00")]
                await subscribe(0)
                assert writes == initial + [(0x11, b"\x00")]
                await subscribe(20)
                assert writes == initial + [(0x11, b"\x00"), (0x11, b"\x01")]
                await ws.send_json(
                    {"type": "unsubscribe", "sourceId": "radio", "receiver": 0}
                )
                assert await await_until(lambda: not radio.scope_session().active)
                assert writes.count((0x10, b"\x01")) == 1
                assert writes.count((0x10, b"\x00")) == 1
    finally:
        await server.stop()
        await radio.disconnect()
        await sim.stop()


@pytest.mark.parametrize("transport", ["lan", "serial"])
async def test_real_scope_writer_emits_one_enable_per_transport(transport, monkeypatch):
    from rigplane.radio import IcomRadio
    from rigplane.backends.ic7300 import Ic7300SerialRadio
    from rigplane.commands import parse_civ_frame, build_civ_frame, CONTROLLER_ADDR

    radio = (
        IcomRadio("127.0.0.1", model="IC-7300")
        if transport == "lan"
        else Ic7300SerialRadio(device="/dev/fake-scope", baudrate=115200)
    )
    fake_connected(radio)
    writes = []

    async def send(payload, **kwargs):
        frame = parse_civ_frame(payload)
        if frame.data:
            writes.append((frame.command, frame.sub, frame.data))
            radio._scope_activity_event.set()
        return parse_civ_frame(
            build_civ_frame(CONTROLLER_ADDR, radio._radio_addr, 0xFB)
        )

    async def expect(payload, **kwargs):
        frame = parse_civ_frame(payload)
        return parse_civ_frame(
            build_civ_frame(
                CONTROLLER_ADDR,
                radio._radio_addr,
                frame.command,
                sub=frame.sub,
                data=b"\x00",
            )
        )

    monkeypatch.setattr(radio, "_send_civ_raw", send)
    monkeypatch.setattr(radio, "_check_connected", lambda: None)
    monkeypatch.setattr(radio, "_send_civ_expect", expect)
    await radio.enable_scope(policy="verify")
    import asyncio

    asyncio.get_running_loop().call_soon(radio._scope_activity_event.set)
    await radio.enable_scope(policy="verify")
    assert writes == [(0x27, 0x10, b"\x01"), (0x27, 0x11, b"\x01")]
    await radio.disable_scope()
    await radio.disable_scope()
    assert writes[-2:] == [(0x27, 0x10, b"\x00"), (0x27, 0x11, b"\x00")]


@pytest.mark.parametrize("transport", ["lan", "serial"])
@pytest.mark.parametrize("initial", [(False, False), (True, False), (True, True)])
async def test_last_release_restores_wire_snapshot_once(
    transport, initial, monkeypatch
):
    from rigplane.radio import IcomRadio
    from rigplane.backends.ic7300 import Ic7300SerialRadio
    from rigplane.commands import parse_civ_frame, build_civ_frame, CONTROLLER_ADDR

    radio = (
        IcomRadio("127.0.0.1", model="IC-7300")
        if transport == "lan"
        else Ic7300SerialRadio(device="/dev/fake-scope", baudrate=115200)
    )
    fake_connected(radio)
    observed = {0x10: initial[0], 0x11: initial[1]}
    writes = []

    async def send(payload, **kwargs):
        frame = parse_civ_frame(payload)
        observed[frame.sub] = bool(frame.data[0])
        writes.append((frame.sub, frame.data))
        return parse_civ_frame(
            build_civ_frame(CONTROLLER_ADDR, radio._radio_addr, 0xFB)
        )

    async def expect(payload, **kwargs):
        frame = parse_civ_frame(payload)
        return parse_civ_frame(
            build_civ_frame(
                CONTROLLER_ADDR,
                radio._radio_addr,
                frame.command,
                sub=frame.sub,
                data=bytes([observed[frame.sub]]),
            )
        )

    monkeypatch.setattr(radio, "_send_civ_raw", send)
    monkeypatch.setattr(radio, "_send_civ_expect", expect)
    monkeypatch.setattr(radio, "_check_connected", lambda: None)
    await radio.enable_scope(policy="fast")
    await radio.disable_scope()
    assert (observed[0x10], observed[0x11]) == initial
    restored = list(writes)
    await radio.disable_scope()
    assert writes == restored


async def test_known_tx_defers_sdk_scope_wire_writes(monkeypatch):
    from rigplane.radio import IcomRadio
    from unittest.mock import AsyncMock

    radio = IcomRadio("127.0.0.1", model="IC-7300")
    fake_connected(radio)
    radio._radio_state.ptt = True
    monkeypatch.setattr(radio, "_check_connected", lambda: None)
    send = AsyncMock()
    monkeypatch.setattr(radio, "_send_civ_raw", send)
    await radio.enable_scope(policy="fast")
    send.assert_not_awaited()


async def test_view_capture_does_not_retarget_the_shared_scope_receiver(monkeypatch):
    from rigplane.radio import IcomRadio
    from rigplane.commands import parse_civ_frame, build_civ_frame, CONTROLLER_ADDR

    radio = IcomRadio("127.0.0.1", model="IC-7610")
    controls = radio._scope_controls()
    controls.receiver, controls.mode, controls.span, controls.edge = 0, 0, 2, 1
    monkeypatch.setattr(radio, "_check_connected", lambda: None)

    async def expect(payload, **kwargs):
        assert controls.receiver == 0
        request = parse_civ_frame(payload)
        assert request.data == b"\x01"
        value = 1 if request.sub == 0x16 else 0
        return parse_civ_frame(
            build_civ_frame(
                CONTROLLER_ADDR,
                radio._radio_addr,
                request.command,
                sub=request.sub,
                data=bytes([1, value]),
            )
        )

    monkeypatch.setattr(radio, "_send_civ_expect", expect)
    captured = await radio._read_scope_receiver(1)
    assert (captured.mode, captured.span, captured.edge) == (0, 0, 1)
    assert (controls.receiver, controls.mode, controls.span, controls.edge) == (
        0,
        0,
        2,
        1,
    )


@pytest.mark.parametrize("model", ["IC-705", "IC-7300", "IC-7610"])
@pytest.mark.parametrize("display_first", [False, True])
async def test_user_scope_settings_survive_the_last_release(
    model, display_first, monkeypatch
):
    """MOR-6156: only what the display changed is written back."""
    from rigplane.core.types import ScopeFixedEdge
    from rigplane.radio import IcomRadio
    from rigplane.runtime.scope_session import ScopeSession, ScopeState
    from rigplane.scope.models import ScopeDemand

    radio = IcomRadio("127.0.0.1", model=model)
    observed = {"scope_on": True, "output_on": False, "mode": 1, "span": 2, "edge": 1}
    slot = {}

    async def read(receiver=0):
        return ScopeState(**observed)

    async def write(name, value, receiver):
        (slot if name == "fixed_edge" else observed)[name] = value

    async def read_fixed(range_index, edge):
        return slot.get(
            "fixed_edge", ScopeFixedEdge(range_index, edge, 14_000_000, 14_100_000)
        )

    session = ScopeSession(
        read,
        write,
        read_fixed,
        read_receiver=read,
        spans=radio.profile.scope_span_presets_hz,
        ready=True,
        disable_grace_seconds=0,
    )
    monkeypatch.setattr(radio, "scope_session", lambda: session)
    await session.set_demand(ScopeDemand(1, 1))
    if display_first:
        await session.set_center(14_050_000, radio.profile.scope_span_presets_hz[4], 0)
        await session.set_fixed(ScopeFixedEdge(6, 2, 14_000_000, 14_050_000), 0)
    await radio.set_scope_edge(3)
    await radio.set_scope_fixed_edge(
        edge=2, start_hz=14_200_000, end_hz=14_300_000, range_index=6
    )
    await radio.set_scope_mode(0)
    await session.set_center(14_050_000, radio.profile.scope_span_presets_hz[5], 0)
    await session.set_demand(ScopeDemand(0, 0))
    assert observed == {
        "scope_on": True,
        "output_on": False,
        "mode": 0,
        "span": 2,
        "edge": 3,
    }
    assert slot["fixed_edge"] == ScopeFixedEdge(6, 2, 14_200_000, 14_300_000)
