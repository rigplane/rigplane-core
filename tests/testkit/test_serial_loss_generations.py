"""One loss of a serial link voids client keys twice (MOR-6296).

Every provider generation ends the controller sessions of all web clients: one
at the loss, one when the radio is heard again. A client re-claims as soon as
its channel closes, so a generation for each attempt in between would end the
key it was just given, and its upgrade would be refused.

The real serial backend recovers through its resident watchdog against
``CivSerialFake``, with managed TX installed the way the CLI installs it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path

import pytest

from rigplane import RadioConnectionState
from rigplane.backends.ic705 import Ic705SerialRadio
from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.commands.commander import Priority
from rigplane.core.types import CivFrame
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.testing.timing import await_until
from rigplane.web.runtime_helpers import store_has_radio_observation
from rigplane.web.server import WebConfig, WebServer

from rigplane_testkit.serial import CivSerialFake

_DEVICE = "civ-serial-fake"  # synthetic node name; no real path is opened


class _Writer:
    def __init__(self) -> None:
        self.buffer = b""

    def write(self, data: bytes) -> None:
        self.buffer += data

    async def drain(self) -> None:
        return None

    def get_extra_info(self, *_args: object, **_kwargs: object) -> tuple[str, int]:
        return ("127.0.0.1", 1)


async def _open_control_channel(server: WebServer, key: str) -> str:
    """Upgrade with ``key``; ``"open"``, or the refusal code the server sent."""

    async def serve(*_args: object, **_kwargs: object) -> None:
        return None

    server.serve_client_channel = serve  # type: ignore[method-assign]
    writer = _Writer()
    await server._handle_websocket(  # noqa: SLF001
        asyncio.StreamReader(),
        writer,  # type: ignore[arg-type]
        "/api/v1/ws",
        {
            "host": "127.0.0.1:8080",
            "upgrade": "websocket",
            "connection": "Upgrade",
            "sec-websocket-version": "13",
            "sec-websocket-key": "dGhlIHNhbXBsZSBub25jZQ==",
            "sec-websocket-protocol": f"rigplane-controller-v1.{key}",
        },
    )
    head, _, body = writer.buffer.partition(b"\r\n\r\n")
    if head.split(b" ", 2)[1] == b"101":
        return "open"
    return str(json.loads(body)["error"])


async def _poll(radio: Ic7300SerialRadio | Ic705SerialRadio) -> None:
    while True:
        with contextlib.suppress(Exception):
            await radio.send_civ(
                0x03,
                wait_response=False,
                priority=Priority.BACKGROUND,
                wait_dispatch=False,
            )
        await asyncio.sleep(0.02)


@pytest.mark.realtime(
    reason="link-down and recovery budgets are real-clock timeouts on the live watchdog"
)
@pytest.mark.timeout(60)
@pytest.mark.parametrize("model", ["IC-7300", "IC-705"])
@pytest.mark.parametrize("port_gone", [False, True], ids=["silent", "port-gone"])
async def test_one_serial_loss_voids_client_keys_twice(
    model: str, port_gone: bool, tmp_path: Path
) -> None:
    fake = (
        CivSerialFake(model="IC-705", model_id=b"\xa4")
        if model == "IC-705"
        else CivSerialFake(model="IC-7300")
    )
    opens_fail = False

    async def open_port():  # type: ignore[no-untyped-def]
        if opens_fail:
            raise FileNotFoundError(2, "no such port", _DEVICE)
        return await fake.open_serial_connection()

    cls = Ic705SerialRadio if model == "IC-705" else Ic7300SerialRadio
    radio = cls(
        device=_DEVICE,
        civ_link=SerialCivLink(device=_DEVICE, open_serial_connection=open_port),
        _enumerate_serial_ports_fn=lambda: [],
    )
    radio._civ_get_timeout = 0.2
    radio._SERIAL_WATCHDOG_INTERVAL_S = 0.05
    radio._SERIAL_WATCHDOG_RETRY_S = 0.05
    radio._SERIAL_WATCHDOG_RETRY_MAX_S = 0.1
    radio._SERIAL_IDENTITY_REREAD_BACKOFF_S = (0.05, 0.1)
    radio._SERIAL_IDENTITY_REREAD_STEADY_S = 0.1
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    server = WebServer(radio, WebConfig(radio_model=model))
    store = server.command_state_store
    await composition.bind_state_store(store)
    await radio.connect()
    poller = asyncio.create_task(_poll(radio))
    try:
        assert await await_until(
            lambda: radio.last_valid_frame_monotonic is not None,
            timeout=2.0,
            description="the radio never answered",
        )
        generations: list[int] = []
        sessions_with_debt: list[int] = []
        advance = radio._civ_runtime.advance_generation

        def recording(reason: str) -> None:
            # Every attempt and the reopened session start without the PTT
            # reads the ended session still owed (MOR-6189), new generation
            # or not.
            ledger = radio._civ_runtime._ptt_reply_ledger
            ledger.note_dispatch(
                CivFrame(to_addr=0x94, from_addr=0xE0, command=0x1C, sub=0x00)
            )
            assert ledger.owed_count > 0
            advance(reason)
            sessions_with_debt.append(ledger.owed_count)

        radio._civ_runtime.advance_generation = recording  # type: ignore[method-assign]
        keys: list[str] = []

        def reclaim(generation: int) -> None:
            # Each generation closes the client's channel: it claims anew.
            generations.append(generation)
            grant = server._controller.acquire("browser")  # noqa: SLF001
            keys.append(str(grant["controller_key"]))

        store.subscribe_provider_generation(reclaim)
        opens_fail = port_gone
        fake.silence(30.0)
        assert await await_until(
            lambda: (
                bool(keys) and radio.conn_state is not RadioConnectionState.CONNECTED
            ),
            timeout=10.0,
            description="the silent link was never declared down",
        )
        await asyncio.sleep(1.0)  # several watchdog rounds inside the outage
        answers = [await _open_control_channel(server, keys[-1])]
        during = len(generations)
        opens_fail = False
        fake.silence(0.0)
        assert await await_until(
            lambda: radio.connected,
            timeout=15.0,
            description="the link never recovered",
        )
        assert sessions_with_debt and not any(sessions_with_debt)
        # The frames after the one that began the generation belong to it too.
        assert await await_until(
            lambda: store_has_radio_observation(store),
            timeout=5.0,
            description="nothing the recovered radio reports is accepted",
        )
        # The key claimed in the outage ended with it; the next one holds.
        answers.append(await _open_control_channel(server, keys[0]))
        answers.append(await _open_control_channel(server, keys[-1]))
        assert (during, len(generations), answers) == (
            1,
            2,
            ["open", "controller_invalid", "open"],
        )
    finally:
        poller.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await poller
        termination = asyncio.Event()
        termination.set()
        await composition.shutdown(termination)
        await radio.disconnect()
