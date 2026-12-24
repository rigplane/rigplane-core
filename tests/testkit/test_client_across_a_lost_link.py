"""What a client did while the radio link was down, once the link is back.

End to end over real sockets: backend, web server, HTTP and control socket. The
link is cut, the client acts while reconnect attempts fail, and the link returns.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from rigplane.cli import _ManagedTxRadioSession
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.runtime.radio import IcomRadio
from rigplane.testing.timing import await_until
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import (
    attach_managed_tx_composition,
    prepare_managed_tx_observation_generation,
)
from rigplane_testkit.icom import MockIcomRadio
from testkit.test_sim_cw_text_entry_points import (
    ENABLED,
    _HoldingWire,
    _managed_web,
    _rigs_dir,
    _ws_send_text,
)
from testkit.test_sim_cw_text_usb_recovery import (
    _managed_serial_web,
    _ws_connect_keyed,
)

_COMMAND = "/api/v1/managed-transmit/command"
_OUTAGE_HZ = 7_111_000
_OUTAGE_BCD = b"\x00\x10\x11\x07\x00"
_AFTER_HZ = 7_122_000
_AFTER_BCD = b"\x00\x20\x12\x07\x00"


@dataclass
class _Station:
    port: int
    composition: ManagedTxComposition
    keyed: Callable[[], bool]
    cut: Callable[[], None]
    restore: Callable[[], Any]


@asynccontextmanager
async def _serial(tmp_path: Path) -> AsyncIterator[_Station]:
    async with _managed_serial_web(tmp_path) as s:
        yield _Station(
            s.port,
            s.composition,
            lambda: s.fake.ptt is True,
            s.fake.usb_vanish,
            s.fake.usb_reappear,
        )


class _CuttableWire(_HoldingWire):
    """A serial line that can be pulled out and put back."""

    def __init__(self, device: str) -> None:
        super().__init__(device)
        self._writers: set[asyncio.StreamWriter] = set()

    async def _serve(
        self, radio_reader: asyncio.StreamReader, radio_writer: asyncio.StreamWriter
    ) -> None:
        self._writers.add(radio_writer)
        await super()._serve(radio_reader, radio_writer)

    def cut(self) -> None:
        self._port = self._server.sockets[0].getsockname()[1]
        self._server.close()
        for writer in self._writers:
            writer.transport.abort()
        self._writers.clear()

    async def restore(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self._port)


@asynccontextmanager
async def _yaesu(tmp_path: Path) -> AsyncIterator[_Station]:
    rigs = _rigs_dir(tmp_path, ENABLED, cw_tag=True)
    async with _managed_web(rigs, tmp_path, wire=True, line_type=_CuttableWire) as s:
        yield _Station(
            s.port,
            s.radio._managed_tx_composition,
            lambda: s.sim.ptt is True,
            s.wire.cut,
            s.wire.restore,
        )


async def _http(
    port: int, method: str, path: str, body: dict[str, str], key: str | None = None
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode()
    credential = "" if key is None else f"X-RigPlane-Controller: {key}\r\n"
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(
            f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n{credential}"
            f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n"
            "Connection: close\r\n\r\n".encode()
            + data
        )
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(), 15)
    finally:
        writer.close()
    return int(raw.split(b" ", 2)[1]), json.loads(raw.split(b"\r\n\r\n", 1)[1] or b"{}")


async def _claim(port: int) -> str:
    status, grant = await _http(port, "POST", "/api/v1/controller", {"kind": "browser"})
    assert status == 201, grant
    return str(grant["controller_key"])


@dataclass
class _Channel:
    """A page's control socket, kept alive, and the task that sees it end."""

    writer: asyncio.StreamWriter
    closed: asyncio.Task[None]

    async def set_frequency(self, hz: int) -> None:
        await _ws_send_text(
            self.writer,
            json.dumps(
                {
                    "type": "cmd",
                    "id": f"tune-{hz}",
                    "name": "set_freq",
                    "params": {"freq": hz},
                }
            ),
        )


@asynccontextmanager
async def _control_channel(port: int, key: str) -> AsyncIterator[_Channel]:
    """Upgrade with ``key``; a refused key fails here."""
    reader, writer = await _ws_connect_keyed(
        "127.0.0.1",
        port,
        "/api/v1/ws?controller_role=primary",
        f"rigplane-controller-v1.{key}",
    )

    async def heartbeat() -> None:
        with contextlib.suppress(ConnectionError):
            while True:
                await _ws_send_text(writer, '{"type": "controller_heartbeat"}')
                await asyncio.sleep(1.0)

    async def until_closed() -> None:
        with contextlib.suppress(ConnectionError):
            while await reader.read(4096):
                pass

    tasks = [asyncio.create_task(heartbeat()), asyncio.create_task(until_closed())]
    try:
        yield _Channel(writer, tasks[1])
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        writer.close()


def _provider(composition: ManagedTxComposition) -> int | None:
    return composition.authority.snapshot_nowait().provider_generation


async def _wait_tx(composition: ManagedTxComposition, *, ready: bool) -> None:
    assert await await_until(
        lambda: (_provider(composition) is not None) is ready,
        timeout=60.0,
        description=f"TX never became {'ready' if ready else 'unavailable'}",
    )


