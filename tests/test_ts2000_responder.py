"""TS-2000 facade: wire contract and shared rigctld execution."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from rigplane.cli import (
    _apply_managed_runtime_defaults,
    _build_parser,
    _cmd_serve,
    _cmd_web,
)
from rigplane.core.radio_state import RadioState
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import StateStore
from rigplane.profiles import resolve_radio_profile
from rigplane.rigctld.contract import RigctldCommand, RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.rigctld.server import RigctldServer
from rigplane.testing.timing import await_until


class Radio:
    connected = radio_ready = control_connected = True

    def __init__(self, model="IC-7610"):
        self.profile = resolve_radio_profile(model=model)
        self.radio_state = RadioState()
        self.radio_state.main.freq = 14_074_000
        self.radio_state.main.mode = "USB"
        self.radio_state.main.filter = 1
        self.radio_state.sub.freq = 7_050_000
        self.radio_state.sub.mode = "CW"
        self.radio_state.sub.filter = 1
        self.state_store = StateStore()
        self.observe_ptt(False)
        self.writes = []
        self.set_ptt = AsyncMock(side_effect=AssertionError("PTT dispatched"))
        self.send_cw = AsyncMock(side_effect=AssertionError("keying dispatched"))
        self.send_raw = AsyncMock(side_effect=AssertionError("raw dispatched"))
        self.set_vfo = AsyncMock(side_effect=AssertionError("VFO switched"))

    def observe_ptt(self, on):
        self.state_store.apply(
            Observation(
                path=FieldPath.global_("tx_state", "ptt"),
                value=on,
                source=SourceMetadata(source="test", provider="tests"),
                timestamp_monotonic=time.monotonic(),
                max_age=60,
                quality=("confirmed",),
            )
        )

    async def set_freq(self, freq, *, receiver=0):
        self.writes.append(("freq", freq, receiver))
        (self.radio_state.sub if receiver else self.radio_state.main).freq = freq

    async def set_mode(self, mode, *, filter_width=None, receiver=0):
        self.writes.append(("mode", mode, receiver))
        (self.radio_state.sub if receiver else self.radio_state.main).mode = mode

    async def get_mode(self, receiver=0):
        state = self.radio_state.sub if receiver else self.radio_state.main
        return state.mode, state.filter

    async def get_data_mode(self):
        return False


@asynccontextmanager
async def running(radio=None, **config):
    server = RigctldServer(
        radio or Radio(),
        RigctldConfig(host="127.0.0.1", port=0, ts2000=True, ts2000_port=0, **config),
    )
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def connect(server, *, cat=True):
    listener = server._ts2000_server if cat else server._server
    return await asyncio.open_connection(*listener.sockets[0].getsockname()[:2])


async def exchange(reader, writer, request, expected):
    writer.write(request)
    await writer.drain()
    assert await asyncio.wait_for(reader.readexactly(len(expected)), 2) == expected


async def close(writer):
    writer.close()
    await writer.wait_closed()


@pytest.mark.asyncio
async def test_logger_trace_and_shared_rigctld_state():
    radio = Radio()
    async with running(radio) as server:
        reader, writer = await connect(server)
        # FR1 is local; IF reports B without selecting a physical receiver.
        await exchange(
            reader,
            writer,
            b"FR1;IF;FR0;AI0;FR;AI;",
            b"IF00007050000    +0000000000031000000;FR0;AI0;",
        )
        await exchange(
            reader,
            writer,
            b"IF;FA;FB;AG0;",
            b"IF00014074000    +0000000000020000000;FA00014074000;FB00007050000;AG0000;",
        )
        await exchange(reader, writer, b"FA00014025000;FA;", b"FA00014025000;")
        await close(writer)
        ham_reader, ham_writer = await connect(server, cat=False)
        await exchange(ham_reader, ham_writer, b"f\n", b"14025000\n")
        await exchange(
            ham_reader, ham_writer, b"F 14026000\nf\n", b"RPRT 0\n14026000\n"
        )
        reader, writer = await connect(server)
        await exchange(reader, writer, b"FA;", b"FA00014026000;")
        assert radio.writes == [("freq", 14_025_000, 0), ("freq", 14_026_000, 0)]
        radio.set_vfo.assert_not_called()
        await close(ham_writer)
        await close(writer)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-7610", "FTX-1", "TX-500"])
async def test_receive_only_allowlist_across_backend_families(model):
    radio = Radio(model)
    async with running(radio, wsjtx_compat=True) as server:
        execute = AsyncMock(wraps=server._rig_handler.execute)
        server._rig_handler.execute = execute
        reader, writer = await connect(server)
        commands = [
            b"TX",
            b"TX0",
            b"TX1",
            b"RX",
            b"KY",
            b"KY CQ",
            b"KS020",
            b"VX1",
            b"EX",
            b"w 1c 00 01",
            b"T 1",
            b"RX0",
        ]
        await exchange(
            reader,
            writer,
            b";".join(commands) + b";AG0;",
            b"?;" * len(commands) + b"AG0000;",
        )
        assert radio.writes == []
        execute.assert_not_called()
        radio.set_ptt.assert_not_called()
        radio.send_cw.assert_not_called()
        radio.send_raw.assert_not_called()
        radio.set_vfo.assert_not_called()
        await close(writer)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,native_cw", [("IC-7300", "CW"), ("FT-991A", "CW-U"), ("TX-500", "CW")]
)
async def test_single_receiver_capability_and_set_roundtrip(model, native_cw):
    radio = Radio(model)
    async with running(radio) as server:
        reader, writer = await connect(server)
        await exchange(
            reader, writer, b"FB;FB00007050000;FR1;IF;MD;MD3;FR;FR0;", b"?;?;?;?;?;FR1;"
        )
        await exchange(
            reader, writer, b"FA00014025000;MD3;FA;MD;", b"FA00014025000;MD3;"
        )
        assert radio.writes == [("freq", 14_025_000, 0), ("mode", native_cw, 0)]
        radio.set_vfo.assert_not_called()
        await close(writer)


@pytest.mark.asyncio
async def test_if_fixed_fields_observed_ptt_and_unavailable_state():
    radio = Radio()
    async with running(radio) as server:
        reader, writer = await connect(server)
        for on in (False, True):
            radio.observe_ptt(on)
            writer.write(b"IF;")
            await writer.drain()
            reply = await asyncio.wait_for(reader.readuntil(b";"), 2)
            assert len(reply) == 38
            assert reply[2:13] == b"00014074000"
            assert reply[13:28] == b"    +0000000000"
            assert reply[28:31] == (b"120" if on else b"020")
            assert reply[31:] == b"000000;"
        radio.state_store.begin_provider_generation()
        await exchange(reader, writer, b"IF;", b"?;")
        radio.radio_state.main.freq = 0
        radio.get_freq = AsyncMock(side_effect=TimeoutError)
        await exchange(reader, writer, b"FA;", b"?;")
        radio.radio_state.sub.freq = 0
        await exchange(reader, writer, b"FB;", b"?;")
        await close(writer)


@pytest.mark.asyncio
async def test_if_ptt_ignores_pending_write_overlay():
    radio = Radio()
    handler = RigctldHandler(radio, RigctldConfig(), state_store=radio.state_store)
    handler._record_pending_overlay(
        FieldPath.global_("tx_state", "ptt"), True, command_id="pending-key"
    )
    response = await handler.execute(RigctldCommand("IF", "get_observed_ptt"))
    assert response.ok
    assert response.values == ["0"]


@pytest.mark.asyncio
async def test_dual_receiver_frequency_and_mode_sets():
    radio = Radio()
    async with running(radio) as server:
        reader, writer = await connect(server)
        await exchange(
            reader,
            writer,
            b"FB00007060000;FR1;MD1;FB;MD;FA;",
            b"FB00007060000;MD1;FA00014074000;",
        )
        assert radio.writes == [("freq", 7_060_000, 1), ("mode", "LSB", 1)]
        radio.set_vfo.assert_not_called()
        await close(writer)


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["eof", "shutdown"])
async def test_inflight_read_is_cancelled_on_disconnect(end):
    radio = Radio()
    radio.radio_state.main.freq = 0
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def blocked_read():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    radio.get_freq = blocked_read
    async with running(radio) as server:
        reader, writer = await connect(server)
        writer.write(b"FA;")
        await writer.drain()
        await asyncio.wait_for(entered.wait(), 2)
        if end == "eof":
            await close(writer)
        else:
            await server.stop()
            assert await asyncio.wait_for(reader.read(), 2) == b""
            await close(writer)
        await asyncio.wait_for(cancelled.wait(), 2)
        await await_until(lambda: server._client_count == 0)
        assert not server._client_tasks
        radio.set_ptt.assert_not_called()


@pytest.mark.asyncio
async def test_fragmentation_invalid_commands_and_connection_local_view():
    async with running() as server:
        reader, writer = await connect(server)
        other_reader, other_writer = await connect(server)
        writer.write(b"F")
        await writer.drain()
        await exchange(
            reader,
            writer,
            b"A;FR1;FR;AI1;AI2;AI;AG0001;IF1;MD0;FR2;FA123;FA00000000000;;FA;",
            b"FA00014074000;FR1;?;?;AI0;?;?;?;?;?;?;?;FA00014074000;",
        )
        await exchange(other_reader, other_writer, b"FR;MD;", b"FR0;MD2;")
        await close(other_writer)
        await close(writer)


@pytest.mark.asyncio
async def test_read_only_and_readiness_guards():
    radio = Radio()
    async with running(radio, read_only=True) as server:
        reader, writer = await connect(server)
        await exchange(reader, writer, b"FA00014025000;MD3;FA;", b"?;?;FA00014074000;")
        assert not radio.writes
        radio.connected = False
        await exchange(reader, writer, b"FA;MD;IF;", b"?;?;?;")
        await close(writer)


@pytest.mark.asyncio
async def test_parallel_probe_churn_eof_rejection_and_shutdown():
    async with running(max_clients=2, max_line_length=32) as server:
        for _ in range(5):
            clients = await asyncio.gather(connect(server), connect(server))
            await await_until(lambda: server._client_count == 2)
            refused_reader, refused_writer = await connect(server)
            assert await asyncio.wait_for(refused_reader.read(), 2) == b""
            await close(refused_writer)
            await asyncio.gather(
                *(exchange(r, w, b"AG0;", b"AG0000;") for r, w in clients)
            )
            for _, writer in clients:
                writer.write(b"FA000")  # partial frame is discarded on EOF
                await close(writer)
            await await_until(lambda: server._client_count == 0)
        reader, writer = await connect(server)
        writer.write(b"X" * 33)
        await writer.drain()
        assert await asyncio.wait_for(reader.read(), 2) == b""
        await close(writer)
        await await_until(lambda: server._client_count == 0)
        reader, writer = await connect(server)
        await exchange(reader, writer, b"FR;", b"FR0;")
        await server.stop()
        assert await asyncio.wait_for(reader.read(), 2) == b""
        assert not server._client_tasks
        assert not server._rate_windows
        await close(writer)


@pytest.mark.asyncio
async def test_bind_failure_closes_earlier_listener():
    occupied = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = occupied.sockets[0].getsockname()[1]
    server = RigctldServer(
        Radio(), RigctldConfig(host="127.0.0.1", port=0, ts2000=True, ts2000_port=port)
    )
    try:
        with pytest.raises(OSError):
            await server.start()
        assert server._server is None
        assert server._ts2000_server is None
        assert not server._client_tasks
    finally:
        await server.stop()
        occupied.close()
        await occupied.wait_closed()


@pytest.mark.parametrize("command", ["serve", "web", "station"])
def test_cli_configuration(command):
    parser = _build_parser()
    args = parser.parse_args([command])
    assert args.ts2000 is False
    assert args.ts2000_port == 4533
    args = parser.parse_args(
        [command, "--ts2000", "--ts2000-port", "14533", "--ingress-host", "::1"]
    )
    assert args.ts2000 is True
    assert args.ts2000_port == 14533
    assert args.ingress_host == "::1"


@pytest.mark.asyncio
async def test_ts2000_only_listener():
    async with running(rigctld_enabled=False) as server:
        assert server._server is None
        reader, writer = await connect(server)
        await exchange(reader, writer, b"FA;", b"FA00014074000;")
        await close(writer)


@pytest.mark.asyncio
async def test_serve_passes_listener_settings(monkeypatch):
    serve = AsyncMock(side_effect=asyncio.CancelledError)
    captured = []

    class Server:
        def __init__(self, radio, config):
            captured.append(config)

        serve_forever = serve

    monkeypatch.setattr("rigplane.rigctld.server.RigctldServer", Server)
    args = _build_parser().parse_args(["serve", "--ts2000", "--ingress-host", "::1"])
    args.serve_host = "0.0.0.0"
    assert await _cmd_serve(Radio(), args) == 0
    assert captured[0].ts2000_host == "::1"
    assert captured[0].ts2000_port == 4533


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["web", "station"])
@pytest.mark.parametrize("host", [None, "::1"])
async def test_web_station_listener_wiring_and_cleanup(monkeypatch, command, host):
    captured = []
    stopped = AsyncMock()

    class CatServer:
        def __init__(self, radio, config, **kwargs):
            captured.append(config)

        start = AsyncMock()
        stop = stopped

    class WebServer:
        def __init__(self, radio, config):
            pass

        async def serve_forever(self, *, on_started=None):
            raise asyncio.CancelledError

    monkeypatch.setattr("rigplane.rigctld.server.RigctldServer", CatServer)
    monkeypatch.setattr("rigplane.web.server.WebServer", WebServer)
    monkeypatch.setattr("rigplane.cli._detect_loopback_hint", lambda: None)
    monkeypatch.setattr("rigplane.web.transport.webrtc.webrtc_available", lambda: False)
    flags = [command, "--ts2000", "--ts2000-port", "14533"]
    if command == "web":
        flags.append("--no-rigctld")
    if host:
        flags.extend(["--ingress-host", host])
    args = _build_parser().parse_args(flags)
    _apply_managed_runtime_defaults(args)
    args.web_bridge = None
    assert await _cmd_web(Radio(), args) == 0
    assert captured[0].ts2000
    assert captured[0].ts2000_host == (host or "127.0.0.1")
    assert captured[0].ts2000_port == 14533
    assert captured[0].rigctld_enabled == (command == "station")
    stopped.assert_awaited_once()


@pytest.mark.asyncio
async def test_web_ts2000_bind_failure_aborts_startup(monkeypatch):
    class WebServer:
        def __init__(self, radio, config):
            pass

        serve_forever = AsyncMock(
            side_effect=AssertionError("web started after bind failure")
        )

    async def fail_bind(self):
        raise OSError("TS-2000 bind failed")

    monkeypatch.setattr("rigplane.web.server.WebServer", WebServer)
    monkeypatch.setattr(RigctldServer, "start", fail_bind)
    monkeypatch.setattr("rigplane.cli._detect_loopback_hint", lambda: None)
    monkeypatch.setattr("rigplane.web.transport.webrtc.webrtc_available", lambda: False)
    args = _build_parser().parse_args(["web", "--no-rigctld", "--ts2000"])
    args.web_bridge = None
    with pytest.raises(OSError, match="TS-2000 bind failed"):
        await _cmd_web(Radio(), args)
    WebServer.serve_forever.assert_not_called()
