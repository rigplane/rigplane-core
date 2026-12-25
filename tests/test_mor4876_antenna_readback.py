"""MOR-4876: the selected antenna is read back from the radio (CI-V 0x12).

The web antenna panel keeps ANT1/ANT2 and RX ANT disabled while
``global.operator_controls.tx_antenna`` is unknown. The state field is
decoded in ``runtime/_civ_rx.py`` whenever a ``0x12`` frame arrives, but
nothing ever asked the radio, so on a real radio the buttons stayed
disabled.

These tests pin the read side through the production pieces (no MagicMock
radios):

- the real profile loader + resolver/scheduler emit exactly one bare
  ``0x12`` read (no sub-command, no data byte) for
  ``global.operator_controls.tx_antenna`` on IC-7610 and IC-7300MK2, and
  no ``0x12`` read at all on profiles that do not list the path (IC-9700
  declares the command but not the path; IC-7300 declares neither);
- the bare read round-trips through a real ``IcomRadio`` over the mock
  transport and fills ``tx_antenna`` plus the answering connector's
  RX-ANT value in the state store;
- a NAK (``record_read_refusal``) or silence (``record_read_timeout``) on
  that optional read warns at most once and drops the path from the
  startup gate instead of blocking readiness;
- end to end against the simulator: the sweep fills the store at start,
  every ``0x12`` byte on the wire is the bare read, a radio-side change
  (simulator state flipped, no web command) shows up on a later poll, and
  a personality that NAKs the read still starts up with no antenna fact.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from typing import Any, ClassVar

import pytest

from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.core.acquisition_scheduler import (
    AcquisitionQuery,
    AcquisitionScheduler,
    DeclaredCommandDefect,
)
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.transport import IcomCivTransport
from rigplane.profiles import resolve_radio_profile
from rigplane.runtime._state_queries import (
    acquisition_query_resolver_for_profile,
    build_state_queries,
)
from rigplane.runtime.radio import IcomRadio
from rigplane.startup_abort import StartupAbortReason
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.icom import MockIcomRadio
from rigplane_testkit.leaked_radio_guard import fake_connected

_TX_ANTENNA = FieldPath.global_("operator_controls", "tx_antenna")
_RX_ANTENNA_1 = FieldPath.global_("slow_state", "rx_antenna_1")
_RX_ANTENNA_2 = FieldPath.global_("slow_state", "rx_antenna_2")

_BARE_ANTENNA_READ = AcquisitionQuery(0x12, sub=None, data=b"")

# Per-model radio-side state: (selected antenna index, that connector's
# RX-ANT byte) held by the simulator at start, then after the flip, with
# the store values the flip must publish. The IC-7300MK2 has a single
# antenna connector, so it stays on ANT1 and only its RX-ANT byte flips.
_START_STATE = {
    "IC-7610": (1, 1),
    "IC-7300MK2": (0, 1),
}
_EXPECTED_START = {
    "IC-7610": (2, _RX_ANTENNA_2, True),
    "IC-7300MK2": (1, _RX_ANTENNA_1, True),
}
_FLIPPED_STATE = {
    "IC-7610": (0, 1),
    "IC-7300MK2": (0, 0),
}
_EXPECTED_FLIPPED = {
    "IC-7610": (1, _RX_ANTENNA_1, True),
    "IC-7300MK2": (1, _RX_ANTENNA_1, False),
}

_STARTUP_DEADLINE_S = 60.0
_CHANGE_DEADLINE_S = 120.0
_POLL_STEP_S = 0.5

_REALTIME = pytest.mark.realtime(
    reason="real simulator sockets and the production poller"
)


@pytest.mark.parametrize("model", ["IC-7610", "IC-7300MK2"])
def test_declaring_profiles_poll_tx_antenna_with_bare_0x12(model: str) -> None:
    """The sweep asks for the antenna with exactly one bare 0x12 read.

    ``get_antenna`` is declared as a bare ``[0x12]`` tuple, so the
    ``tx_antenna`` → ``get_antenna`` row resolves to a query with no
    sub-command and no data: the side-effect-free read (hamlib
    ``icom_get_ant`` does exactly this). ``12 00`` / ``12 01`` without a
    data byte would SELECT the antenna, so the sweep must never emit one.
    """
    profile = resolve_radio_profile(model=model)
    assert profile.command_map is not None
    assert profile.command_map.has("get_antenna")
    resolver = acquisition_query_resolver_for_profile(profile)
    assert resolver(_TX_ANTENNA) == _BARE_ANTENNA_READ
    queries = build_state_queries(profile)
    assert _BARE_ANTENNA_READ in queries
    assert [query for query in queries if query.command == 0x12] == [_BARE_ANTENNA_READ]


@pytest.mark.parametrize("model", ["IC-9700", "IC-7300"])
def test_profile_without_the_path_sends_no_0x12_read(model: str) -> None:
    """A profile that does not list the path sends no 0x12 read at all.

    The IC-9700 declares the ``get_antenna`` command but (per its own
    notes, fixed per-band antennas) lists no antenna path in
    ``[state_acquisition]``; the IC-7300 declares neither. Either way the
    sweep that ``fetch_initial_state`` sends emits no ``0x12`` frame.
    """
    profile = resolve_radio_profile(model=model)
    if model == "IC-9700":
        assert profile.command_map is not None
        assert profile.command_map.has("get_antenna")
    assert _TX_ANTENNA not in set(profile.state_acquisition.pollable_paths())
    assert not [
        query for query in build_state_queries(profile) if query.command == 0x12
    ]


class _SilentTransport:
    """Records outgoing packets; the radio's answers are routed by hand."""

    #: The LAN transport's ingress-order contract (MOR-4209).
    ordered_ingress: ClassVar[bool] = IcomCivTransport.ordered_ingress

    def __init__(self) -> None:
        self.sent: list[bytes] = []

    async def send_tracked(
        self, data: bytes, *, is_current: Callable[[], bool] | None = None
    ) -> None:
        self.sent.append(data)

    async def receive_packet(self, timeout: float = 5.0) -> bytes:
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")


