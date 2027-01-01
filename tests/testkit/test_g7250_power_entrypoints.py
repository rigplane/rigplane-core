"""MOR-4352 fix round 1: the changed seats through their real entrypoints.
Local Codex review round 1 (PR rigplane/rigplane-core#4549) found the
whole-watt write quantum wired into the web seat only:

* rigctld ``L RFPOWER`` wrote the quantized raw byte (the executor's
  ``resolve_power_level_target`` call) but still recorded the unquantized
  ``round(value * 255)`` as the pending readback, so a same-session
  ``l RFPOWER`` answered the stale normalized level for the pending
  window instead of the admitted whole-watt readback;
* the synchronous SDK wrapper forwarded ``power_max_watts`` without the
  native unit, making the resolver guess a watts-native radio;
* neither the TCI nor the rigctld seat had an entrypoint regression
  pinning the wire byte.

The regressions here drive the REAL listeners — the TCI WebSocket
adapter server and the rigctld TCP server — over the loaded typed G7250
profile, with only the serial hardware faked: the whole-watt register
model of ``testkit/test_g7250_session_wire.py`` (a write of raw ``r``
stores ``floor(r * 100 / 255)`` watts; a read answers
``floor(W * 255 / 100)``).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from rigplane.backends.factory import create_radio
from rigplane.cli import _build_backend_config, _build_parser
from rigplane.commands import _level_bcd_decode, parse_civ_frame
from rigplane.testing.timing import await_until
from rigplane_testkit.icom import MockIcomRadio, _level_bcd_encode

from testkit.test_g7250_session_wire import (
    _ANSWER_WINDOW_S,
    _DEVICE,
    _G7250QuantizedPowerFake,
    _lan_session,
    _mount,
)


async def _g7250_radio(
    monkeypatch: pytest.MonkeyPatch, fake: _G7250QuantizedPowerFake
) -> Any:
    """The real CLI-built G7250 session over the quantizing serial fake."""
    opens: list[tuple[str, int]] = []
    _mount(monkeypatch, fake, opens)
    radio = create_radio(
        await _build_backend_config(
            _build_parser().parse_args(
                ["--model", "G7250", "--serial-port", _DEVICE, "status"]
            )
        )
    )
    radio._civ_get_timeout = _ANSWER_WINDOW_S
    radio._enumerate_serial_ports_fn = lambda: []  # no OS port enumeration
    await asyncio.wait_for(radio.connect(), 30)
    return radio


def _rf_power_set_payloads(fake: _G7250QuantizedPowerFake) -> list[bytes]:
    """The BCD payloads of every ``14 0A`` SET frame the fake received."""
    return [
        frame.data
        for frame in fake.commands
        if frame.command == 0x14 and frame.sub == 0x0A and frame.data
    ]


# ---------------------------------------------------------------------------
# TCI: drive over the real WebSocket entrypoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tci_drive_write_quantizes_the_wire_byte(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``drive:0,11;`` writes raw 29 (11 W), never the rounded raw 28.

    The old conversion wrote ``round(0.11 * 255) = 28``, which the radio's
    whole-watt register stores as 10 W. The quantizing encoder writes the
    smallest raw whose stored watt is the target (ceil(11 * 255 / 100) =
    29), the radio stores 11 W, and its own readback for 11 W is raw 28 —
    the admitted level the write path reports.
    """
    from rigplane.core.state_store import StateStore
    from rigplane.tci_adapter.server import TciAdapterServer
    from rigplane.ws import WS_OP_TEXT
    from test_tci_server_sockets import RawClient

    fake = _G7250QuantizedPowerFake()
    radio = await _g7250_radio(monkeypatch, fake)
    server = TciAdapterServer(
        radio=radio,
        state_store=StateStore(),
        host="127.0.0.1",
        port=0,
    )
    await server.start()
    client = await RawClient.connect(server.bound_port)
    try:
        await client.read_until_ready()
        await client.send_text("drive:0,11;")

        line: str | None = None
        async with asyncio.timeout(5.0):
            while line is None:
                opcode, payload = await client.next_frame()
                if opcode != WS_OP_TEXT:
                    continue  # watchdog pings are not commands
                text = payload.decode()
                if text.startswith("drive:"):
                    line = text
        assert line == "drive:0,11;"

        # The wire SET carries raw 29, BCD-encoded: the smallest raw whose
        # stored watt (floor(29 * 100 / 255) = 11 W) is the target. The raw
        # the percentage rounds to (28) would store 10 W.
        assert _level_bcd_encode(29) in _rf_power_set_payloads(fake)
        assert fake.power_watts == 11

        # The final reported readback: the radio's own answer for the
        # stored 11 W is the admitted raw 28 (floor(11 * 255 / 100)).
        assert await radio.get_rf_power() == 28
    finally:
        await client.close()
        await server.stop()
        await radio.disconnect()


