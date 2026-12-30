"""Which receiver a key-down uses with Split off and on: Core against the simulator.

The IC-7610 rows of the split / MAIN-SUB scenarios (MOR-6368). The transmit
side is a setting of the simulator, written here as a literal with its source
and never read from ``RadioProfile``. A pass shows that Core matches the stated
simulator setting, not what the real radio transmits on. Both ends are read
against that literal: the receiver the simulator keyed, and the TX target
Core reports (its own ``1C 03`` read, labelled by its ``0F`` split readback).
Every row cites the manual page that states its transmit side. No sound is
checked here.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any

import pytest

from _helpers import observe_selected_receiver
from _perf_helpers import fast_connect
from rigplane.core.acquisition_scheduler import (
    AcquisitionPriority,
    AcquisitionScheduler,
    AcquisitionStatus,
    civ_transport_budget_hz,
)
from rigplane.core.state_pipeline_contracts import Observation
from rigplane.core.state_store import FieldSnapshot
from rigplane.core.tx_target import KnownTxTarget
from rigplane.exceptions import CommandError
from rigplane.profiles import resolve_radio_profile
from rigplane.radio import IcomRadio
from rigplane.testing.timing import await_until
from rigplane.types import bcd_encode
from rigplane.web.radio_poller import CommandQueue, RadioPoller
from rigplane_testkit.icom import MockIcomRadio
from rigplane_testkit.sim.serve import build_lan_personality
from rigplane_testkit.transmit_side import TransmitRule, VfoRecord

pytestmark = pytest.mark.timeout(60)

_WAIT_S = 3.0
_SPLIT_SET_ON = (0x0F, 0x01)
_SPLIT = "global.tx_state.split"
_TX_TARGET = "global.tx_state.tx_target"


@dataclass(frozen=True)
class Row:
    name: str
    model: str
    rule: TransmitRule  # the simulator setting under test
    split: bool
    tuned: tuple[VfoRecord, ...]  # what Core sets, MAIN then SUB
    keyed: VfoRecord  # expected; a literal, not derived from ``rule``
    citation: str  # manual page that states the transmit side


_MAIN = VfoRecord("MAIN", 14_200_000, "USB")
_SUB = VfoRecord("SUB", 7_100_000, "LSB")
_MAIN_UNLESS_SPLIT = TransmitRule(split_off="MAIN", split_on="SUB")

ROWS = [
    Row(
        name="ic7610-split-off",
        model="IC-7610",
        rule=_MAIN_UNLESS_SPLIT,
        split=False,
        tuned=(_MAIN, _SUB),
        keyed=_MAIN,
        citation="Icom IC-7610 Basic Manual, p.3-2",
    ),
    Row(
        name="ic7610-split-on",
        model="IC-7610",
        rule=_MAIN_UNLESS_SPLIT,
        split=True,
        tuned=(_MAIN, _SUB),
        keyed=_SUB,
        citation="Icom IC-7610 Basic Manual, p.4-9",
    ),
]
SPLIT_ROWS = [row for row in ROWS if row.split]


def _ids(rows: list[Row]) -> list[str]:
    return [f"{row.name} [{row.citation}]" for row in rows]


@asynccontextmanager
async def _simulator(row: Row, **options: Any) -> AsyncIterator[MockIcomRadio]:
    sim = build_lan_personality(
        resolve_radio_profile(model=row.model),
        stateful_ptt=True,
        main_sub_selectors=True,
        transmit_rule=row.rule,
        **options,
    )
    await sim.start()
    try:
        yield sim
    finally:
        await sim.stop()


@asynccontextmanager
async def _core(
    row: Row, sim: MockIcomRadio
) -> AsyncIterator[tuple[IcomRadio, RadioPoller]]:
    radio = IcomRadio(
        host="127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        timeout=5.0,
        model=row.model,
    )
    with fast_connect():
        await radio.connect()
    try:
        observe_selected_receiver(radio, 0)
        # The web server's startup wiring, reduced to what one read needs:
        # the scheduler on the radio credits the answers, and the poller,
        # never started, owns the drain that sends it (``_read_fresh``).
        acquisition = radio.profile.state_acquisition
        assert acquisition is not None
        radio._acquisition_scheduler = AcquisitionScheduler(  # noqa: SLF001
            profile=acquisition, transport_budget_hz=civ_transport_budget_hz(radio)
        )
        yield radio, RadioPoller(radio, CommandQueue(), state_store=radio.state_store)
    finally:
        await radio.disconnect()


async def _tune(radio: IcomRadio, want: VfoRecord) -> None:
    receiver = 1 if want.receiver == "SUB" else 0
    await radio.set_freq(want.frequency_hz, receiver=receiver)
    await radio.set_mode(want.mode, receiver=receiver)


async def _holds(sim: MockIcomRadio, *want: VfoRecord) -> None:
    """The simulator's own values, not Core's state, reach *want*."""
    await await_until(
        lambda: all(sim.vfo(record.receiver) == record for record in want),
        timeout=_WAIT_S,
        description=f"the simulator to hold {want}",
    )


async def _key(sim: MockIcomRadio, radio: IcomRadio) -> None:
    """One key-down and release; exactly one new key-down is recorded."""
    before = len(sim.key_downs)
    await radio.set_ptt(True)
    await await_until(lambda: sim.ptt_on, timeout=_WAIT_S, description="key-down")
    await radio.set_ptt(False)
    await await_until(lambda: not sim.ptt_on, timeout=_WAIT_S, description="release")
    assert len(sim.key_downs) == before + 1


def _assert_keyed(sim: MockIcomRadio, row: Row) -> None:
    assert sim.key_downs[-1] == row.keyed, "keyed the wrong receiver"


async def _read_fresh(
    radio: IcomRadio, poller: RadioPoller, path: str
) -> FieldSnapshot:
    """Core's own read of *path* from the radio, observed after this call."""
    seen: list[Observation] = []

    def note(observation: Observation) -> None:
        # An echo of our own write is not a reading of the radio.
        if str(observation.path) == path and observation.source.source != "write_echo":
            seen.append(observation)

    unsubscribe = radio.state_store.subscribe_observations(note)
    try:
        queued = radio._acquisition_scheduler.ensure_fresh(  # noqa: SLF001
            (path,),
            max_age=1e-9,
            priority=AcquisitionPriority.USER,
            reason="split transmit test",
            require_fresh_dispatch=True,
        )
        assert queued.status is AcquisitionStatus.QUEUED, queued.message
        await poller._send_scheduler_requests()  # noqa: SLF001
        await await_until(
            lambda: seen[-1] if seen else None,
            timeout=_WAIT_S,
            description=f"a fresh {path} in Core",
        )
        return radio.state_store.field(path)
    finally:
        unsubscribe()


