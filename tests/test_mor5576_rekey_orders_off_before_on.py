"""MOR-5576: a re-press while the release is pending is never refused.

Real command path through a production ``IcomRadio`` against the
``MockIcomRadio`` simulator (``rigplane_testkit``): authority ->
effect lane -> production ``CoreRadio.actuate`` -> commander queue ->
simulator wire. Not a fake actuator: the OFF-before-ON order comes
from the transport queue itself (FORCE_RELEASE sorts ahead of the
key), and the old OFF is never invalidated when the newer key is
admitted — its late settlement lands stale against the new over by
token mismatch, so it cannot unkey or corrupt the new transmission.

Each test stalls the commander worker with a KEYING-priority blocker
(a read lane, so it marks no interference scope) so the re-press is
admitted while the release is still queued: removing the change that
keeps the old OFF alive (the admission, or the lane/authority
currency that lets the OFF reach the wire afterwards) fails them.
"""

from __future__ import annotations

import asyncio

import pytest

from _perf_helpers import fast_connect
from rigplane.cli import _ManagedTxRadioSession
from rigplane.commands import parse_civ_frame
from rigplane.commands.commander import Priority
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import attach_managed_tx_composition
from rigplane.runtime.managed_tx_state import (
    ActuationResult,
    ManagedTxIntent,
    ManagedTxIntentKind,
    ManagedTxOutcome,
)
from rigplane.runtime.radio import IcomRadio
from rigplane.testing.timing import await_until
from rigplane_testkit.icom import MockIcomRadio

pytestmark = pytest.mark.timeout(30)

OWNER = "mor5576-owner"


def _ptt_sets(sim: MockIcomRadio) -> list[bool]:
    """PTT SETs the simulator received, in wire order (True is key)."""
    sets = []
    for raw in sim.civ_frames_received:
        frame = parse_civ_frame(raw)
        if (
            frame.command == 0x1C
            and frame.sub == 0
            and frame.data in (b"\x00", b"\x01")
        ):
            sets.append(frame.data == b"\x01")
    return sets


@pytest.fixture
async def sim_stack(tmp_path):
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
    )
    composition = ManagedTxComposition(radio, config_path=tmp_path / "mor5576.json")
    install_managed_tx_composition(radio, composition)
    session = _ManagedTxRadioSession(radio, composition)
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    server.command_queue.bind_connection_generation(lambda: radio)
    try:
        with fast_connect():
            await session.__aenter__()
        await composition.transport_ready(radio)
        await composition.bind_state_store(server.command_state_store)
        attach_managed_tx_composition(server, composition)
        radio._civ_get_timeout = 0.2
        radio._civ_min_interval = 0
        sim.civ_frames_received.clear()
        yield radio, sim, composition
    finally:
        try:
            with fast_connect():
                await session.__aexit__(None, None, None)
        finally:
            await sim.stop()


async def _stall_worker(radio: IcomRadio) -> asyncio.Event:
    """Park the commander worker so queued releases stay undispatched."""
    release_worker = asyncio.Event()
    worker_held = asyncio.Event()

    async def hold_worker():
        worker_held.set()
        await release_worker.wait()
        return None

    await radio._commander.send(
        b"\x00",
        priority=Priority.KEYING,
        wait_response=False,
        wait_dispatch=False,
        dispatch=hold_worker,
    )
    await await_until(worker_held.is_set, description="worker holds the blocker")
    return release_worker


async def _repress_over_pending_release(radio, sim, composition):
    """Key, release behind a stalled worker, re-press, free the worker."""
    authority = composition.authority
    keyed = await authority.submit_ptt(True, OWNER)
    assert keyed.outcome is ManagedTxOutcome.ACCEPTED
    keyed_settled = await keyed.wait_settlement()
    assert keyed_settled is not None
    assert keyed_settled.result is ActuationResult.ACCEPTED
    assert sim.ptt_on is True

    release_worker = await _stall_worker(radio)
    release = await authority.submit_ptt(False, OWNER)
    assert release.outcome is ManagedTxOutcome.ACCEPTED
    await await_until(
        lambda: radio._commander._queue.qsize() >= 1,
        description="release queued behind the blocker",
    )
    rekey = await authority.submit_ptt(True, OWNER)
    assert rekey.outcome is ManagedTxOutcome.ACCEPTED
    assert authority.tx_holder_nowait() == OWNER
    rekey_settlement = asyncio.create_task(rekey.wait_settlement())
    await asyncio.sleep(0)
    assert not rekey_settlement.done()
    release_worker.set()
    return release, rekey_settlement