# ---------------------------------------------------------------------------
# rigctld: \set_level RFPOWER over the real TCP entrypoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rigctld_set_level_rfpower_reports_the_admitted_readback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``L RFPOWER 0`` writes raw 13; a same-session ``l RFPOWER`` answers
    the admitted 12/255 immediately, not ``round(0 * 255) = 0.000000``.

    The quantum clamps the bottom of the domain up to the 5 W menu floor
    (raw band minimum 12), written as the smallest raw that floor reads
    back as (13); the radio's own answer for 5 W is raw 12, so the pending
    readback and the real answer agree instead of contradicting each
    other for the pending window.
    """
    from rigplane.rigctld.contract import RigctldConfig
    from rigplane.rigctld.server import RigctldServer

    fake = _G7250QuantizedPowerFake()
    radio = await _g7250_radio(monkeypatch, fake)
    server = RigctldServer(
        radio,
        RigctldConfig(
            host="127.0.0.1",
            port=0,
            cache_ttl=0.0,  # always fresh -> deterministic reads
        ),
    )
    await server.start()
    assert server._server is not None  # noqa: SLF001
    host, port = server._server.sockets[0].getsockname()[:2]  # noqa: SLF001
    reader, writer = await asyncio.open_connection(str(host), int(port))

    async def _cmd(line: str) -> str:
        writer.write((line + "\n").encode("ascii"))
        await writer.drain()
        data = await asyncio.wait_for(reader.readline(), 5.0)
        return data.decode("ascii").rstrip("\n")

    try:
        # The bottom of the domain: wire raw 13, the register stores 5 W.
        assert await _cmd("L RFPOWER 0") == "RPRT 0"
        assert _level_bcd_encode(13) in _rf_power_set_payloads(fake)
        assert fake.power_watts == 5

        # Same session, immediately: the pending overlay must carry the
        # ADMITTED readback (12/255) the write resolved to.
        assert await _cmd("l RFPOWER") == f"{12 / 255:.6f}"
        # The radio's own answer agrees: the overlay reconciles with the
        # real readback instead of overriding it for the pending window.
        assert await radio.get_rf_power() == 12

        # One mid value: 0.5 targets the 50 W step, written as the smallest
        # raw storing 50 W (128), read back floor(50 * 255 / 100) = 127.
        assert await _cmd("L RFPOWER 0.5") == "RPRT 0"
        assert _level_bcd_encode(128) in _rf_power_set_payloads(fake)
        assert fake.power_watts == 50
        assert await _cmd("l RFPOWER") == f"{127 / 255:.6f}"
    finally:
        writer.close()
        await writer.wait_closed()
        await server.stop()
        await radio.disconnect()


# ---------------------------------------------------------------------------
# MOR-6506: the LAN scale through the real entrypoints
# ---------------------------------------------------------------------------


class _G7250LanPowerSim(MockIcomRadio):
    """SYNTHETIC LAN RF-power register (MOR-6506), not a bench reply.

    The 2026-12-31 bench facts: over LAN the radio stores
    ``watts = floor(5 + raw * 95 / 255)`` — raw 0 stores 5 W. A LAN read
    returns the last value written over LAN; the first LAN read of a
    session answers the true LAN-scale power (the smallest LAN raw storing
    the standing watts). Every other reply comes from the native handlers
    of the G7250 wfview-mode LAN personality.
    """

    def __init__(self) -> None:
        super().__init__(
            radio_addr=0xA0,
            substream_discovery="ping",
            write_confirmation="echo",
            lan_civ_echo=False,
            ignored_civ_commands={(0x05, None)},
            vfo_ab=True,
            absolute_vfo_selectors=True,
            capture_civ_frames=True,
        )
        self.model_id = b"\xa0"
        # The radio stood at its menu minimum: display 5 W.
        self.power_watts = 5
        self._lan_power_raw: int | None = None

    def _dispatch_civ(self, cmd: int, payload: bytes, from_addr: int) -> bytes | None:
        if cmd == 0x14 and payload[:1] == b"\x0a":
            if len(payload) > 1:
                # SET: store the whole watts the LAN raw admits.
                raw = _level_bcd_decode(bytes(payload[1:]))
                self.power_watts = 5 + raw * 95 // 255
                self._lan_power_raw = raw
                return self._civ_ack(from_addr, self._radio_addr)
            # GET: the last LAN-written value, or the true LAN-scale power.
            raw = self._lan_power_raw
            if raw is None:
                raw = next(
                    r for r in range(256) if 5 + r * 95 // 255 == self.power_watts
                )
            return self._civ_frame(
                from_addr,
                self._radio_addr,
                0x14,
                sub=0x0A,
                data=_level_bcd_encode(raw),
            )
        return super()._dispatch_civ(cmd, payload, from_addr)


def _lan_power_set_payloads(sim: _G7250LanPowerSim) -> list[bytes]:
    """The BCD payloads of every ``14 0A`` SET frame the sim received."""
    sets: list[bytes] = []
    for frame in sim.civ_frames_received:
        parsed = parse_civ_frame(bytes(frame))
        if parsed.command == 0x14 and parsed.sub == 0x0A and bytes(parsed.data) != b"":
            sets.append(bytes(parsed.data))
    return sets


async def _await_lan_power_set(sim: _G7250LanPowerSim, payload: bytes) -> None:
    """Wait until the sim has handled a power SET with this payload.

    A LAN power SET is sent without waiting for an answer, so on a busy host
    the sim may handle it after the call returned (MOR-7051).
    """
    await await_until(
        lambda: payload in _lan_power_set_payloads(sim),
        description=f"the LAN power SET {payload.hex()}",
    )


@pytest.mark.realtime(reason="real LAN simulator and the production web startup")
@pytest.mark.asyncio
async def test_web_lan_5w_ask_sends_lan_raw_0() -> None:
    """Asking 5 W over a LAN connection sends raw 0, not the USB raw 13.

    The HTTP command path resolves the wire byte on the connection's real
    transport map; the served state still reports the profile minimum
    (12/255) — the same watts the USB link publishes for 5 W.
    """
    from rigplane.web.server import WebServer
    from testkit.test_g7250_session_wire import _http_post_json, _http_state
    from test_web_server import _addr

    sim = _G7250LanPowerSim()
    async with _lan_session(sim) as (_radio, web):
        assert isinstance(web, WebServer)  # the harness builds, we start
        await asyncio.wait_for(web.start(), 90)
        sim.clear_captured_civ_frames()

        host, port = _addr(web)
        status, _, body = await _http_post_json(
            host,
            port,
            "/api/v1/commands",
            {
                "name": "set_rf_power",
                "params": {"level": 12 / 255, "level_unit": "normalized"},
            },
        )
        assert status == 200, (status, body)

        # The wire SET carries raw 0, BCD-encoded: the LAN raw storing 5 W.
        await _await_lan_power_set(sim, b"\x00\x00")
        assert sim.power_watts == 5

        state = await _http_state(host, port)
        assert state["powerLevel"] == pytest.approx(12 / 255)


@pytest.mark.realtime(reason="real LAN simulator and the production rigctld server")
@pytest.mark.asyncio
async def test_rigctld_lan_set_level_rfpower_reports_the_admitted_readback() -> None:
    """``L RFPOWER`` over LAN writes the LAN raw and admits the LAN readback.

    ``L RFPOWER 0`` writes raw 0 (the 5 W the radio stores from it); a
    same-session ``l RFPOWER`` answers the admitted 12/255, and the radio's
    own LAN answer agrees. One mid value pins the second wire byte.
    """
    from rigplane.rigctld.contract import RigctldConfig
    from rigplane.rigctld.server import RigctldServer

    sim = _G7250LanPowerSim()
    async with _lan_session(sim) as (radio, _web):
        server = RigctldServer(
            radio,
            RigctldConfig(
                host="127.0.0.1",
                port=0,
                cache_ttl=0.0,  # always fresh -> deterministic reads
            ),
        )
        await server.start()
        assert server._server is not None  # noqa: SLF001
        host, port = server._server.sockets[0].getsockname()[:2]  # noqa: SLF001
        reader, writer = await asyncio.open_connection(str(host), int(port))

        async def _cmd(line: str) -> str:
            writer.write((line + "\n").encode("ascii"))
            await writer.drain()
            data = await asyncio.wait_for(reader.readline(), 5.0)
            return data.decode("ascii").rstrip("\n")

        try:
            # The bottom of the domain: wire raw 0, the register stores 5 W.
            assert await _cmd("L RFPOWER 0") == "RPRT 0"
            await _await_lan_power_set(sim, b"\x00\x00")
            assert sim.power_watts == 5

            # Same session, immediately: the pending overlay must carry the
            # ADMITTED readback (12/255) the public write resolved to.
            assert await _cmd("l RFPOWER") == f"{12 / 255:.6f}"
            # Finding 2: the live LAN answer agrees in public units — 12,
            # the USB number for 5 W, not the LAN wire byte 0.
            assert await radio.get_rf_power() == 12

            # One mid value: 0.5 targets the 50 W step, written as the
            # smallest LAN raw storing 50 W (121), read back as the shared
            # watts currency floor(50 * 255 / 100) = 127.
            assert await _cmd("L RFPOWER 0.5") == "RPRT 0"
            await _await_lan_power_set(sim, _level_bcd_encode(121))
            assert sim.power_watts == 50
            assert await _cmd("l RFPOWER") == f"{127 / 255:.6f}"
            assert await radio.get_rf_power() == 127
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()


@pytest.mark.realtime(reason="real LAN simulator and the production web startup")
@pytest.mark.asyncio
async def test_web_lan_int_13_ask_sends_lan_raw_0() -> None:
    """Finding 1, web seat: a bare-int 5 W ask sends raw 0 over LAN.

    The web command passes the public int 13 through; the CI-V edge
    converts it to the LAN wire byte. The served state still reports the
    profile minimum (12/255) — the same watts USB publishes for 5 W.
    """
    from rigplane.web.server import WebServer
    from testkit.test_g7250_session_wire import _http_post_json, _http_state
    from test_web_server import _addr

    sim = _G7250LanPowerSim()
    async with _lan_session(sim) as (_radio, web):
        assert isinstance(web, WebServer)  # the harness builds, we start
        await asyncio.wait_for(web.start(), 90)
        sim.clear_captured_civ_frames()

        host, port = _addr(web)
        status, _, body = await _http_post_json(
            host,
            port,
            "/api/v1/commands",
            {"name": "set_rf_power", "params": {"level": 13}},
        )
        assert status == 200, (status, body)

        # The wire SET carries raw 0, BCD-encoded: the LAN byte storing 5 W.
        await _await_lan_power_set(sim, b"\x00\x00")
        assert sim.power_watts == 5

        state = await _http_state(host, port)
        assert state["powerLevel"] == pytest.approx(12 / 255)


@pytest.mark.realtime(reason="real LAN simulator, no web stack")
@pytest.mark.asyncio
async def test_sdk_and_sync_executor_int_13_on_lan_sends_raw_0() -> None:
    """Finding 1, SDK and sync seats: the public int converts at the edge."""
    from types import SimpleNamespace

    from rigplane.core.command_service import command_intent_from_request
    from rigplane.runtime.sync import _SyncCommandExecutor
    from test_g7250_power_quantum import _G7250_QUANTUM

    sim = _G7250LanPowerSim()
    async with _lan_session(sim) as (radio, _web):
        # SDK seat: straight through the async radio.
        await radio.set_rf_power(13)
        await _await_lan_power_set(sim, b"\x00\x00")
        assert sim.power_watts == 5
        assert await radio.get_rf_power() == 12

        # Sync seat: the typed-batch executor the sync wrapper runs.
        sim.clear_captured_civ_frames()
        intent = command_intent_from_request(
            "set_rf_power",
            {"value": 13},
            source="public_api",
            power_native_unit="raw_255",
            power_max_watts=100,
            power_write_quantum=_G7250_QUANTUM,
        )
        await _SyncCommandExecutor(SimpleNamespace(_radio=radio)).execute(intent)
        await _await_lan_power_set(sim, b"\x00\x00")
        assert sim.power_watts == 5
        assert await radio.get_rf_power() == 12


@pytest.mark.realtime(reason="real LAN simulator, no web stack")
@pytest.mark.asyncio
async def test_lan_getter_matches_usb_for_every_watt_5_to_100() -> None:
    """Finding 2: the LAN getter answers the USB number for the same watts.

    Each loop writes the public byte for W watts, then reads back: the
    LAN answer must equal the USB readback byte ``floor(W * 255 / 100)``,
    which is what a USB read of the same stored watts answers.
    """
    import math

    sim = _G7250LanPowerSim()
    async with _lan_session(sim) as (radio, _web):
        for watts in range(5, 101):
            await radio.set_rf_power(math.ceil(watts * 255 / 100))
            assert await radio.get_rf_power() == watts * 255 // 100, watts


@pytest.mark.realtime(reason="real LAN simulator and the real TCI server")
@pytest.mark.asyncio
async def test_tci_lan_drive_write_replies_the_admitted_percent() -> None:
    """Finding 3, write reply: ``drive:0,5;`` sets 5 W and answers 5.

    The pre-fix reply ran the LAN wire byte (0) through the USB percent
    map and answered ``drive:0,0;`` for a successful 5 W write.
    """
    from rigplane.core.state_store import StateStore
    from rigplane.tci_adapter.server import TciAdapterServer
    from rigplane.ws import WS_OP_TEXT
    from test_tci_server_sockets import RawClient

    sim = _G7250LanPowerSim()
    async with _lan_session(sim) as (radio, _web):
        server = TciAdapterServer(
            radio=radio,
            state_store=StateStore(),
            host="127.0.0.1",
            port=0,
        )
        await server.start()
        client = await RawClient.connect(server.bound_port)
        try:
            await client.read_until_ready()
            await client.send_text("drive:0,5;")

            line: str | None = None
            async with asyncio.timeout(5.0):
                while line is None:
                    opcode, payload = await client.next_frame()
                    if opcode != WS_OP_TEXT:
                        continue  # watchdog pings are not commands
                    text = payload.decode()
                    if text.startswith("drive:"):
                        line = text
            assert line == "drive:0,5;"

            # The wire SET carries raw 0, BCD-encoded; the radio stores 5 W.
            await _await_lan_power_set(sim, b"\x00\x00")
            assert sim.power_watts == 5
        finally:
            await client.close()
            await server.stop()


@pytest.mark.realtime(reason="real LAN simulator and the real TCI server")
@pytest.mark.asyncio
async def test_tci_lan_drive_read_falls_back_to_the_live_public_number() -> None:
    """Finding 3, live-read fallback: ``drive;`` reads 5, not 0.

    The store starts empty so the read resolves through the live radio;
    the LAN wire byte (0) decodes through the shared scale to the USB
    number 12, which is 5 percent — the pre-fix fallback answered
    0 percent.
    """
    from rigplane.core.state_store import StateStore
    from rigplane.tci_adapter.server import TciAdapterServer
    from rigplane.ws import WS_OP_TEXT
    from test_tci_server_sockets import RawClient

    sim = _G7250LanPowerSim()
    async with _lan_session(sim) as (radio, _web):
        assert await radio.get_rf_power() == 12
        server = TciAdapterServer(
            radio=radio,
            state_store=StateStore(),
            host="127.0.0.1",
            port=0,
        )
        await server.start()
        client = await RawClient.connect(server.bound_port)
        try:
            await client.read_until_ready()
            await client.send_text("drive;")

            line: str | None = None
            async with asyncio.timeout(5.0):
                while line is None:
                    opcode, payload = await client.next_frame()
                    if opcode != WS_OP_TEXT:
                        continue  # watchdog pings are not commands
                    text = payload.decode()
                    if text.startswith("drive:"):
                        line = text
            assert line == "drive:0,5;"
        finally:
            await client.close()
            await server.stop()