async def _read_tx_target(radio: IcomRadio, poller: RadioPoller) -> KnownTxTarget:
    """The TX target Core reports after reading the radio now.

    A fresh ``0F`` split readback goes first: the profile's
    ``tx_receiver_rule`` labels the transceiver-wide ``1C 03`` reply by it.
    """
    await _read_fresh(radio, poller, _SPLIT)
    field = await _read_fresh(radio, poller, _TX_TARGET)
    assert isinstance(field.value, KnownTxTarget), f"Core reports {field.value!r}"
    return field.value


def _assert_tx_target(target: KnownTxTarget, row: Row) -> None:
    assert (target.receiver, target.frequency_hz) == (
        row.keyed.receiver,
        row.keyed.frequency_hz,
    ), f"Core reports the wrong TX target: {target!r}"


async def _prepare(sim: MockIcomRadio, radio: IcomRadio, row: Row) -> None:
    for want in row.tuned:
        await _tune(radio, want)
    await _holds(sim, *row.tuned)
    await radio.set_split(row.split)


@pytest.mark.parametrize("row", ROWS, ids=_ids(ROWS))
async def test_key_down_uses_the_stated_side(row: Row) -> None:
    """Scenarios 2 and 3: key, release, reconnect, key again.

    Core's TX target names the stated side and frequency before each
    key-down, the first time after the split write and again after the
    reconnect; the simulator keys that same side.
    """
    async with _simulator(row) as sim:
        async with _core(row, sim) as (radio, poller):
            await _prepare(sim, radio, row)
            assert sim.split_on is row.split
            _assert_tx_target(await _read_tx_target(radio, poller), row)
            await _key(sim, radio)
            _assert_keyed(sim, row)
        async with _core(row, sim) as (radio, poller):
            assert len(sim.key_downs) == 1, "re-keyed by the reconnect"
            assert not sim.ptt_on
            _assert_tx_target(await _read_tx_target(radio, poller), row)
            await _key(sim, radio)
            _assert_keyed(sim, row)
        # Neither tuning nor the selection moved.
        await _holds(sim, *row.tuned)
        assert sim.selected_receiver == "MAIN"


