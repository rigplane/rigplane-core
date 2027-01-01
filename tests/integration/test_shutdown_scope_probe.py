"""MOR-7062: a close right after a transmission restores the panorama."""

from __future__ import annotations

from pathlib import Path

import pytest
from integration import test_tx_under_fault_matrix as matrix

from rigplane.core.tx_observation import ObservedPtt, project_observed_ptt
from rigplane.scope.models import Subscription, View
from rigplane.testing.timing import await_until
from rigplane.web.handlers.scope import ScopeHandler
from rigplane.web.protocol import encode_scope_subscription
from rigplane_testkit.icom.scope_control import ScopeControlSimulator
from tests.web.test_scope_hub_channel import Socket

pytestmark = pytest.mark.mock_integration


@pytest.mark.realtime(reason="real UDP simulator and real poll timing")
async def test_a_close_while_the_page_holds_the_key_restores_the_panorama(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop releases the page's key itself, then must see it released.

    It has stopped listening to the transmit authority and both pollers by
    then, so neither the key nor the radio's last answer corrects itself.
    """
    monkeypatch.setattr(matrix, "MockIcomRadio", ScopeControlSimulator)
    stack = await matrix._stand_up_stack(
        tmp_path, loss="hold", tot_seconds=30, unsolicited=False
    )
    web, sim = stack.web, stack.sim
    client = matrix._WsKeyClient("127.0.0.1", web.port)
    try:
        await matrix._wait_ptt_observed(web, 20)
        before = (sim._scope_10, sim._scope_11, dict(sim.views))
        handler = ScopeHandler(Socket(), web)
        web.register_scope_handler(handler)
        await handler._handle_control(
            encode_scope_subscription(
                Subscription("radio", 0, View(14_090_000, 14_110_000), 100, 10)
            )
        )
        session = web._radio_scope_session
        assert session is not None
        await await_until(
            lambda: (sim._scope_10, sim._scope_11, dict(sim.views)) != before,
            timeout=10,
            description="the panorama to change the radio's own settings",
        )
        await client.connect()
        assert await client.key("key")
        await matrix._wait_ptt(sim, True, 5)
        await await_until(
            lambda: (
                project_observed_ptt(web.command_state_store.snapshot())
                is ObservedPtt.ON
            ),
            timeout=5,
            description="the radio's own transmit answer",
        )

        await web.stop()

        assert not sim.ptt_on
        assert not session.active
        assert (sim._scope_10, sim._scope_11, dict(sim.views)) == before
    finally:
        await client.close()
        await matrix._tear_down_stack(stack)
