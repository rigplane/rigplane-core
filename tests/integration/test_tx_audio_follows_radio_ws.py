"""MOR-3921: TX audio follows the radio, whoever keyed it, through the real audio WebSocket.

Owner decision 2026-10-30: client TX audio goes on air whenever the radio
reports transmit — keyed by RigPlane, a footswitch, the hand mic or another
program. There is no own-versus-foreign classification and no second frame
type: the retired ``0x12`` ("TX outside-only") frame is dropped fail-closed.
RigPlane itself still refuses to key while the radio already transmits.

Drives a WebSocket client on the real ``/api/v1/audio`` upgrade of a
``WebServer`` bound to 127.0.0.1:0, over the MOR-3538 arena
(``test_multi_session_tx_lanes._Arena`` / ``_open_mic`` →
``test_tx_under_fault_matrix._stand_up_stack``: the real ``WebServer`` +
``RigctldServer`` + managed TX authority + ``IcomRadio`` over the
``MockIcomRadio`` LAN simulator). The radio's recorded pushes are read at
the simulator's TX sink (``sim.audio_tx_frames``).

FAKE RADIO ONLY — the simulator; nothing here can key a real radio.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeVar

import pytest

pytestmark = pytest.mark.mock_integration

from rigplane.runtime.managed_tx_composition import ManagedTxComposition  # noqa: E402
from rigplane.runtime.managed_tx_state import ManagedTxIntentKind  # noqa: E402
from rigplane.runtime.tx_interlock import (  # noqa: E402
    RfState,
    resolve_rf_state,
)
from rigplane.testing.timing import VirtualClock, await_until  # noqa: E402
from rigplane.web.protocol import (  # noqa: E402
    AUDIO_CODEC_PCM16,
    AUDIO_HEADER_SIZE,
    MSG_TYPE_AUDIO_TX,
)
from rigplane.web.server import WebServer  # noqa: E402

from rigplane_testkit.icom import MockIcomRadio  # noqa: E402

from test_multi_session_tx_lanes import _CAT_REFUSED, _Arena, _open_mic  # noqa: E402
from test_tx_under_fault_matrix import (  # noqa: E402
    _GATE_TIMEOUT_S,
    _KEY_DEADLINE_S,
    _LEASE_BUDGET_S,
    _RELEASE_DEBT_GRACE_S,
    _WsKeyClient,
)

# The retired "TX outside-only" frame type. Kept here only to prove an old
# client's frame is dropped; Core no longer defines it.
_RETIRED_TX_OUTSIDE = 0x12

# Distinct frame sizes tell the simulator's TX sink whose audio it received.
_RETIRED_SAMPLES = 300  # a 0x12 frame would land as a 600-byte payload
_PRO_SAMPLES = 400  # Pro's 0x11 frame lands as an 800-byte payload
_DEFAULT_SAMPLES = 480  # a sessionless 0x11 frame lands as a 960-byte payload

_T = TypeVar("_T")

# Virtual-time pacing steps (MOR-4075). Each wait below advances the loop
# clock one step at a time and then waits out up to one step of REAL time
# for the delivery, so virtual time tracks real time instead of racing ahead
# of a pending response. Steps mirror the poll cadence of the wall-clock
# loops they replace.
_PTT_STEP_S = 0.02
_RF_STEP_S = 0.05
_RELEASED_STEP_S = 0.1
_SINK_STEP_S = 0.02
_STARTUP_STEP_S = 0.02

# Bound for arena teardown, which the stack's own ``wait_for`` bounds leave
# open while virtual time is frozen (they only fire on ``elapse``).
_TEARDOWN_TIMEOUT_S = 30.0


def _pcm_tx_frame(msg_type: int, samples: int) -> bytes:
    return (
        bytes([msg_type, AUDIO_CODEC_PCM16])
        + b"\x00" * (AUDIO_HEADER_SIZE - 2)
        + b"\x10\x00" * samples
    )


def _air_sizes(arena: _Arena, mark: int = 0) -> set[int]:
    return {frame.payload_len for frame in arena.sim.audio_tx_frames[mark:]}


async def _wait_virtual(
    clock: VirtualClock,
    condition: Callable[[], bool],
    *,
    timeout_s: float,
    step_s: float,
    description: str,
    on_timeout: Callable[[], str] | None = None,
) -> None:
    """Wait for ``condition`` while pacing virtual timers with real delivery.

    The stack parks loop timers (radio-connect settle, poller/acquisition
    ticks, authority retry cadences) that never fire on a frozen virtual
    loop, while the evidence itself (socket bytes, simulator flags, authority
    state) arrives in real time. Each round therefore advances virtual time
    by one ``step_s`` — firing due timers and settling their callbacks via
    :meth:`VirtualClock.elapse` — and then waits out up to one step of REAL
    time for the delivery with the shared :func:`await_until` (whose
    virtual-loop path sleeps in real time without touching loop timers).

    A round that delivers nothing costs one virtual step and one real step,
    so virtual time can never run ahead of a pending response the way a
    free-running background pumper does; advancement stops the moment the
    condition holds, and the total budget matches the original wall-clock
    bound. The sibling file's real-clock polling loops
    (``test_tx_under_fault_matrix._wait_ptt/_wait_rf/_wait_released``) are
    deliberately not called here: their ``asyncio.sleep`` never completes on
    a virtual loop.
    """
    virtual_end = clock() + timeout_s
    while not condition():
        if clock() >= virtual_end:
            if on_timeout is not None:
                raise AssertionError(on_timeout())
            raise AssertionError(f"{description} not met within {timeout_s:.1f}s")
        await clock.elapse(min(step_s, virtual_end - clock()))
        # Real-delivery leg: ``elapse`` settles ready callbacks but never
        # blocks for bytes still in flight. A step that delivers nothing
        # raises here and is simply the next round's pacing cost.
        with contextlib.suppress(AssertionError):
            await await_until(condition, timeout=step_s, description=description)


async def _drive_virtual(
    clock: VirtualClock,
    op: Callable[[], Awaitable[_T]],
    *,
    timeout_s: float,
    step_s: float,
    description: str,
) -> _T:
    """Run ``op()`` to completion, pacing virtual time until it is done.

    For operations that cannot report per-step progress — arena setup (radio
    connect settle plus the sibling's own polling loop inside
    ``_Arena.__aenter__``) and stack teardown — advancement is still tied to
    this one operation: it stops when the operation's task completes and is
    bounded by ``timeout_s``, never pumped in the background past delivery.
    """
    task = asyncio.ensure_future(op())
    try:
        await _wait_virtual(
            clock,
            task.done,
            timeout_s=timeout_s,
            step_s=step_s,
            description=description,
        )
    except BaseException:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise
    return await task


async def _wait_sim_ptt(
    clock: VirtualClock, sim: MockIcomRadio, expected: bool, deadline_s: float
) -> None:
    """Wait until the simulated PTT equals ``expected`` (same bar as before)."""
    await _wait_virtual(
        clock,
        lambda: sim.ptt_on is expected,
        timeout_s=deadline_s,
        step_s=_PTT_STEP_S,
        description=f"simulator PTT to turn {'on' if expected else 'off'}",
        on_timeout=lambda: (
            f"simulator PTT stayed {not expected} for {deadline_s:.1f}s; "
            f"transitions={sim.ptt_transitions}"
        ),
    )


async def _wait_rf_state(
    clock: VirtualClock, web: WebServer, expected: RfState, deadline_s: float
) -> None:
    """Wait until the poller's PTT readback resolves to ``expected``."""
    await _wait_virtual(
        clock,
        lambda: resolve_rf_state(web.command_state_store.snapshot()) is expected,
        timeout_s=deadline_s,
        step_s=_RF_STEP_S,
        description=f"radio {expected} PTT to be observed",
        on_timeout=lambda: f"radio never observed {expected} PTT",
    )