def _radio(model: str) -> tuple[IcomRadio, AcquisitionScheduler, _SilentTransport]:
    radio = IcomRadio("192.168.1.100", model=model)
    transport = _SilentTransport()
    radio._civ_transport = transport  # noqa: SLF001
    radio._ctrl_transport = transport  # noqa: SLF001
    fake_connected(radio)
    scheduler = AcquisitionScheduler(profile=radio._profile.state_acquisition)  # noqa: SLF001
    radio._acquisition_scheduler = scheduler  # noqa: SLF001
    return radio, scheduler, transport


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-7610", "IC-7300MK2"])
async def test_bare_read_roundtrip_fills_tx_antenna_and_rx_ant(model: str) -> None:
    """The exact wire bytes go out bare and the reply fills both fields."""
    radio, _, transport = _radio(model)
    request = build_civ_frame(
        radio._radio_addr,
        CONTROLLER_ADDR,
        0x12,  # noqa: SLF001
    )
    assert request == bytes.fromhex(
        f"FEFE{radio._radio_addr:02X}E012FD"  # noqa: SLF001
    )
    await radio._civ_runtime._execute_civ_raw(request, wait_response=False)  # noqa: SLF001
    assert transport.sent == [request]

    selected, rx_ant = _START_STATE[model]
    reply = build_civ_frame(
        CONTROLLER_ADDR,
        radio._radio_addr,  # noqa: SLF001
        0x12,
        data=bytes((selected, rx_ant)),
    )
    await radio._civ_runtime._route_civ_frame(  # noqa: SLF001
        parse_civ_frame(reply),
        generation=radio._civ_epoch,  # noqa: SLF001
    )
    expected_tx, expected_rx_path, _ = _EXPECTED_START[model]
    snapshot = radio._state_store.snapshot()  # noqa: SLF001
    assert snapshot.field(_TX_ANTENNA).value == expected_tx
    assert snapshot.field(expected_rx_path).value is True


async def _refuse_bare_antenna_read(radio: IcomRadio) -> None:
    """Send the bare 0x12 read fire-and-forget and answer it with a bare FA."""
    request = build_civ_frame(
        radio._radio_addr,
        CONTROLLER_ADDR,
        0x12,  # noqa: SLF001
    )
    await radio._civ_runtime._execute_civ_raw(request, wait_response=False)  # noqa: SLF001
    nak = build_civ_frame(CONTROLLER_ADDR, radio._radio_addr, 0xFA)  # noqa: SLF001
    await radio._civ_runtime._route_civ_frame(  # noqa: SLF001
        parse_civ_frame(nak),
        generation=radio._civ_epoch,  # noqa: SLF001
    )


