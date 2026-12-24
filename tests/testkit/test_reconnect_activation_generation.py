"""One managed-TX activation per reconnect, whose PTT read is current.

MOR-6200 reads PTT inside every provider activation; MOR-6296 begins a provider
generation when the new session is there. The read must not straddle the two: a
reconnect gives one activation, a known PTT and an accepted press, and a press
made during the outage stays there. End to end: real backend, web server, HTTP.
"""

from __future__ import annotations

import asyncio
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
)
from testkit.test_sim_cw_text_usb_recovery import _managed_serial_web
from testkit.test_sim_ftx1_send_cw_text import _request

_COMMAND = "/api/v1/managed-transmit/command"


@dataclass
class _Station:
    port: int
    composition: ManagedTxComposition
    keyed: Callable[[], bool]
    cut: Callable[[], None]
    restore: Callable[[], Any]
    #: Whether the first thing heard in the new session was the PTT read's reply.
    ptt_reply_was_first: Callable[[], bool]


class _PttReplyFirst(MockIcomRadio):
    """After a cut, answers nothing on CI-V until PTT is read."""

    waiting = False
    replies_after_cut = 0

    def _dispatch_civ(self, cmd: int, payload: bytes, from_addr: int) -> bytes | None:
        if self.waiting:
            if (cmd, payload) != (0x1C, b"\x00"):
                return None
            self.waiting = False
            self.replies_after_cut += 1
        return super()._dispatch_civ(cmd, payload, from_addr)


@asynccontextmanager
async def _lan(tmp_path: Path) -> AsyncIterator[_Station]:
    sim = _PttReplyFirst(stateful_ptt=True, unsolicited_civ=False)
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
                    lambda: sim.replies_after_cut == 1,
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
            # The identity gate answers before TX is armed again.
            lambda: False,
        )


class _CuttableWire(_HoldingWire):
    """A serial line that can be pulled out and put back."""

    lines_after_restore: list[bytes]
    _writers: set[asyncio.StreamWriter]

    def __init__(self, device: str) -> None:
        super().__init__(device)
        self.lines_after_restore = []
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
                self.lines_after_restore.append(data)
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
            lambda: s.wire.lines_after_restore[0].startswith(b"TX;"),
        )


@pytest.mark.realtime(reason="real link loss and reconnect timers over real sockets")
@pytest.mark.timeout(150)
@pytest.mark.parametrize(
    ("station", "ptt_reply_first"),
    [(_lan, True), (_serial, False), (_yaesu, True)],
    ids=["lan", "serial", "yaesu"],
)
async def test_reconnect_activates_transmit_once_with_a_current_ptt_read(
    station: Callable[[Path], Any],
    ptt_reply_first: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with station(tmp_path) as s:
        authority = s.composition.authority

        def provider() -> int | None:
            return authority.snapshot_nowait().provider_generation

        async def press() -> tuple[int, dict[str, Any]]:
            return await _request(s.port, "POST", _COMMAND, {"operation": "transmit_on"})

        assert await await_until(
            lambda: provider() is not None, timeout=30.0, description="TX never ready"
        )
        store = s.composition._state_store
        activations: list[int] = []
        publish = s.composition._publish_provider_once

        async def counted(event: Any) -> None:
            activations.append(event.provider_generation)
            await publish(event)

        monkeypatch.setattr(s.composition, "_publish_provider_once", counted)
        generations: list[int] = []
        store.subscribe_provider_generation(generations.append)

        s.cut()
        assert await await_until(
            lambda: provider() is None, timeout=60.0, description="the cut went unseen"
        )
        try:
            status, body = await press()
        except (TimeoutError, json.JSONDecodeError):
            status, body = 0, {}
        assert status != 202, body
        assert activations == []

        restored = s.restore()
        if restored is not None:
            await restored
        assert await await_until(
            lambda: provider() is not None, timeout=60.0, description="TX never came back"
        )
        assert s.ptt_reply_was_first() is ptt_reply_first
        assert s.keyed() is False, "the press made during the outage was carried over"
        status, body = await press()
        assert status == 202, (body, activations, generations)
        assert await await_until(s.keyed, timeout=5.0, description="the press is unheard")
        status, body = await _request(
            s.port, "POST", _COMMAND, {"operation": "force_off"}
        )
        assert status == 202, body
        assert await await_until(
            lambda: not s.keyed(), timeout=5.0, description="the release is unheard"
        )

        def ptt_known_off() -> bool:
            try:
                field = store.snapshot().field(OBSERVED_PTT_PATH)
            except KeyError:
                return False
            return field.value is ObservedPtt.OFF

        assert await await_until(
            ptt_known_off, timeout=10.0, description="PTT stayed unknown"
        )
        current = provider()
        await asyncio.sleep(3.0)
        assert (len(activations), provider()) == (1, current), (
            activations,
            generations,
        )
        assert len(generations) == 2, generations
