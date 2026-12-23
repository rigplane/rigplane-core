"""MOR-6200: a transmission RigPlane did not start is left alone.

The production stack of ``test_tx_under_fault_matrix._stand_up_stack`` over
the ``MockIcomRadio`` LAN simulator with ``ptt_on_session_loss="hold"``: the
simulated radio keeps transmitting when a session ends, as a radio keyed at
its own front panel does.

The rows marked ``xfail(strict=True)`` reproduce what Core does today; the fix
turns each into a pass, and the strict mark then has to go. A process that
starts after an unclean exit and finds the radio keyed still releases it
(MOR-4186, ``tests/test_mor4186_startup_unkey.py``).

FAKE RADIO ONLY: the simulator; nothing here can key a real radio.
"""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

# Make tests/integration/ importable.
sys.path.insert(0, str(Path(__file__).parent))

from rigplane_testkit.sim.serve import DEFAULT_KEEPALIVE_HOLD_S  # noqa: E402
from test_tx_under_fault_matrix import (  # noqa: E402
    _BUDGETS,
    _GATE_TIMEOUT_S,
    _KEY_DEADLINE_S,
    _LEASE_BUDGET_S,
    _LINK_FAULT_TOT_S,
    _SETTLE_S,
    _Stack,
    _WsKeyClient,
    _http_json,
    _stand_up_stack,
    _tear_down_stack,
    _wait_ptt,
    _wait_ptt_observed,
    _wait_recovered,
    _wait_released,
)

pytestmark = [
    pytest.mark.mock_integration,
    pytest.mark.realtime(
        reason="real UDP simulator, real reconnect and release timing"
    ),
]


class _ForeignTxCut(AssertionError):
    """PTT-off was written under the operator's transmission.

    The only failure an xfail row expects: a setup step that fails stays red.
    """


@pytest.fixture
async def stack(tmp_path: Path) -> AsyncIterator[_Stack]:
    built = await _stand_up_stack(
        tmp_path,
        loss="hold",
        tot_seconds=_LINK_FAULT_TOT_S,
        unsolicited=False,
        sim_options={"keepalive_hold_s": DEFAULT_KEEPALIVE_HOLD_S},
    )
    try:
        await _wait_ptt_observed(built.web, _GATE_TIMEOUT_S)
        yield built
    finally:
        built.sim._set_simulated_ptt(False, wire_set=False)  # noqa: SLF001
        await _tear_down_stack(built)


def _front_panel_key(stack: _Stack) -> None:
    stack.sim._set_simulated_ptt(True, wire_set=False)  # noqa: SLF001


def _ptt_off_writes(stack: _Stack, since: float) -> list[tuple[float, bool]]:
    return [w for w in stack.sim.ptt_set_writes if w[0] > since and not w[1]]


def _provider(stack: _Stack) -> int | None:
    """The radio session managed TX writes to; a recovery changes it."""
    return stack.composition.authority.snapshot_nowait().provider_generation


def _expect_left_alone(stack: _Stack, since: float) -> None:
    offs = _ptt_off_writes(stack, since)
    if offs:
        raise _ForeignTxCut(f"PTT-off written under the operator's TX: {offs}")


async def _reconnect(stack: _Stack) -> None:
    """Drop the radio link and wait until managed TX has the new session.

    The LAN link is back before the managed-TX provider is; only the new
    provider can write the release, so waiting for less would let a row pass
    without ever giving it the chance.
    """
    token = stack.sim.token
    before = _provider(stack)
    assert before is not None
    stack.sim.drop_session(at=0.05, notice=True)
    await _wait_recovered(stack.sim, stack.radio, token, _BUDGETS["drop_notice"])
    end = time.monotonic() + _GATE_TIMEOUT_S
    while True:
        now = _provider(stack)
        if now is not None and now != before:
            return
        assert time.monotonic() < end, "managed TX did not re-arm after the reconnect"
        await asyncio.sleep(0.05)


@pytest.mark.xfail(
    strict=True, raises=_ForeignTxCut, reason="MOR-6200: a reconnect releases it"
)
async def test_a_reconnect_leaves_the_operators_transmission_alone(
    stack: _Stack,
) -> None:
    _front_panel_key(stack)
    since = time.monotonic()
    await _reconnect(stack)
    await asyncio.sleep(_SETTLE_S)
    _expect_left_alone(stack, since)


async def test_a_reconnect_still_releases_our_own_transmission(
    stack: _Stack,
) -> None:
    client = _WsKeyClient("127.0.0.1", stack.web.port)
    await client.connect()
    try:
        assert await client.key("own-key")
        await _wait_ptt(stack.sim, True, _KEY_DEADLINE_S)
        await _reconnect(stack)
        await _wait_ptt(stack.sim, False, _LEASE_BUDGET_S)
        await _wait_released(stack.composition)
        # Still answered: the release was not the control socket going down.
        await client.command("still-connected", "no_such_command")
    finally:
        await client.close()


@pytest.mark.xfail(
    strict=True,
    raises=_ForeignTxCut,
    reason="MOR-6200: stopping remote audio releases it",
)
async def test_stopping_remote_audio_leaves_the_operators_transmission_alone(
    stack: _Stack,
) -> None:
    await stack.web._controller.set_mode("remote")  # noqa: SLF001
    status, grant = await _http_json(
        stack.web.port, "POST", "/api/v1/controller", {"kind": "pro"}
    )
    assert status == 201, grant
    key = grant["controller_key"]
    control = _WsKeyClient("127.0.0.1", stack.web.port, key)
    await control.connect()
    audio = _WsKeyClient("127.0.0.1", stack.web.port, key, path="/api/v1/audio")

    async def keep_the_lease() -> None:
        while True:
            await control.heartbeat()
            await asyncio.sleep(0.5)

    beat = asyncio.create_task(keep_the_lease())
    try:
        await audio.connect()
        await audio.send({"type": "audio_start", "direction": "tx"})
        await audio._until(lambda m: m.get("type") == "audio_tx_format")  # noqa: SLF001
        await asyncio.sleep(2.0)
        provider = _provider(stack)
        keyed_at = time.monotonic()
        _front_panel_key(stack)
        await asyncio.sleep(2.0)
        # Nothing has touched the transmission yet, and the claim is there,
        # or the stop has nothing to release.
        assert stack.sim._ptt_state  # noqa: SLF001
        assert not _ptt_off_writes(stack, keyed_at)
        assert stack.web._controller._audio is not None  # noqa: SLF001
        since = time.monotonic()
        await audio.send({"type": "audio_stop", "direction": "tx"})
        # A refused request after it: its answer on the same socket shows the
        # stop handler returned and the socket did not go down instead, whose
        # own cleanup would also write.
        await audio.send({"type": "audio_config", "rx_noise_suppression": "no"})
        await audio._until(lambda m: m.get("code") == "invalid_type")  # noqa: SLF001
        assert stack.web._controller._audio is None  # noqa: SLF001
        await asyncio.sleep(_SETTLE_S)
        # A lost lease or a radio-link recovery in the window would write too.
        assert not beat.done(), beat.exception()
        state = stack.web._controller.status()  # noqa: SLF001
        assert (state["state"], state["generation"]) == ("held", grant["generation"])
        assert _provider(stack) == provider
        _expect_left_alone(stack, since)
    finally:
        beat.cancel()
        await asyncio.gather(beat, return_exceptions=True)
        await audio.close()
        await control.close()
