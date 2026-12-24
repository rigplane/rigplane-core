"""MOR-6307: RIT/XIT follow the selected side on a radio with a clarifier per side.

The profile declares the per-side clarifier with ``{receiver}`` in its ``CF``
templates (FTX-1 CAT manual 2508-C: P1 0 = MAIN side, 1 = SUB side). A profile
with a fixed form keeps one shared clarifier.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.backends.yaesu_cat.transport import CatTimeoutError
from rigplane.core.acquisition_scheduler import resolve_available_when
from rigplane.core.state_acquisition_policy import UnavailableReason
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import StateStore
from rigplane.core.tx_target import KnownTxTarget, UnknownTxTarget
from rigplane.profiles.rig_loader import load_rig
from rigplane.rigctld.contract import RigctldCommand, RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.testing.timing import await_until
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.sim.adapters.yaesu_cat import YaesuCatSerialFake
from test_web_server import _http_get
from test_web_split_writes import _request

_ROOT = Path(__file__).resolve().parents[1]
_FTX1_RIG = _ROOT / "rigs" / "ftx1.toml"
_FTX1_SIM = _ROOT / "rigplane_testkit" / "sim" / "profiles" / "ftx1.toml"

_RIT_ON = FieldPath.global_("tx_state", "rit_on")
_RIT_TX = FieldPath.global_("tx_state", "rit_tx")
_RIT_FREQ = FieldPath.global_("operator_controls", "rit_freq")
_ACTIVE = FieldPath.global_("slow_state", "active")
_SPLIT = FieldPath.global_("tx_state", "split")
_TX_TARGET = FieldPath.global_("tx_state", "tx_target")


class _ClarifierWire:
    """``CF``/``VS`` answers of a radio with a clarifier on each side."""

    def __init__(self, selected: int = 0) -> None:
        self.selected = selected
        self.setting = {0: "00000", 1: "00000"}
        self.offset = {0: "+0000", 1: "+0000"}
        self.sent: list[str] = []

    async def query(self, command: str, *args: Any, **kwargs: Any) -> str:
        self.sent.append(command)
        if command == "VS;":
            return f"VS{self.selected}"
        return self.clarifier(command) or ""

    async def write(self, command: str, *args: Any, **kwargs: Any) -> None:
        self.sent.append(command)
        self.clarifier(command)

    def clarifier(self, command: str) -> str | None:
        """Answer a CF read, or store a CF set and answer nothing."""
        assert command.startswith("CF") and command[3] == "0", command
        side, body = int(command[2]), command[5:-1]
        table = self.setting if command[4] == "0" else self.offset
        if not body:
            return command[:-1] + table[side]
        table[side] = body
        return None

    @property
    def clarifier_lines(self) -> list[str]:
        return [line for line in self.sent if line.startswith("CF")]


def _radio(wire: _ClarifierWire, rig_path: Path = _FTX1_RIG) -> YaesuCatRadio:
    radio = YaesuCatRadio("/dev/null", profile=load_rig(rig_path))
    radio._transport._connected = True  # noqa: SLF001
    radio._transport.query = AsyncMock(side_effect=wire.query)  # noqa: SLF001
    radio._transport.write = AsyncMock(side_effect=wire.write)  # noqa: SLF001
    return radio


@pytest.mark.parametrize("side", [0, 1])
async def test_reads_and_writes_address_the_selected_side(side: int) -> None:
    wire = _ClarifierWire(selected=side)
    other = 1 - side
    wire.setting[side] = "01000"  # XIT on
    wire.offset[side] = "-0250"
    wire.offset[other] = "+0700"
    radio = _radio(wire)

    assert await radio.get_rit_status() is False
    assert await radio.get_rit_tx_status() is True
    assert await radio.get_rit_frequency() == -250
    await radio.set_rit_status(True)
    await radio.set_rit_frequency(600)

    assert wire.setting == {side: "11000", other: "00000"}
    assert wire.offset == {side: "+0600", other: "+0700"}
    assert {line[2] for line in wire.clarifier_lines} == {str(side)}


async def test_a_toggle_writes_the_side_it_read() -> None:
    """The selection moves between the read and the write: the XIT bit of one
    side must not be copied onto the other."""
    wire = _ClarifierWire(selected=1)
    wire.setting = {0: "01000", 1: "00000"}
    radio = _radio(wire)
    answer = wire.clarifier

    def move_after_the_read(command: str) -> str | None:
        reply = answer(command)
        wire.selected = 0
        return reply

    wire.clarifier = move_after_the_read  # type: ignore[method-assign]
    await radio.set_rit_status(True)
    assert wire.setting == {0: "01000", 1: "10000"}


async def test_an_unanswered_selection_writes_nothing() -> None:
    wire = _ClarifierWire()
    radio = _radio(wire)
    radio._transport.query = AsyncMock(  # noqa: SLF001
        side_effect=CatTimeoutError("VS;")
    )
    with pytest.raises(CatTimeoutError):
        await radio.set_rit_frequency(100)
    assert wire.sent == []


async def test_a_shared_clarifier_keeps_its_one_form(tmp_path: Path) -> None:
    """Without ``{receiver}`` the wire is as before: no selection read."""
    shared = tmp_path / "shared.toml"
    text = _FTX1_RIG.read_text(encoding="utf-8")
    assert '"CF{receiver}00;"' in text
    catalog = "_ctcss_tables_v1.toml"
    shutil.copy(_FTX1_RIG.with_name(catalog), tmp_path / catalog)
    shared.write_text(text.replace("CF{receiver}0", "CF00"), encoding="utf-8")
    wire = _ClarifierWire(selected=1)
    radio = _radio(wire, shared)

    assert await radio.get_rit_frequency() == 0
    await radio.set_rit_status(True)
    await radio.set_rit_frequency(-40)
    assert wire.sent == [
        "CF001;",
        "CF000;",
        "CF00010000;",
        "CF001-0040;",
    ]


def _rigctl(long_cmd: str, *args: str) -> RigctldCommand:
    return RigctldCommand(
        short_cmd="", long_cmd=long_cmd, args=args, is_set=long_cmd.startswith("set")
    )


@pytest.mark.parametrize("side", [0, 1])
async def test_rigctld_rit_and_xit_act_on_the_selected_side(side: int) -> None:
    """The rigctld RIT/XIT handlers read and write the side selected on the
    radio: its offset and its own flag."""
    wire = _ClarifierWire(selected=side)
    wire.offset[side] = "+0123"
    radio = _radio(wire)
    handler = RigctldHandler(radio, RigctldConfig(), state_store=StateStore())
    assert (await handler.execute(_rigctl("get_rit"))).values == ["123"]
    assert (await handler.execute(_rigctl("set_rit", "300"))).ok
    assert wire.offset[side] == "+0300" and wire.setting[side] == "10000"
    assert (await handler.execute(_rigctl("set_xit", "-50"))).ok
    assert wire.offset[side] == "-0050" and wire.setting[side] == "11000"
    assert wire.offset[1 - side] == "+0000" and wire.setting[1 - side] == "00000"


# ---------------------------------------------------------------------------
# XIT in split
# ---------------------------------------------------------------------------


def _store(**values: Any) -> StateStore:
    paths = {"active": _ACTIVE, "split": _SPLIT, "tx_target": _TX_TARGET}
    store = StateStore()
    for name, value in values.items():
        store.apply(
            Observation(
                path=paths[name],
                value=value,
                source=SourceMetadata(source="poll_response", provider="test"),
                timestamp_monotonic=1.0,
            )
        )
    return store


def _transmits_on(receiver: Any) -> KnownTxTarget:
    return KnownTxTarget(receiver=receiver, slot=None, frequency_hz=14_074_000)


@pytest.mark.parametrize(
    ("facts", "available"),
    [
        (dict(active="MAIN", split=False, tx_target=_transmits_on("MAIN")), True),
        (dict(active="SUB", split=True, tx_target=_transmits_on("SUB")), True),
        (dict(active="MAIN", split=True, tx_target=_transmits_on("SUB")), False),
        (dict(active="SUB", split=True, tx_target=_transmits_on("MAIN")), False),
        # Outside split the clause does not count.
        (dict(active="SUB", split=False, tx_target=_transmits_on("MAIN")), True),
        # An unknown transmitting side, selection or split: XIT as before.
        (
            dict(active="SUB", split=True, tx_target=UnknownTxTarget("not-observed")),
            True,
        ),
        (dict(active="SUB", split=True), True),
        (dict(split=True, tx_target=_transmits_on("MAIN")), True),
        (dict(active="SUB", tx_target=_transmits_on("MAIN")), True),
        ({}, True),
    ],
)
def test_xit_exists_only_where_it_moves_the_transmitter(
    facts: dict[str, Any], available: bool
) -> None:
    acquisition = load_rig(_FTX1_RIG).to_profile().state_acquisition
    assert acquisition is not None

    reasons: dict[FieldPath, UnavailableReason] = {}
    resolved = resolve_available_when(
        acquisition, _store(**facts).snapshot(), unavailable_reasons=reasons
    )
    assert resolved[_RIT_TX] is available
    assert reasons == (
        {} if available else {_RIT_TX: UnavailableReason(code="xitOnTransmittingSide")}
    )
    assert _RIT_ON not in resolved and _RIT_FREQ not in resolved


async def test_web_state_follows_the_selection_and_greys_xit_in_split(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real backend and web server on the CAT simulator, with ``CF`` and
    ``FT`` answered by this test: SUB transmits, split is on."""
    clarifiers = _ClarifierWire()
    clarifiers.setting = {0: "10000", 1: "01000"}
    clarifiers.offset = {0: "+0100", 1: "-0200"}
    radio = YaesuCatRadio("/dev/fixture", profile=load_rig(_FTX1_RIG))
    fake = YaesuCatSerialFake.from_profile(_ROOT, _FTX1_SIM, rig_path=_FTX1_RIG)
    handle = fake.model.handle_with_outcome
    _, accepted = handle("ST1;")

    def answer(line: str) -> Any:
        if line == "FT;":
            return "FT1;", accepted
        if line.startswith("CF"):
            reply = clarifiers.clarifier(line)
            return (None if reply is None else f"{reply};"), accepted
        return handle(line)

    monkeypatch.setattr(fake.model, "handle_with_outcome", answer)

    async def open_port(*args: Any, **kwargs: Any) -> Any:
        return await fake.open_serial_connection()

    monkeypatch.setattr(
        "rigplane.backends.yaesu_cat.transport.open_serial_port", open_port
    )
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))

    def published(path: FieldPath) -> Any:
        try:
            return web.command_state_store.snapshot().field(path).value
        except KeyError:
            return None

    async def state() -> dict[str, Any]:
        status, _, body = await _http_get("127.0.0.1", web.port, "/api/v1/state")
        assert status == 200
        return json.loads(body)

    try:
        await radio.connect()
        await web.start()
        await await_until(
            lambda: (
                published(_ACTIVE) == "MAIN"
                and published(_SPLIT) is True
                and published(_TX_TARGET) is not None
                and published(_RIT_FREQ) == 100
                and published(_RIT_TX) is None
            ),
            timeout=20,
        )
        document = await state()
        assert document["ritOn"] is True and document["ritTx"] is None
        xit = document["fieldStatus"]["ritTx"]
        assert xit["availability"] == "unavailable"
        assert xit["unavailableReason"]["code"] == "xitOnTransmittingSide"
        assert document["fieldStatus"]["ritOn"]["availability"] == "available"

        status, result = await _request(web, "http", "select_vfo", {"vfo": "SUB"})
        assert status == 200 and result["ok"] is True
        await await_until(
            lambda: published(_RIT_FREQ) == -200 and published(_RIT_TX) is True,
            timeout=20,
        )
        document = await state()
        assert document["ritOn"] is False and document["ritTx"] is True

        status, result = await _request(web, "http", "set_rit_frequency", {"freq": 40})
        assert status == 200 and result["ok"] is True
        await await_until(lambda: clarifiers.offset[1] == "+0040", timeout=20)
        assert clarifiers.offset[0] == "+0100"
    finally:
        await web.stop()
        await radio.disconnect()