@pytest.mark.asyncio
async def test_nak_of_the_bare_read_leaves_startup_unblocked(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A refused antenna read neither warns repeatedly nor holds the gate."""
    radio, scheduler, _ = _radio("IC-7610")
    assert _TX_ANTENNA in set(scheduler.unobserved_startup_paths(()))

    await _refuse_bare_antenna_read(radio)
    assert scheduler.consecutive_refusals(_TX_ANTENNA) == 1
    assert _TX_ANTENNA not in set(scheduler.unobserved_startup_paths(()))

    # The lane-backend shape carries the defect (one WARNING); repeating
    # the refusal must not log it again, so a radio that keeps NAKing
    # cannot spam the log on every poll.
    defect = DeclaredCommandDefect(
        label="startup gate",
        paths=(_TX_ANTENNA,),
        command="12",
        frame="FA",
        detail="simulated bench NAK",
        reason_code=StartupAbortReason.DECLARED_READ_REFUSED,
    )
    now = time.monotonic()
    scheduler.record_read_refusal((_TX_ANTENNA,), now=now, failure=defect)
    scheduler.record_read_refusal((_TX_ANTENNA,), now=now + 1.0, failure=defect)
    warnings = [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING
        and record.name == "rigplane.core.acquisition_scheduler"
        and "tx_antenna" in record.getMessage()
    ]
    assert len(warnings) == 1

    # An answer ends the mark: the path is outstanding again, not lost.
    scheduler.end_refusals((_TX_ANTENNA,))
    assert scheduler.consecutive_refusals(_TX_ANTENNA) == 0
    assert _TX_ANTENNA in set(scheduler.unobserved_startup_paths(()))


@pytest.mark.asyncio
async def test_silence_on_the_bare_read_leaves_startup_unblocked(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unanswered antenna read is held the same way, without an error."""
    _, scheduler, _ = _radio("IC-7610")
    scheduler.record_read_timeout((_TX_ANTENNA,), now=time.monotonic())
    assert _TX_ANTENNA not in set(scheduler.unobserved_startup_paths(()))
    assert scheduler.startup_defect is None
    assert [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING and "tx_antenna" in record.getMessage()
    ] == []
    scheduler.end_refusals((_TX_ANTENNA,))
    assert _TX_ANTENNA in set(scheduler.unobserved_startup_paths(()))


@contextlib.asynccontextmanager
async def _stack(
    model: str,
    *,
    antenna_state: tuple[int, int],
    refused: tuple[tuple[int, int | None], ...] = (),
    await_state: bool = False,
) -> AsyncIterator[tuple[WebServer, MockIcomRadio, IcomRadio]]:
    """The production web stack against the simulator.

    The simulator holds ``antenna_state`` (selected index, RX-ANT byte)
    before the radio connects, so the connect sweep already reads it.
    ``refused`` NAKs reads from the first one on; ``await_state`` holds
    the listener until the startup gate passes.
    """
    profile = resolve_radio_profile(model=model)
    assert profile.command_map is not None
    sim = MockIcomRadio(
        radio_addr=profile.civ_addr,
        dual_receiver=profile.receiver_count > 1,
        antenna_select=profile.command_map.has("get_antenna"),
        capture_civ_frames=True,
    )
    if profile.expected_identity_ids:
        sim.model_id = bytes.fromhex(profile.expected_identity_ids[0])
    selected, rx_ant = antenna_state
    sim._antenna_selected = selected  # noqa: SLF001
    sim._antenna_rx = [0, 0]  # noqa: SLF001
    sim._antenna_rx[selected] = rx_ant  # noqa: SLF001
    sim.refused_civ_commands.update(refused)
    await sim.start()
    radio = IcomRadio(
        host="127.0.0.1",
        port=sim.control_port,
        username="mor4876",
        password="mor4876",
        timeout=1.0,
        model=model,
    )
    web: WebServer | None = None
    try:
        await radio.connect()
        web = WebServer(
            radio,
            WebConfig(
                host="127.0.0.1",
                port=0,
                discovery=False,
                await_initial_state=await_state,
            ),
        )
        await web.start()
        yield web, sim, radio
    finally:
        if web is not None:
            await web.stop()
        with contextlib.suppress(Exception):
            await radio.disconnect()
        await sim.stop()


_MISSING = object()


async def _wait_for_store(
    radio: IcomRadio,
    path: FieldPath,
    predicate: Callable[[Any], bool],
    *,
    deadline_s: float,
    what: str,
) -> Any:
    """Wait until the radio's state store holds a matching value for path."""
    deadline = time.monotonic() + deadline_s
    while True:
        try:
            value = radio._state_store.snapshot().field(path).value  # noqa: SLF001
        except KeyError:
            value = _MISSING
        if predicate(value):
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {deadline_s}s waiting for: {what}")
        await asyncio.sleep(_POLL_STEP_S)


def _bare_antenna_reads(sim: MockIcomRadio) -> list[bytes]:
    """Every captured 0x12 frame; each must be the bare read."""
    reads = []
    for raw in sim.civ_frames_received:
        try:
            frame = parse_civ_frame(bytes(raw))
        except Exception:
            continue
        if frame.command == 0x12:
            assert (frame.sub, bytes(frame.data)) == (None, b"")
            reads.append(bytes(raw))
    return reads


@_REALTIME
@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-7610", "IC-7300MK2"])
async def test_start_reads_tx_antenna_and_a_later_poll_sees_the_change(
    model: str,
) -> None:
    """The sweep fills the antenna state; a later poll sees a flip.

    The simulator holds the start state before connect, so the connect
    sweep must publish ``tx_antenna`` and the answering connector's
    RX-ANT byte. Flipping the simulator state afterwards (no web command)
    must appear in the store once the production poller re-reads — and
    every ``0x12`` frame the radio ever received is the bare read, never
    a selective ``12 00`` / ``12 01``.
    """
    async with _stack(model, antenna_state=_START_STATE[model]) as (_, sim, radio):
        expected_tx, expected_rx_path, _ = _EXPECTED_START[model]
        await _wait_for_store(
            radio,
            _TX_ANTENNA,
            lambda value: value == expected_tx,
            deadline_s=_STARTUP_DEADLINE_S,
            what=f"{model} tx_antenna {expected_tx} at start",
        )
        await _wait_for_store(
            radio,
            expected_rx_path,
            lambda value: value is True,
            deadline_s=_STARTUP_DEADLINE_S,
            what=f"{model} {expected_rx_path} True at start",
        )
        assert _bare_antenna_reads(sim), "the sweep sent no bare 0x12 read"

        flipped_selected, flipped_rx = _FLIPPED_STATE[model]
        sim._antenna_selected = flipped_selected  # noqa: SLF001
        sim._antenna_rx = [0, 0]  # noqa: SLF001
        sim._antenna_rx[flipped_selected] = flipped_rx  # noqa: SLF001
        flipped_tx, flipped_rx_path, flipped_rx_value = _EXPECTED_FLIPPED[model]
        await _wait_for_store(
            radio,
            _TX_ANTENNA,
            lambda value: value == flipped_tx,
            deadline_s=_CHANGE_DEADLINE_S,
            what=f"{model} tx_antenna {flipped_tx} after the radio-side flip",
        )
        await _wait_for_store(
            radio,
            flipped_rx_path,
            lambda value: value is flipped_rx_value,
            deadline_s=_CHANGE_DEADLINE_S,
            what=f"{model} {flipped_rx_path} {flipped_rx_value} after the flip",
        )
        assert _bare_antenna_reads(sim)


@_REALTIME
@pytest.mark.asyncio
async def test_nak_keeps_startup_unblocked_end_to_end() -> None:
    """A personality that NAKs the read still starts up with no antenna fact."""
    async with _stack(
        "IC-7610",
        antenna_state=(0, 0),
        refused=((0x12, None),),
        await_state=True,
    ) as (_, sim, radio):
        assert radio._initial_state_fetched is True  # noqa: SLF001
        assert sim.refused_count >= 1
        with pytest.raises(KeyError):
            radio._state_store.snapshot().field(_TX_ANTENNA)  # noqa: SLF001
