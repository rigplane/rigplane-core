"""A client across a lost and returned radio link, on three link types.

LAN, Icom serial and Yaesu serial, end to end: real backend, web server, HTTP
and control socket. The link is cut, the client acts while it is down, and the
link returns.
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
from rigplane.core.tx_observation import OBSERVED_PTT_PATH, ObservedPtt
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


@dataclass
class _Station:
    port: int
    composition: ManagedTxComposition
    keyed: Callable[[], bool]
    cut: Callable[[], None]
    restore: Callable[[], Any]
    #: Whether the radio was told the frequency set during the outage.
    outage_frequency_arrived: Callable[[], bool]


class _PttReplyFirst(MockIcomRadio):
    """After a cut, answers nothing on CI-V until PTT is read."""

    waiting = False

    def _dispatch_civ(self, cmd: int, payload: bytes, from_addr: int) -> bytes | None:
        if self.waiting:
            if (cmd, payload) != (0x1C, b"\x00"):
                return None
            self.waiting = False
        return super()._dispatch_civ(cmd, payload, from_addr)


@asynccontextmanager
async def _lan(tmp_path: Path) -> AsyncIterator[_Station]:
    sim = _PttReplyFirst(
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

    def cut() -> None:
        sim.waiting = True
        sim.reboot(at=0.0, down_for=3600.0, busy_for=0.0)

    def restore() -> None:
        sim._down_until = 0.0
        sim._busy_until = 0.0

    try:
        async with _ManagedTxRadioSession(radio, composition, None):
            server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
            prepare_managed_tx_observation_generation(server)
            await composition.bind_state_store(server.command_state_store)
            attach_managed_tx_composition(server, composition)
            await server.start()
            try:
                yield _Station(
                    server.port,
                    composition,
                    lambda: sim.ptt_on,
                    cut,
                    restore,
                    lambda: any(_OUTAGE_BCD in f for f in sim.civ_frames_received),
                )
            finally:
                await server.stop()
    finally:
        await sim.stop()


@asynccontextmanager
async def _serial(tmp_path: Path) -> AsyncIterator[_Station]:
    async with _managed_serial_web(tmp_path) as s:
        yield _Station(
            s.port,
            s.composition,
            lambda: s.fake.ptt is True,
            s.fake.usb_vanish,
            s.fake.usb_reappear,
            lambda: any(_OUTAGE_BCD in frame.data for frame in s.fake.commands),
        )


class _CuttableWire(_HoldingWire):
    """A serial line that can be pulled out and put back."""

    after_restore: list[bytes]
    _writers: set[asyncio.StreamWriter]

    def __init__(self, device: str) -> None:
        super().__init__(device)
        self.after_restore = []
        self._writers = set()
        self._recording = False

    async def _serve(
        self, radio_reader: asyncio.StreamReader, radio_writer: asyncio.StreamWriter
    ) -> None:
        self._writers.add(radio_writer)
        read = radio_reader.read

        async def recorded(size: int = -1) -> bytes:
            data = await read(size)
            if self._recording and data:
                self.after_restore.append(data)
            return data

        radio_reader.read = recorded  # type: ignore[method-assign]
        await super()._serve(radio_reader, radio_writer)

    def cut(self) -> None:
        self._port = self._server.sockets[0].getsockname()[1]
        self._server.close()
        for writer in self._writers:
            writer.transport.abort()
        self._writers.clear()

    async def restore(self) -> None:
        self._recording = True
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
            lambda: b"FA007111000;" in b"".join(s.wire.after_restore),
        )


async def _http(
    port: int, method: str, path: str, body: dict[str, str], key: str | None = None
) -> tuple[int, dict[str, Any]]:
    """The status and JSON body; ``(0, {})`` when nothing answered in time."""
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
    except TimeoutError:
        return 0, {}
    finally:
        writer.close()
    return int(raw.split(b" ", 2)[1]), json.loads(raw.split(b"\r\n\r\n", 1)[1] or b"{}")


@dataclass
class _Client:
    """A page: its key, its control socket and that socket's end."""

    key: str
    writer: asyncio.StreamWriter
    closed: asyncio.Task[None]