async def _another_attempt(composition: ManagedTxComposition) -> None:
    """Wait until a further reconnect attempt has begun; the link stays down."""
    store = composition._state_store
    before = store.provider_generation
    assert await await_until(
        lambda: store.provider_generation > before,
        timeout=20.0,
        description="no further reconnect attempt",
    )
    assert _provider(composition) is None


_REALTIME = pytest.mark.realtime(
    reason="real link loss and reconnect timers over real sockets"
)


@_REALTIME
@pytest.mark.timeout(150)
@pytest.mark.parametrize("station", [_serial, _yaesu])
async def test_key_claimed_between_failed_reconnects_stays_good(
    station: Callable[[Path], Any], tmp_path: Path
) -> None:
    """A client that lost its channel claims a key; the next attempt fails too.

    The key opens the control socket after that attempt, and both outlive the
    attempts that follow and the return of the link.
    """
    async with station(tmp_path) as s:
        await _wait_tx(s.composition, ready=True)
        s.cut()
        await _wait_tx(s.composition, ready=False)
        await _another_attempt(s.composition)
        key = await _claim(s.port)
        await _another_attempt(s.composition)
        async with _control_channel(s.port, key) as channel:
            await _another_attempt(s.composition)
            assert not channel.closed.done(), "a failed attempt ended the key"

            restored = s.restore()
            if restored is not None:
                await restored
            await _wait_tx(s.composition, ready=True)
            status, body = await _http(
                s.port, "POST", _COMMAND, {"operation": "transmit_on"}, key
            )
            assert (status, channel.closed.done()) == (202, False), body
            assert await await_until(
                s.keyed, timeout=5.0, description="the press is unheard"
            )
            status, body = await _http(
                s.port, "POST", _COMMAND, {"operation": "force_off"}, key
            )
            assert status == 202, body
            assert await await_until(
                lambda: not s.keyed(), timeout=5.0, description="still keyed"
            )
            await asyncio.sleep(3.0)
            assert not channel.closed.done(), "the key ended after the return"


@_REALTIME
@pytest.mark.timeout(150)
@pytest.mark.parametrize("station", [_serial, _yaesu])
async def test_press_during_the_outage_is_refused_and_the_next_one_keys(
    station: Callable[[Path], Any], tmp_path: Path
) -> None:
    async with station(tmp_path) as s:
        await _wait_tx(s.composition, ready=True)
        s.cut()
        await _wait_tx(s.composition, ready=False)
        press = {"operation": "transmit_on"}
        status, body = await _http(s.port, "POST", _COMMAND, press)
        assert status == 409, body
        assert body["result"] == "rejected", body
        restored = s.restore()
        if restored is not None:
            await restored
        await _wait_tx(s.composition, ready=True)
        provider = _provider(s.composition)
        await asyncio.sleep(3.0)
        assert s.keyed() is False, "the press made during the outage was carried over"
        assert _provider(s.composition) == provider, "transmit was activated again"
        status, body = await _http(s.port, "POST", _COMMAND, press)
        assert status == 202, body
        assert await await_until(
            s.keyed, timeout=5.0, description="the press is unheard"
        )
        status, body = await _http(s.port, "POST", _COMMAND, {"operation": "force_off"})
        assert status == 202, body
        assert await await_until(
            lambda: not s.keyed(), timeout=5.0, description="still keyed"
        )


@_REALTIME
@pytest.mark.timeout(150)
async def test_frequency_set_during_a_lan_outage_never_reaches_the_radio(
    tmp_path: Path,
) -> None:
    sim = MockIcomRadio(
        stateful_ptt=True, unsolicited_civ=False, capture_civ_frames=True
    )
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model="IC-7610",
        timeout=1.0,
        auto_reconnect=True,
        reconnect_delay=0.5,
    )
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)

    def told(bcd: bytes) -> bool:
        return any(bcd in frame for frame in sim.civ_frames_received)

    try:
        async with _ManagedTxRadioSession(radio, composition, None):
            server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
            prepare_managed_tx_observation_generation(server)
            await composition.bind_state_store(server.command_state_store)
            attach_managed_tx_composition(server, composition)
            await server.start()
            try:
                await _wait_tx(composition, ready=True)
                sim.reboot(at=0.0, down_for=3600.0, busy_for=0.0)
                await _wait_tx(composition, ready=False)
                key = await _claim(server.port)
                async with _control_channel(server.port, key) as channel:
                    await channel.set_frequency(_OUTAGE_HZ)
                    await asyncio.sleep(1.0)
                    sim._down_until = 0.0
                    sim._busy_until = 0.0
                    assert await await_until(
                        lambda: radio.radio_ready,
                        timeout=60.0,
                        description="the link never recovered",
                    )
                # The new session does take a frequency, and only the new one.
                key = await _claim(server.port)
                async with _control_channel(server.port, key) as channel:
                    await channel.set_frequency(_AFTER_HZ)
                    assert await await_until(
                        lambda: told(_AFTER_BCD),
                        timeout=10.0,
                        description="the new session does not tune",
                    )
                assert not told(_OUTAGE_BCD)
            finally:
                await server.stop()
    finally:
        await sim.stop()