@pytest.mark.parametrize("row", SPLIT_ROWS, ids=_ids(SPLIT_ROWS))
async def test_control_simulator_keys_the_wrong_side(row: Row) -> None:
    wrong = replace(row, rule=replace(row.rule, split_on=row.rule.split_off))
    async with _simulator(wrong) as sim, _core(row, sim) as (radio, _poller):
        await _prepare(sim, radio, row)
        await _key(sim, radio)
        with pytest.raises(AssertionError, match="keyed the wrong receiver"):
            _assert_keyed(sim, row)


@pytest.mark.parametrize("row", SPLIT_ROWS, ids=_ids(SPLIT_ROWS))
async def test_control_split_confirmed_but_ignored(row: Row) -> None:
    async with (
        _simulator(row, ignored_civ_commands=[_SPLIT_SET_ON]) as sim,
        _core(row, sim) as (radio, poller),
    ):
        await _prepare(sim, radio, row)  # Core sees the ACK
        assert sim.ignored_count == 1
        await _key(sim, radio)
        with pytest.raises(AssertionError, match="keyed the wrong receiver"):
            _assert_keyed(sim, row)
        # Core's own split readback says OFF: it reports MAIN as well.
        with pytest.raises(AssertionError, match="wrong TX target"):
            _assert_tx_target(await _read_tx_target(radio, poller), row)


