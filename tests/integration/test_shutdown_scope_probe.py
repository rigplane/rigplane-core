"""MOR-7062: a solicited PTT read reaches the state the panorama asks."""

from __future__ import annotations

from pathlib import Path

import pytest
from integration.test_tx_under_fault_matrix import (
    _stand_up_stack,
    _tear_down_stack,
    _wait_ptt,
    _wait_ptt_observed,
    _WsKeyClient,
)

from rigplane.core.tx_observation import ObservedPtt, project_observed_ptt
from rigplane.testing.timing import await_until

pytestmark = pytest.mark.mock_integration


@pytest.mark.realtime(reason="real UDP simulator and real poll timing")
async def test_one_read_after_the_poll_stopped_ends_the_stale_transmit(
    tmp_path: Path,
) -> None:
    stack = await _stand_up_stack(
        tmp_path, loss="hold", tot_seconds=30, unsolicited=False
    )
    web = stack.web
    client = _WsKeyClient("127.0.0.1", web.port)
    try:
        await _wait_ptt_observed(web, 20)
        await client.connect()
        assert await client.key("key")
        await _wait_ptt(stack.sim, True, 5)
        await await_until(
            lambda: (
                project_observed_ptt(web.command_state_store.snapshot())
                is ObservedPtt.ON
            ),
            timeout=5,
            description="the radio's own transmit answer",
        )
        # As the shutdown does, before its final release.
        web._radio_poller.stop()  # noqa: SLF001
        if web._state_poller is not None:  # noqa: SLF001
            await web._state_poller.stop()  # noqa: SLF001
        await (await stack.composition.authority.submit_force_off()).wait_settlement()
        await _wait_ptt(stack.sim, False, 5)
        await await_until(
            lambda: not web.tx_active_hint(),
            timeout=5,
            description="Core's own transmission to end",
        )
        assert web._scope_tx_known()  # noqa: SLF001

        await stack.radio.read_transmit_state()

        assert not web._scope_tx_known()  # noqa: SLF001
    finally:
        await client.close()
        await _tear_down_stack(stack)