async def _wait_tx_released(
    clock: VirtualClock, composition: ManagedTxComposition
) -> None:
    """Wait until Core holds and owes no TX (same bar as the sibling wait).

    Reads the projection with ``snapshot_nowait``: the poll holds no lock
    across rounds, and the read itself runs no timers.
    """
    authority = composition.authority

    def settled() -> bool:
        state = authority.snapshot_nowait().state
        return (
            state.intent.kind is ManagedTxIntentKind.RX and not state.release_required
        )

    await _wait_virtual(
        clock,
        settled,
        timeout_s=_RELEASE_DEBT_GRACE_S,
        step_s=_RELEASED_STEP_S,
        description="managed-TX release to settle",
        on_timeout=lambda: f"release still owed: {authority.snapshot_nowait().state}",
    )


async def _wait_air_sizes(
    clock: VirtualClock, arena: _Arena, expected: set[int], mark: int = 0
) -> None:
    """Wait until exactly ``expected`` new payload sizes sit in the TX sink."""
    await _wait_virtual(
        clock,
        lambda: _air_sizes(arena, mark) == expected,
        timeout_s=_GATE_TIMEOUT_S,
        step_s=_SINK_STEP_S,
        description=(f"TX sink holding exactly {sorted(expected)} new payload sizes"),
        on_timeout=lambda: (
            f"TX sink holding {sorted(_air_sizes(arena, mark))}, "
            f"want exactly {sorted(expected)} new payload sizes "
            f"within {_GATE_TIMEOUT_S:.1f}s"
        ),
    )


