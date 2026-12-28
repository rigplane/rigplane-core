"""Rigctld mode advertisement and round trips through simulated radio wires."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from serial_stub import SplitIcomTransport
from _helpers import observe_selected_receiver

import pytest

from rigplane.backends.config import SerialBackendConfig
from rigplane.backends.factory import create_radio
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.radio_protocol import Radio, RelativeVfoState
from rigplane.profiles import TransportCapabilityGaps
from rigplane.profiles.rig_loader import RigConfig, discover_rigs
from rigplane.rigctld.contract import (
    RigctldCommand,
    RigctldConfig,
    profile_mode_table,
    selected_mode_data_capable,
)
from rigplane.rigctld.handler import RigctldHandler
from rigplane.rigctld.server import RigctldServer
from rigplane.runtime.radio import IcomRadio
from rigplane.types import Mode
from rigplane_testkit.icom.simulator import MockIcomRadio
from rigplane_testkit.serial import CivSerialFake
from rigplane_testkit.serial.endpoints import TcpEndpoint
from rigplane_testkit.sim.adapters.yaesu_cat import YaesuCatSerialFake
from rigplane_testkit.sim.serve import build_lan_personality
from test_rigctld_wsjtx_split_mk2 import _client, _exchange, _peer
from testkit.test_g7250_session_wire import _G7250BenchFake

ROOT = Path(__file__).resolve().parents[1]
# Hamlib rig.h mode bits, including the unused AMS slot before PKTLSB.
MODE_BITS = (
    "AM",
    "CW",
    "USB",
    "LSB",
    "RTTY",
    "FM",
    "WFM",
    "CWR",
    "RTTYR",
    "AMS",
    "PKTLSB",
    "PKTUSB",
)
EXPECTED_MODES = {
    "AM",
    "CW",
    "USB",
    "LSB",
    "RTTY",
    "FM",
    "CWR",
    "RTTYR",
    "PKTLSB",
    "PKTUSB",
}
_SIM_PROFILES = ROOT / "rigplane_testkit/sim/profiles"
_SKIP_REASONS = {
    "TX-500": "There is no native TX-500 CAT backend or simulated CAT peer",
    "X6100": "There is no native X6100 session backend for the CI-V simulator",
}


@pytest.mark.parametrize("model,combined", [("X6200", True), ("IC-7300", False)])
def test_profile_packet_modes(model: str, combined: bool) -> None:
    rig = discover_rigs(ROOT / "rigs")[model].to_profile()
    table = profile_mode_table(rig)
    assert selected_mode_data_capable(rig) is combined
    assert table["PKTUSB"].native == "USB"
    assert table["PKTLSB"].native == "LSB"
    assert not {"PKTFM", "PKTAM", "PKTRTTY"} & table.keys()


@pytest.mark.asyncio
async def test_x6200_handler_through_civ_peer() -> None:
    # No X6200 is on the bench; the CI-V profile and simulated peer are the evidence.
    transport = SplitIcomTransport()
    radio = IcomRadio("127.0.0.1", model="X6200", timeout=0.5)
    radio._civ_transport = radio._ctrl_transport = transport
    radio._connected = True
    radio._civ_min_interval = 0
    observe_selected_receiver(radio, 0)
    handler = RigctldHandler(radio, RigctldConfig(command_timeout=2))

    async def command(name: str, *args: str):
        return await handler.execute(
            RigctldCommand(
                short_cmd="", long_cmd=name, args=args, is_set=name == "set_mode"
            )
        )

    try:
        for name, expected_data in (
            ("PKTUSB", 1),
            ("USB", 0),
            ("PKTLSB", 1),
            ("LSB", 0),
        ):
            assert (await command("set_mode", name, "2400")).ok
            assert transport.slots["A"][2:] == (2, expected_data)
            assert (await command("get_mode")).values == [name, "2400"]
        assert (await command("set_mode", "PKTUSB", "0")).ok
        assert transport.slots["A"][2:] == (2, 1)
        for name, width in (
            ("PKTFM", "2400"),
            ("PKTAM", "2400"),
            ("PKTRTTY", "2400"),
            ("PKTUSB", "bad"),
            ("WFM", "2400"),
        ):
            assert not (await command("set_mode", name, width)).ok
        send_tracked = transport.send_tracked

        async def acknowledge_without_applying(packet, **kwargs):
            previous = transport.slots["A"]
            await send_tracked(packet, **kwargs)
            if (
                transport.requests[-1][0] == 0x26
                and len(transport.requests[-1][2]) == 4
            ):
                transport.slots["A"] = previous

        transport.send_tracked = acknowledge_without_applying
        assert not (await command("set_mode", "LSB", "2400")).ok
        transport.send_tracked = send_tracked
        transport.reject_mode = True
        assert not (await command("set_mode", "USB", "2400")).ok
    finally:
        await radio._civ_runtime.stop_pump()
        radio._connected = False


@pytest.mark.asyncio
@pytest.mark.realtime(reason="Uses a loopback rigctld socket")
@pytest.mark.parametrize("model", ["X6200", "IC-7300"])
async def test_mode_only_write_preserves_verified_filter(model: str) -> None:
    # X6200 writes the selected mode through the combined command; IC-7300 stays on
    # the old per-field path. Both must keep the explicitly set filter.
    async with _peer(model) as (_, transport, _, reader, writer):
        assert await _exchange(writer, reader, b"M USB 2400\n") == b"RPRT 0\n"
        assert transport.slots["A"][2] == 2
        request_count = len(transport.requests)
        assert await _exchange(writer, reader, b"M CW 0\n") == b"RPRT 0\n"
        assert all(
            command != 0x04 for command, _, _ in transport.requests[request_count:]
        )
        assert transport.slots["A"][2] == 2
        assert await _exchange(writer, reader, b"m\n", lines=2) == b"CW\n2400\n"


def _profile_cases():
    for model, rig in discover_rigs(ROOT / "rigs").items():
        reason = _SKIP_REASONS.get(model)
        yield (
            pytest.param(rig, id=model, marks=pytest.mark.skip(reason=reason))
            if reason
            else pytest.param(rig, id=model)
        )


async def _start_lan(
    stack: AsyncExitStack, rig: RigConfig
) -> tuple[MockIcomRadio, IcomRadio]:
    profile = rig.to_profile()
    sim = build_lan_personality(profile, enable_audio=True, capture_civ_frames=True)
    stack.push_async_callback(sim.stop)
    await sim.start()
    return sim, IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        profile=profile,
    )


@asynccontextmanager
async def _simulated_radio(rig: RigConfig) -> AsyncIterator[Radio]:
    async with AsyncExitStack() as stack:
        if rig.model in {"G7250", "IC-7300", "X6200"}:
            if rig.model == "IC-7300":
                fake = CivSerialFake.from_profile(ROOT)
            elif rig.model == "G7250":
                fake = _G7250BenchFake()
            else:
                # Unverified token used by the existing X6200 serial simulator test.
                fake = CivSerialFake(model=rig.model, model_id=b"\x00\x01")
            endpoint = TcpEndpoint(fake)
            stack.push_async_callback(endpoint.stop)
            await endpoint.start()
            radio = create_radio(
                SerialBackendConfig(device=endpoint.device_url, model=rig.model)
            )
        elif rig.has_lan and rig.protocol_type == "civ":
            _, radio = await _start_lan(stack, rig)
        else:
            model = rig.model.lower().replace("-", "")
            rig_path = ROOT / "rigs" / f"{model}.toml"
            cat_fake = YaesuCatSerialFake.from_profile(
                ROOT,
                _SIM_PROFILES / f"{model}.toml",
                rig_path=rig_path,
            )
            endpoint = TcpEndpoint(cat_fake)
            stack.push_async_callback(endpoint.stop)
            await endpoint.start()
            radio = YaesuCatRadio(endpoint.device_url, profile=rig)
        stack.push_async_callback(radio.disconnect)
        await radio.connect()
        assert radio.connected
        yield radio


@pytest.mark.asyncio
@pytest.mark.realtime(
    reason="Uses loopback sockets for rigctld and the simulated CAT/CI-V wires"
)
@pytest.mark.parametrize("rig", _profile_cases())
async def test_advertised_modes_round_trip(rig: RigConfig) -> None:
    model = rig.model
    expected = {
        # Profiles with a broadcast-FM mode: WFM rides the shared rigctld
        # mode table, so it is advertised and round-trips like any other mode
        # (FTX-1 code 0, MOR-5170).
        "IC-705": EXPECTED_MODES | {"WFM"},
        "FTX-1": EXPECTED_MODES | {"WFM"},
        "G7250": {"USB", "LSB", "CW", "AM", "FM", "PKTUSB", "PKTLSB"},
        "X6200": {"USB", "LSB", "CW", "CWR", "AM", "FM", "RTTY", "PKTUSB", "PKTLSB"},
    }.get(model, EXPECTED_MODES)
    async with _simulated_radio(rig) as radio:
        config = RigctldConfig(host="127.0.0.1", port=0, cache_ttl=0, command_timeout=2)
        server = RigctldServer(radio, config, allow_not_ready=True)
        await server.start()
        try:
            async with _client(server) as (reader, writer):
                dump = await _exchange(writer, reader, b"\\dump_state\n", lines=27)
                rows = dump.splitlines()
                assert rows[-1] == b"done"
                mask = int(rows[3].split()[2], 16)
                assert int(rows[5].split()[2], 16) == mask
                assert all(int(rows[i].split()[0], 16) == mask for i in (7, 9, 10, 11))
                modes = [
                    name for bit, name in enumerate(MODE_BITS) if mask & (1 << bit)
                ]
                assert mask >> len(MODE_BITS) == 0
                assert set(modes) == expected
                # The mask order ends with PKTUSB on packet-capable profiles.
                for mode in modes + (
                    ["RTTY"] if {"PKTUSB", "RTTY"} <= expected else []
                ):
                    reply = await _exchange(writer, reader, f"M {mode} 0\n".encode())
                    assert reply == b"RPRT 0\n", (model, mode, reply)
                    reply = await _exchange(writer, reader, b"m\n", lines=2)
                    assert reply.splitlines()[0] == mode.encode(), (model, mode, reply)
                for mode in {"WFM", "PKTRTTY"} - expected:
                    reply = await _exchange(writer, reader, f"M {mode} 0\n".encode())
                    assert reply == b"RPRT -1\n", (model, mode, reply)
                if model in {"X6200", "IC-7300"}:
                    # No X6200 is on the bench: this CI-V behavior is based on
                    # the documented profile and the simulator, not hardware.
                    for mode in ("PKTUSB", "USB", "PKTLSB", "LSB"):
                        assert (
                            await _exchange(writer, reader, f"M {mode} 2400\n".encode())
                            == b"RPRT 0\n"
                        )
                        assert (
                            await _exchange(writer, reader, b"m\n", lines=2)
                            == f"{mode}\n2400\n".encode()
                        )
                    assert (
                        await _exchange(writer, reader, b"M PKTUSB 0\n") == b"RPRT 0\n"
                    )
                    assert (
                        await _exchange(writer, reader, b"m\n", lines=2)
                        == b"PKTUSB\n2400\n"
                    )
                    for request in (
                        b"M PKTFM 2400\n",
                        b"M PKTAM 2400\n",
                        b"M PKTRTTY 2400\n",
                        b"M PKTUSB bad\n",
                    ):
                        assert await _exchange(writer, reader, request) == b"RPRT -1\n"
        finally:
            await server.stop()


@pytest.mark.asyncio
@pytest.mark.realtime(reason="Uses loopback sockets for rigctld and the LAN simulator")
async def test_g7250_over_lan_sets_packet_modes_as_plain_sideband() -> None:
    """Its profile withholds DATA over LAN; WSJT-X still reads what it set."""
    rig = discover_rigs(ROOT / "rigs")["G7250"]
    async with AsyncExitStack() as stack:
        sim, radio = await _start_lan(stack, rig)
        stack.push_async_callback(radio.disconnect)
        await radio.connect()
        config = RigctldConfig(
            host="127.0.0.1",
            port=0,
            cache_ttl=0,
            command_timeout=2,
            wsjtx_compat=True,
            wsjtx_data_mode=1,
        )
        server = RigctldServer(radio, config, allow_not_ready=True)
        stack.push_async_callback(server.stop)
        await server.start()

        def mode_writes() -> list[tuple[int, int]]:
            bodies = [frame[4:-1] for frame in sim.civ_frames_received]
            assert not [b for b in bodies if b[:2] == b"\x1a\x06" and len(b) > 2]
            assert not [b for b in bodies if b[:2] == b"\x1a\x05" and len(b) > 4]
            # The DATA byte of 26 xx is as good a DATA command as 1A 06.
            return [(b[2], b[3]) for b in bodies if b[0] == 0x26 and len(b) > 2]

        async with _client(server) as (reader, writer):

            async def read_mode() -> bytes:
                reply = await _exchange(writer, reader, b"m\n", lines=2)
                return reply.splitlines()[0]

            dump = await _exchange(writer, reader, b"\\dump_state\n", lines=27)
            mask = int(dump.splitlines()[3].split()[2], 16)
            offered = {n for bit, n in enumerate(MODE_BITS) if mask & (1 << bit)}
            assert offered == {"USB", "LSB", "CW", "AM", "FM", "PKTUSB", "PKTLSB"}
            sequence = ("PKTLSB", "PKTUSB", "USB", "PKTUSB", "CW", "USB", "LSB")
            for mode in sequence:
                reply = await _exchange(writer, reader, f"M {mode} 0\n".encode())
                assert reply == b"RPRT 0\n", (mode, reply)
                # The answer comes from this session's pending read-back
                # overlay (2 s TTL) over the store; a stale answer here is
                # the overlay gone or the store ahead of it — name both.
                assert [await read_mode() for _ in range(3)] == [mode.encode()] * 3, (
                    mode,
                    _mode_state_note(server, radio),
                )
            codes = {"LSB": 0, "USB": 1, "CW": 3}
            # A duplicated or re-ordered SET (a loopback drop answered by the
            # simulator's gap retransmit request) shows as a different list.
            assert mode_writes() == [
                (codes[m.removeprefix("PKT")], 0) for m in sequence
            ], mode_writes()

            # A radio left with DATA on comes out of it with the next mode.
            radio.radio_state.main.data_mode = 1
            assert await _exchange(writer, reader, b"M USB 0\n") == b"RPRT 0\n"
            assert mode_writes()[-1] == (1, 0)

            # A mode changed at the radio is answered as it is.
            assert await _exchange(writer, reader, b"M PKTUSB 0\n") == b"RPRT 0\n"
            await radio.set_mode("LSB")
            await _await_mode(
                read_mode, b"LSB", diagnose=lambda: _mode_state_note(server, radio)
            )
            await _exchange(writer, reader, b"X PKTUSB 2400\n")
            assert {data for _, data in mode_writes()} == {0}


def _mode_state_note(server: RigctldServer, radio: IcomRadio) -> str:
    """What ``m`` reads, when a poll for a radio-side mode change runs out.

    ``m`` after ``M`` answers from this CAT session's pending read-back
    overlay (``CommandService``, a 2 s default TTL) over the canonical
    StateStore; a mode written on the radio object behind the session's
    back shows only once that overlay has expired AND the server's state
    acquisition has re-read the radio (the write itself is dispatched, not
    awaited, and its bare ACK carries no state). This names all three: the
    radio's own mirror, the store, and the live overlays with the seconds
    each has left (MOR-6908).
    """
    handler = server._rig_handler  # noqa: SLF001
    paths = (
        handler._mode_path(0),  # noqa: SLF001
        handler._filter_num_path(0),  # noqa: SLF001
        handler._data_mode_path(0),  # noqa: SLF001
    )
    projection = handler._project_fields(paths)  # noqa: SLF001
    projected = {}
    for path in paths:
        field = projection.value(path)
        projected[str(path)] = None if field is None else field.value
    now = time.monotonic()
    overlays = [
        f"{str(o.path)}={o.value!r} (expires in {o.expires_at_monotonic - now:.1f}s)"
        for o in handler._command_service.pending_overlays(  # noqa: SLF001
            source="rigctld", session_id=handler._session_id()  # noqa: SLF001
        )
    ]
    mirror = radio.radio_state.main
    return (
        f"radio mirror: mode={mirror.mode} data_mode={mirror.data_mode}; "
        f"projected: {projected}; "
        f"pending overlays: {overlays or 'none'}; "
        f"packet-as-plain memory: {handler._packet_set_as_plain}"  # noqa: SLF001
    )


async def _await_mode(
    read_mode: Callable[[], Awaitable[bytes]],
    expected: bytes,
    *,
    diagnose: Callable[[], str] | None = None,
) -> None:
    """Poll ``read_mode`` until it answers ``expected``; name the state if not."""
    answered: list[bytes] = []
    try:
        async with asyncio.timeout(5):
            while True:
                answer = await read_mode()
                if answer == expected:
                    return
                answered.append(answer)
                await asyncio.sleep(0.05)
    except TimeoutError:
        raise AssertionError(
            f"m never answered {expected!r} in 5 s: {len(answered)} polls, "
            f"last answers {answered[-3:]}"
            + (f"; {diagnose()}" if diagnose is not None else "")
        ) from None


@pytest.mark.asyncio
@pytest.mark.parametrize("withheld", [True, False])
async def test_split_packet_mode_follows_the_link(withheld: bool) -> None:
    """``X PKTUSB`` on a link without DATA: plain on the wire, stable to read."""
    profile = discover_rigs(ROOT / "rigs")["IC-7300"].to_profile()
    if withheld:
        profile = replace(
            profile,
            transport_capability_gaps=TransportCapabilityGaps(
                serial=frozenset({"data_mode"})
            ),
        )
    vfo = {"mode": 0, "data": 0}
    written: list[tuple[int, object]] = []

    async def write(mode: int, *, data: object, **_: object) -> None:
        written.append((mode, data))
        vfo.update(mode=mode, data=int(bool(data)))

    async def read(*, selected: bool) -> RelativeVfoState:
        assert not selected
        return RelativeVfoState(
            14_074_000, Mode(vfo["mode"]).name, filter_num=1, data_mode=vfo["data"]
        )

    radio = Mock(
        spec=["profile", "backend_id", "write_relative_vfo_mode", "read_relative_vfo"],
        profile=profile,
        backend_id="icom_serial",
        write_relative_vfo_mode=write,
        read_relative_vfo=read,
    )
    handler = RigctldHandler(radio, RigctldConfig())
    for name, data in (
        ("PKTUSB", not withheld),
        ("USB", False),
        ("PKTLSB", not withheld),
    ):
        reply = await handler.execute(
            RigctldCommand("X", "set_split_mode", args=(name, "2400"), is_set=True)
        )
        assert reply.error == 0
        assert written.pop() == (Mode[name.removeprefix("PKT")].value, data)
        for _ in range(3):
            answer = await handler.execute(RigctldCommand("x", "get_split_mode"))
            assert answer.values[0] == name


@pytest.mark.asyncio
@pytest.mark.parametrize("withheld", [True, False])
async def test_wsjtx_prewarm_follows_the_link(withheld: bool) -> None:
    """Neither DATA nor its sound source is touched on a link without DATA."""
    profile = discover_rigs(ROOT / "rigs")["IC-7300"].to_profile()
    if withheld:
        profile = replace(
            profile,
            transport_capability_gaps=TransportCapabilityGaps(
                serial=frozenset({"data_mode"})
            ),
        )
    radio = Mock(
        spec=[
            "profile",
            "backend_id",
            "get_mode",
            "get_data_mode",
            "set_data_mode",
            "set_data1_mod_input",
        ],
        profile=profile,
        backend_id="icom_serial",
        get_mode=AsyncMock(return_value=(Mode.USB, 1)),
        get_data_mode=AsyncMock(return_value=False),
        set_data_mode=AsyncMock(),
        set_data1_mod_input=AsyncMock(),
    )
    config = RigctldConfig(wsjtx_data_mode=1, wsjtx_data_mod_input=3)
    await RigctldServer(radio, config)._wsjtx_compat_prewarm()  # noqa: SLF001
    assert radio.set_data_mode.await_count == int(not withheld)
    assert radio.set_data1_mod_input.await_count == int(not withheld)
