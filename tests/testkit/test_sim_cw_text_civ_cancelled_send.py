"""MOR-3700: a CI-V CW text send a transmit abort ends answers with a refusal.

The CI-V twin of the FTX-1 pending-send cases in
``test_sim_cw_text_entry_points.py``. ``rigplane web``'s production
composition (``ManagedTxComposition``, ``install_managed_tx_composition``,
``_ManagedTxRadioSession``, the server's managed-TX wiring) around the
production ``Ic7300SerialRadio``; only the serial port is faked
(``CivSerialFake``). The fake ACKs the first CI-V 0x17 frame of a two-frame
send and holds the second (recorded silence: heard and echoed, never
answered), so the send is mid-way when a managed force-off arrives over
HTTP. The send's caller (HTTP request or WebSocket command) used to get no
answer at all (the force-off cancelled the request with the fenced work);
it now gets ``command_cancelled``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.cli import _ManagedTxRadioSession
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.rig_loader import load_rig
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import (
    attach_managed_tx_composition,
    prepare_managed_tx_observation_generation,
)

from rigplane_testkit.icom.replay import RecordedAnswerTable, RecordedCivAnswer
from rigplane_testkit.serial import CivSerialFake
from testkit.test_sim_cw_text_civ_long_text import _rigs_dir
from testkit.test_sim_cw_text_entry_points import _OUTCOME, _ended_unsent
from testkit.test_sim_ftx1_send_cw_text import _request

_SEND_CW = 0x17
# Two CI-V frames (30 characters each): the first is ACKed, the second held.
TEXT = "A" * 30 + "B" * 30
ABORTED = "CW text send to IC-7300 was cancelled by a transmit abort"


class _HoldSecondFrame(RecordedAnswerTable):
    """Answer table: ACK the first 0x17 text frame, hold every later one.

    Fake hardware only. The held frame is heard and echoed but its reply is
    recorded silence (``RecordedCivAnswer("silence", None)``), so the send's
    second frame waits for an ACK that does not come. The hold is scoped to
    that one reply: unlike ``CivSerialFake.silence`` it uses no wall-time
    window and leaves every later frame (notably the force-off release)
    answered normally, so teardown completes on a frozen loop clock.
    ``payloads`` records only answered frames.
    """

    def __init__(self, civ_addr: int) -> None:
        super().__init__()
        self.echo = True
        self._civ_addr = civ_addr
        self.payloads: list[bytes] = []
        self.holding = asyncio.Event()
        self.second_arrived = asyncio.Event()

    def lookup(self, frame: bytes) -> RecordedCivAnswer | None:
        parsed = parse_civ_frame(frame)
        if parsed.command != _SEND_CW:
            return None
        if not self.payloads:
            self.payloads.append(bytes(frame[5:-1]))
            self.holding.set()
            return RecordedCivAnswer(
                "reply", build_civ_frame(CONTROLLER_ADDR, self._civ_addr, 0xFB)
            )
        self.second_arrived.set()
        return RecordedCivAnswer(kind="silence", reply=None)


@asynccontextmanager
async def _managed_civ_web(tmp_path: Path) -> AsyncIterator[SimpleNamespace]:
    """The composition order of ``rigplane web`` around an IC-7300."""
    profile = load_rig(_rigs_dir(tmp_path) / "ic7300.toml").to_profile()
    table = _HoldSecondFrame(civ_addr=0x94)
    fake = CivSerialFake(recorded_answers=table)
    link = SerialCivLink(
        device="civ-serial-fake", open_serial_connection=fake.open_serial_connection
    )
    radio = Ic7300SerialRadio(
        device="civ-serial-fake",
        civ_link=link,
        profile=profile,
        _enumerate_serial_ports_fn=lambda: [],
    )
    composition = ManagedTxComposition(radio, config_path=tmp_path / "managed-tx.json")
    install_managed_tx_composition(radio, composition)
    async with _ManagedTxRadioSession(radio, composition, None):
        server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
        prepare_managed_tx_observation_generation(server)
        await composition.bind_state_store(server.command_state_store)
        attach_managed_tx_composition(server, composition)
        await server.start()
        try:
            yield SimpleNamespace(port=server.port, table=table, fake=fake)
        finally:
            await server.stop()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("entry", ["http", "commands", "websocket"])
async def test_force_off_mid_send_answers_command_cancelled(
    tmp_path: Path, entry: str, virtual_clock: VirtualClock
) -> None:
    async with _managed_civ_web(tmp_path) as s:
        sending = asyncio.create_task(_OUTCOME[entry](s.port, TEXT))
        await await_until(
            s.table.holding.is_set,
            timeout=5,
            description="first CW frame to reach the fake",
        )
        # The second frame goes out and waits for its ACK: the fake holds
        # that one reply (heard and echoed, never answered), so the send
        # is mid-way while every later frame stays answerable.
        await await_until(
            s.table.second_arrived.is_set,
            timeout=5,
            description="second CW frame to be held by the fake",
        )
        assert not sending.done()
        status, body = await _request(
            s.port,
            "POST",
            "/api/v1/managed-transmit/command",
            {"operation": "force_off"},
        )
        assert status == 202, body
        expected = _ended_unsent(entry, "force_off", ABORTED)
        await await_until(
            sending.done,
            timeout=15,
            description="cancelled send to answer command_cancelled",
        )
        assert sending.result() == expected
        # Only the first frame was answered; the send never completed.
        assert s.table.payloads == [b"A" * 30]
        assert s.fake.ptt is False