@pytest.mark.parametrize(
    "lied_about",
    ["split", "tx_frequency"],
    ids=["split-readback-says-off", "tx-frequency-answers-the-other-side"],
)
@pytest.mark.parametrize("row", SPLIT_ROWS, ids=_ids(SPLIT_ROWS))
async def test_control_core_reports_the_other_side(
    row: Row, lied_about: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The simulator keys the stated side while its readbacks name the other
    one: the simulator-side check passes and the Core-side check fails."""
    other = next(
        record for record in row.tuned if record.receiver != row.keyed.receiver
    )
    (cmd, payload), data = {
        "split": ((0x0F, b""), b"\x00"),
        "tx_frequency": ((0x1C, b"\x03"), b"\x03" + bcd_encode(other.frequency_hz)),
    }[lied_about]
    async with _simulator(row) as sim, _core(row, sim) as (radio, poller):
        await _prepare(sim, radio, row)
        native = sim._dispatch_civ_native  # noqa: SLF001

        def lying(received: int, request: bytes, source: int) -> bytes | None:
            if (received, request) == (cmd, payload):
                return sim._civ_frame(source, sim._radio_addr, cmd, data=data)  # noqa: SLF001
            return native(received, request, source)

        monkeypatch.setattr(sim, "_dispatch_civ_native", lying)
        await _key(sim, radio)
        _assert_keyed(sim, row)
        with pytest.raises(AssertionError, match="wrong TX target"):
            _assert_tx_target(await _read_tx_target(radio, poller), row)


@pytest.mark.parametrize("row", SPLIT_ROWS, ids=_ids(SPLIT_ROWS))
async def test_control_split_refused(row: Row) -> None:
    async with _simulator(row) as sim, _core(row, sim) as (radio, _poller):
        sim.refused_civ_commands.add(_SPLIT_SET_ON)
        with pytest.raises(CommandError, match="rejected split"):
            await _prepare(sim, radio, row)
        assert sim.refused_count == 1
        assert not sim.split_on


async def _select(sim: MockIcomRadio, radio: IcomRadio, receiver: str) -> None:
    await radio.select_receiver(receiver)
    await await_until(
        lambda: sim.selected_receiver == receiver,
        timeout=_WAIT_S,
        description=f"{receiver} selected",
    )


async def test_tuning_one_receiver_leaves_the_other() -> None:
    """Scenario 1, tuning part: read back from the simulator's own values."""
    row = ROWS[0]
    async with _simulator(row) as sim, _core(row, sim) as (radio, _poller):
        sub_before = sim.vfo("SUB")
        await _tune(radio, _MAIN)
        await _holds(sim, _MAIN, sub_before)
        await _tune(radio, _SUB)
        await _holds(sim, _MAIN, _SUB)
        for receiver, record in enumerate((_MAIN, _SUB)):
            assert await radio.get_freq(receiver) == record.frequency_hz
            assert (await radio.get_mode(receiver))[0] == record.mode
        await _select(sim, radio, "SUB")
        await _holds(sim, _MAIN, _SUB)
        # Tuned again while selected: still SUB, still not MAIN.
        retuned = VfoRecord("SUB", 7_030_000, "CW")
        await _tune(radio, retuned)
        await _holds(sim, _MAIN, retuned)
        await _select(sim, radio, "MAIN")
        await _holds(sim, _MAIN, retuned)


async def test_control_tuning_confirmed_but_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ACK without a change fails the read-back of either receiver."""
    row = ROWS[0]
    async with _simulator(row) as sim, _core(row, sim) as (radio, _poller):
        native = sim._dispatch_civ_native  # noqa: SLF001

        # ``ignored_civ_commands`` cannot tell a 25 write from its read-back:
        # both carry the same selector byte.
        def ignore_writes(cmd: int, payload: bytes, source: int) -> bytes | None:
            if cmd == 0x05 or (cmd == 0x25 and len(payload) > 1):
                return sim._civ_ack(source, sim._radio_addr)  # noqa: SLF001
            return native(cmd, payload, source)

        monkeypatch.setattr(sim, "_dispatch_civ_native", ignore_writes)
        before = (sim.vfo("MAIN"), sim.vfo("SUB"))
        with pytest.raises(CommandError, match="contradicts"):
            await _tune(radio, _SUB)
        # Core reads nothing back here: only the simulator's values show it.
        await radio.set_freq(_MAIN.frequency_hz)
        with pytest.raises(AssertionError, match="the simulator to hold"):
            await _holds(sim, _MAIN)
        assert (sim.vfo("MAIN"), sim.vfo("SUB")) == before


def _wire(sim: MockIcomRadio, cmd: int, payload: bytes) -> bytes:
    reply = sim._dispatch_civ(cmd, payload, 0xE0)  # noqa: SLF001
    assert reply is not None
    return reply[4:-1]


def test_fixed_main_sub_selectors_ignore_the_selection() -> None:
    sim = MockIcomRadio(dual_receiver=True, main_sub_selectors=True)
    main, sub = 14_200_000, 7_100_000
    for select in (b"\xd0", b"\xd1"):
        assert _wire(sim, 0x07, select) == b"\xfb"
        main, sub = main + 1_000, sub + 1_000
        assert _wire(sim, 0x25, b"\x00" + bcd_encode(main)) == b"\xfb"
        assert _wire(sim, 0x25, b"\x01" + bcd_encode(sub)) == b"\xfb"
        assert _wire(sim, 0x26, b"\x01\x03\x00\x02") == b"\xfb"
        assert _wire(sim, 0x25, b"\x00") == b"\x25\x00" + bcd_encode(main)
        assert _wire(sim, 0x26, b"\x01") == b"\x26\x01\x03\x00\x02"
        assert sim.vfo("MAIN") == VfoRecord("MAIN", main, "USB")
        assert sim.vfo("SUB") == VfoRecord("SUB", sub, "CW")


def test_transmit_frequency_read_follows_split() -> None:
    sim = MockIcomRadio(
        dual_receiver=True, stateful_ptt=True, transmit_rule=_MAIN_UNLESS_SPLIT
    )
    for split, side in ((b"\x00", "MAIN"), (b"\x01", "SUB")):
        assert _wire(sim, 0x0F, split) == b"\xfb"
        assert _wire(sim, 0x1C, b"\x03") == b"\x1c\x03" + bcd_encode(
            sim.vfo(side).frequency_hz
        )


def test_without_a_rule_nothing_is_recorded() -> None:
    sim = MockIcomRadio(stateful_ptt=True)
    assert _wire(sim, 0x1C, b"\x00\x01") == b"\xfb"
    assert sim.key_downs == []
    assert _wire(sim, 0x1C, b"\x03") == b"\xfa"


@pytest.mark.parametrize(
    "options",
    [
        {"main_sub_selectors": True},
        {"transmit_rule": _MAIN_UNLESS_SPLIT, "dual_receiver": True},
        {"transmit_rule": _MAIN_UNLESS_SPLIT, "stateful_ptt": True},
    ],
    ids=["selectors-single-receiver", "rule-without-ptt", "rule-without-sub"],
)
def test_an_option_the_radio_lacks_is_refused(options: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        MockIcomRadio(**options)