@pytest.mark.asyncio
async def test_repress_while_release_pending_puts_off_then_on(sim_stack) -> None:
    """The second key is accepted; OFF reaches the wire before ON."""
    _, sim, composition = sim_stack
    release, rekey_settlement = await _repress_over_pending_release(*sim_stack)

    old_settled = await release.wait_settlement()
    assert old_settled is not None
    assert old_settled.result is ActuationResult.ACCEPTED
    new_settled = await rekey_settlement
    assert new_settled is not None
    assert new_settled.result is ActuationResult.ACCEPTED

    assert _ptt_sets(sim) == [True, False, True]
    assert sim.ptt_on is True
    state = (await composition.authority.snapshot()).state
    assert state.intent == ManagedTxIntent.ptt(OWNER)
    assert state.release_required is True


def _answer_without_first_off_and_reads(
    monkeypatch: pytest.MonkeyPatch, sim: MockIcomRadio
) -> None:
    """The first OFF SET applies but is never answered; reads stay silent.

    The reply wait times out and the readback GET never answers either,
    so the old release settles UNCERTAIN — while the re-press ON still
    goes out afterwards. Later OFFs are answered normally.
    """
    dispatch = sim._dispatch_civ
    first_off = True

    def answer(command, payload, from_addr):
        nonlocal first_off
        if command == 0x1C and payload == b"\x00\x00" and first_off:
            first_off = False
            dispatch(command, payload, from_addr)
            return None
        if command == 0x1C and payload == b"\x00":
            return None
        return dispatch(command, payload, from_addr)

    monkeypatch.setattr(sim, "_dispatch_civ", answer)


@pytest.mark.asyncio
async def test_unanswered_release_times_out_and_the_key_still_goes_out(
    sim_stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OFF the radio never answers still precedes the re-press ON."""
    _, sim, composition = sim_stack
    _answer_without_first_off_and_reads(monkeypatch, sim)
    release, rekey_settlement = await _repress_over_pending_release(*sim_stack)

    old_settled = await release.wait_settlement()
    assert old_settled is not None
    assert old_settled.result is ActuationResult.UNCERTAIN
    new_settled = await rekey_settlement
    assert new_settled is not None
    assert new_settled.result is ActuationResult.ACCEPTED

    assert _ptt_sets(sim) == [True, False, True]
    assert sim.ptt_on is True
    state = (await composition.authority.snapshot()).state
    assert state.intent == ManagedTxIntent.ptt(OWNER)
    assert state.release_required is True


@pytest.mark.asyncio
async def test_releasing_the_second_key_still_unkeys(
    sim_stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The over keyed over a pending release releases cleanly afterwards."""
    _, sim, composition = sim_stack
    _answer_without_first_off_and_reads(monkeypatch, sim)
    release, rekey_settlement = await _repress_over_pending_release(*sim_stack)

    old_settled = await release.wait_settlement()
    assert old_settled is not None
    assert old_settled.result is ActuationResult.UNCERTAIN
    new_settled = await rekey_settlement
    assert new_settled is not None
    assert new_settled.result is ActuationResult.ACCEPTED

    unkey = await composition.authority.submit_ptt(False, OWNER)
    assert unkey.outcome is ManagedTxOutcome.ACCEPTED
    unkey_settled = await unkey.wait_settlement()
    assert unkey_settled is not None
    assert unkey_settled.result is ActuationResult.ACCEPTED

    assert _ptt_sets(sim) == [True, False, True, False]
    assert sim.ptt_on is False
    state = (await composition.authority.snapshot()).state
    assert state.intent.kind is ManagedTxIntentKind.RX
    assert state.release_required is False
