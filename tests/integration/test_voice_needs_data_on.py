"""MOR-4822: the DATA notice on a simulated G7250 over USB serial, end to end.

The production servers over ``CivSerialFake``: the notice has to come from
what Core itself read from the radio. This radio cannot report split, so a
row that seeds the state store by hand does not prove that.
"""

from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

pytestmark = pytest.mark.mock_integration

from rigplane.core.state_pipeline_contracts import FieldPath  # noqa: E402
from rigplane.testing.timing import await_until  # noqa: E402
from rigplane.web.mod_input_warning import (  # noqa: E402
    VOICE_NEEDS_DATA_ON_CODE,
)
from test_g7250_link_loss import (  # noqa: E402
    _stand_up_g7250_serial_stack,
    _tear_down_stack,
    _unkey_lane,
    _WsKeyClient,
)


class _Page(_WsKeyClient):
    """A page that remembers the code of every notice it was sent."""

    def __init__(self, host: str, port: int) -> None:
        super().__init__(host, port)
        self.codes: list[str | None] = []

    async def _next_frame(self) -> tuple[int, bytes]:
        opcode, payload = await super()._next_frame()
        if opcode == 0x1:
            message: dict[str, Any] = json.loads(payload)
            if message.get("type") == "notification":
                self.codes.append(message.get("code"))
        return opcode, payload


@pytest.mark.realtime(reason="real serial fake behind the production servers")
async def test_g7250_over_usb_says_that_voice_needs_data_on(tmp_path: Path) -> None:
    stack, _fake, _opens = await _stand_up_g7250_serial_stack(tmp_path)
    page = _Page("127.0.0.1", stack.web.port)

    def read(name: str) -> object:
        snapshot = stack.web.command_state_store.snapshot()
        with contextlib.suppress(KeyError):
            return snapshot.field(FieldPath.active("0", "freq_mode", name)).value
        return None

    async def press(name: str) -> None:
        assert await page.key(name)
        await _unkey_lane(name, page)

    try:
        await page.connect()
        await await_until(
            lambda: read("mode") == "USB" and read("data_mode") == 0,
            timeout=30.0,
            description="mode and DATA read from the radio",
        )
        assert await page.key("data-off")
        await page._until(
            lambda message: message.get("code") == VOICE_NEEDS_DATA_ON_CODE
        )
        await _unkey_lane("data-off", page)

        reply = await page.command("data", "set_data_mode", {"mode": 1})
        assert reply.get("ok"), reply
        await await_until(
            lambda: read("data_mode") == 1, timeout=30.0, description="DATA on"
        )
        page.codes.clear()
        await press("data-on")
        await press("data-on-again")
        assert VOICE_NEEDS_DATA_ON_CODE not in page.codes
    finally:
        with contextlib.suppress(Exception):
            await page.close()
        await _tear_down_stack(stack)
