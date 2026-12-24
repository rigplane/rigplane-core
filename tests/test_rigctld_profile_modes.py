"""Rigctld mode advertisement and round trips through simulated radio wires."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from serial_stub import SplitIcomTransport
from _helpers import observe_selected_receiver

import pytest

from rigplane.backends.config import SerialBackendConfig
from rigplane.backends.factory import create_radio
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.radio_protocol import Radio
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
async def test_g7250_over_lan_refuses_packet_modes_and_never_writes_data() -> None:
    """Over LAN its DATA command selects a mode that transmits no sound."""
    rig = discover_rigs(ROOT / "rigs")["G7250"]
    async with AsyncExitStack() as stack:
        sim, radio = await _start_lan(stack, rig)
        stack.push_async_callback(radio.disconnect)
        await radio.connect()
        config = RigctldConfig(host="127.0.0.1", port=0, cache_ttl=0, command_timeout=2)
        server = RigctldServer(radio, config, allow_not_ready=True)
        stack.push_async_callback(server.stop)
        await server.start()
        async with _client(server) as (reader, writer):
            dump = await _exchange(writer, reader, b"\\dump_state\n", lines=27)
            mask = int(dump.splitlines()[3].split()[2], 16)
            offered = {n for bit, n in enumerate(MODE_BITS) if mask & (1 << bit)}
            assert offered == {"USB", "LSB", "CW", "AM", "FM"}
            for mode in ("PKTUSB", "PKTLSB"):
                reply = await _exchange(writer, reader, f"M {mode} 0\n".encode())
                assert reply == b"RPRT -1\n"
            for mode in ("LSB", "USB"):
                reply = await _exchange(writer, reader, f"M {mode} 0\n".encode())
                assert reply == b"RPRT 0\n"
        bodies = [frame[4:-1] for frame in sim.civ_frames_received]
        # The DATA byte of 26 00 is as good a DATA command as 1A 06.
        mode_writes = [b for b in bodies if b[:2] == b"\x26\x00" and len(b) > 2]
        assert [(b[2], b[3]) for b in mode_writes] == [(0x00, 0), (0x01, 0)]
        assert not [b for b in bodies if b[:2] == b"\x1a\x06" and len(b) > 2]