@asynccontextmanager
async def _client(port: int) -> AsyncIterator[_Client]:
    status, grant = await _http(port, "POST", "/api/v1/controller", {"kind": "browser"})
    assert status == 201, grant
    key = grant["controller_key"]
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
        yield _Client(key, writer, tasks[1])
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        writer.close()


def _provider(s: _Station) -> int | None:
    return s.composition.authority.snapshot_nowait().provider_generation


async def _cut(s: _Station) -> None:
    assert await await_until(
        lambda: _provider(s) is not None, timeout=30.0, description="TX never ready"
    )
    s.cut()
    assert await await_until(
        lambda: _provider(s) is None, timeout=60.0, description="the cut went unseen"
    )


async def _restore(s: _Station) -> None:
    restored = s.restore()
    if restored is not None:
        await restored
    assert await await_until(
        lambda: _provider(s) is not None,
        timeout=60.0,
        description="TX never came back",
    )


_LINKS = pytest.mark.parametrize("station", [_lan, _serial, _yaesu])
_REALTIME = pytest.mark.realtime(
    reason="real link loss and reconnect timers over real sockets"
)


@_REALTIME
@pytest.mark.timeout(150)
@_LINKS
async def test_reconnect_activates_transmit_once(
    station: Callable[[Path], Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with station(tmp_path) as s:
        activations: list[int] = []
        publish = s.composition._publish_provider_once

        async def counted(event: Any) -> None:
            activations.append(event.provider_generation)
            await publish(event)

        monkeypatch.setattr(s.composition, "_publish_provider_once", counted)
        await _cut(s)
        before = len(activations)
        status, body = await _http(
            s.port, "POST", _COMMAND, {"operation": "transmit_on"}
        )
        assert status != 202, body
        await _restore(s)
        assert s.keyed() is False, "the press made during the outage was carried over"
        status, body = await _http(
            s.port, "POST", _COMMAND, {"operation": "transmit_on"}
        )
        assert status == 202, (body, activations)
        assert await await_until(
            s.keyed, timeout=5.0, description="the press is unheard"
        )
        status, body = await _http(s.port, "POST", _COMMAND, {"operation": "force_off"})
        assert status == 202, body
        assert await await_until(
            lambda: not s.keyed(), timeout=5.0, description="the release is unheard"
        )
        store = s.composition._state_store

        def ptt_known_off() -> bool:
            try:
                field = store.snapshot().field(OBSERVED_PTT_PATH)
            except KeyError:
                return False
            return field.value is ObservedPtt.OFF

        assert await await_until(
            ptt_known_off, timeout=10.0, description="PTT stayed unknown"
        )
        current = _provider(s)
        await asyncio.sleep(3.0)
        assert (len(activations) - before, _provider(s)) == (1, current), activations


@_REALTIME
@pytest.mark.timeout(150)
@_LINKS
async def test_key_claimed_in_the_outage_works_when_the_link_returns(
    station: Callable[[Path], Any], tmp_path: Path
) -> None:
    async with station(tmp_path) as s:
        await _cut(s)
        async with _client(s.port) as client:
            await asyncio.sleep(3.0)  # reconnect attempts keep failing
            assert not client.closed.done(), "an attempt ended the key"
            await _restore(s)
            status, body = await _http(
                s.port, "POST", _COMMAND, {"operation": "transmit_on"}, client.key
            )
            assert (status, client.closed.done()) == (202, False), body
            assert await await_until(
                s.keyed, timeout=5.0, description="the press is unheard"
            )
            status, body = await _http(
                s.port, "POST", _COMMAND, {"operation": "force_off"}, client.key
            )
            assert status == 202, body
            await asyncio.sleep(3.0)
            assert not client.closed.done(), "the key ended after the return"


@_REALTIME
@pytest.mark.timeout(150)
@_LINKS
async def test_frequency_set_in_the_outage_stays_there(
    station: Callable[[Path], Any], tmp_path: Path
) -> None:
    async with station(tmp_path) as s:
        await _cut(s)
        async with _client(s.port) as client:
            await _ws_send_text(
                client.writer,
                json.dumps(
                    {
                        "type": "cmd",
                        "id": "outage",
                        "name": "set_freq",
                        "params": {"freq": _OUTAGE_HZ},
                    }
                ),
            )
            await asyncio.sleep(1.0)
            await _restore(s)
            await asyncio.sleep(3.0)
            assert not s.outage_frequency_arrived()