async def _flush_mic(mic: _WsKeyClient) -> None:
    """Round-trip ``audio_start`` on the mic's own connection.

    The audio handler answers a control message only after every earlier
    frame on the connection was fully handled, so once the reply lands a
    binary frame sent before the flush has reached its verdict (pushed or
    dropped) — the negative pins below need no settle sleep.
    """
    await mic.send({"type": "audio_start", "direction": "tx"})
    await mic._until(lambda message: message.get("type") == "audio_tx_format")  # noqa: SLF001


@pytest.mark.timeout(120)
async def test_tx_audio_follows_the_radio_whoever_keyed_it(
    tmp_path: Path, virtual_clock: VirtualClock
) -> None:
    # Runs on the shared virtual clock (MOR-4075): every wait below paces
    # loop timers with real delivery step by step and stops at delivery, so
    # the original real-time bounds keep their meaning. No background
    # pumper: setup and teardown are each driven only until their own task
    # completes. Every assertion keeps its meaning.
    clock = virtual_clock
    arena = await _drive_virtual(
        clock,
        lambda: _Arena(tmp_path, enable_audio=True).__aenter__(),
        timeout_s=_GATE_TIMEOUT_S,
        step_s=_STARTUP_STEP_S,
        description="arena startup (radio connect plus PTT readback)",
    )
    try:
        session = await arena.session()
        pro = await _open_mic(arena, session.key)  # a local controller ticket
        sessionless = await _open_mic(arena, None)
        sim = arena.sim

        # Nothing transmits: client audio is held.
        mark = len(sim.audio_tx_frames)
        await pro.send_binary(_pcm_tx_frame(MSG_TYPE_AUDIO_TX, _PRO_SAMPLES))
        await _flush_mic(pro)
        assert _air_sizes(arena, mark) == set()

        # The operator keys the radio itself (footswitch, hand mic, another
        # program: no Core client, no wire write). The radio reports TX, so
        # plain 0x11 client audio goes on air.
        sim._set_simulated_ptt(True, wire_set=False)  # noqa: SLF001
        await _wait_rf_state(clock, arena.web, RfState.TX, _GATE_TIMEOUT_S)
        mark = len(sim.audio_tx_frames)
        await pro.send_binary(_pcm_tx_frame(MSG_TYPE_AUDIO_TX, _PRO_SAMPLES))
        await _wait_air_sizes(clock, arena, {_PRO_SAMPLES * 2}, mark)

        # The retired 0x12 frame is dropped fail-closed, even now.
        mark = len(sim.audio_tx_frames)
        await pro.send_binary(_pcm_tx_frame(_RETIRED_TX_OUTSIDE, _RETIRED_SAMPLES))
        await _flush_mic(pro)
        assert _air_sizes(arena, mark) == set()

        # RigPlane refuses to key while the radio already transmits.
        rig = await arena.tcp()
        writes = len(sim.ptt_set_writes)
        assert await arena.tcp_line(rig, "T 1") == _CAT_REFUSED
        assert sim.ptt_set_writes[writes:] == [] and arena.holder() is None

        # The operator lets go; a direct rigctld client keys, Core-managed.
        sim._set_simulated_ptt(False, wire_set=False)  # noqa: SLF001
        await _wait_rf_state(clock, arena.web, RfState.RX, _GATE_TIMEOUT_S)
        assert await rig.key()
        await _wait_sim_ptt(clock, sim, True, _KEY_DEADLINE_S)
        holder = arena.holder()
        assert holder is not None and holder.startswith("rigctld-client-"), holder

        # Keyed by RigPlane: 0x11 audio flows; 0x12 stays dropped.
        mark = len(sim.audio_tx_frames)
        await sessionless.send_binary(
            _pcm_tx_frame(_RETIRED_TX_OUTSIDE, _RETIRED_SAMPLES)
        )
        await sessionless.send_binary(
            _pcm_tx_frame(MSG_TYPE_AUDIO_TX, _DEFAULT_SAMPLES)
        )
        await _wait_air_sizes(clock, arena, {_DEFAULT_SAMPLES * 2}, mark)

        assert await arena.tcp_line(rig, "T 0") == "RPRT 0\n"
        await _wait_sim_ptt(clock, sim, False, _LEASE_BUDGET_S)
        await _wait_tx_released(clock, arena.stack.composition)
    finally:
        await _drive_virtual(
            clock,
            lambda: arena.__aexit__(None, None, None),
            timeout_s=_TEARDOWN_TIMEOUT_S,
            step_s=_STARTUP_STEP_S,
            description="arena teardown",
        )
