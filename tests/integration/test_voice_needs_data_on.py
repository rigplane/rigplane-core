"""MOR-4822: the computer's sound switches DATA on around the key, silently.

The production servers over ``CivSerialFake``: with a TX audio lease on the
radio's audio session, a key turns DATA on before PTT on and restores it
after PTT off, in this order on the wire, with no notification anywhere.
Without a lease DATA is never written. One shared mechanism (the managed-TX
authority) covers every keying way: a page hold, an HTTP latch and rigctld.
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
from rigplane.runtime.managed_tx_authority import (  # noqa: E402
    RELEASE_CHECK_DELAY_S,
)
from rigplane.testing.timing import await_until  # noqa: E402
from test_g7250_link_loss import (  # noqa: E402
    _stand_up_g7250_serial_stack,
    _tear_down_stack,
    _unkey_lane,
    _wait_released,
    _WsKeyClient,
)
from test_tx_under_fault_matrix import (  # noqa: E402
    _http_json,
    _RigctldKeyClient,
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


def _wire_order(fake: Any, mark: int) -> list[str]:
    """DATA/PTT SET writes since ``mark``: DATA reads never land here."""
    seq: list[str] = []
    for frame in fake.commands[mark:]:
        if not frame.data:
            continue
        if frame.command == 0x1C and frame.sub == 0:
            seq.append("ptt_on" if bytes(frame.data)[:1] == b"\x01" else "ptt_off")
        elif frame.command == 0x1A and frame.sub == 0x06:
            seq.append("data_on" if bytes(frame.data)[:1] != b"\x00" else "data_off")
    return seq


async def _wait_clean_mode(stack: Any) -> None:
    def read(name: str) -> object:
        snapshot = stack.web.command_state_store.snapshot()
        with contextlib.suppress(KeyError):
            return snapshot.field(FieldPath.active("0", "freq_mode", name)).value
        return None

    await await_until(
        lambda: read("mode") == "USB" and read("data_mode") == 0,
        timeout=30.0,
        description="mode and DATA read from the radio",
    )


async def _assert_data_around_key(fake: Any, mark: int, key: Any, unkey: Any) -> None:
    assert await key(), "the key was refused"
    await unkey()
    await await_until(
        lambda: "data_off" in _wire_order(fake, mark),
        timeout=30.0,
        description="DATA restored after the release",
    )
    seq = _wire_order(fake, mark)
    on = seq.index("data_on")
    ptt_on = seq.index("ptt_on")
    ptt_off = seq.index("ptt_off")
    off = seq.index("data_off")
    assert on < ptt_on < ptt_off < off, f"wire order: {seq}"


@pytest.mark.realtime(reason="real serial fake behind the production servers")
async def test_page_hold_switches_data_around_the_key(tmp_path: Path) -> None:
    stack, fake, _opens = await _stand_up_g7250_serial_stack(tmp_path)
    page = _Page("127.0.0.1", stack.web.port)
    lease = await stack.radio.audio_session.acquire_tx("voice-test")
    try:
        await page.connect()
        await _wait_clean_mode(stack)
        mark = len(fake.commands)
        page.codes.clear()

        async def key() -> bool:
            return await page.key("data-on")

        async def unkey() -> None:
            await _unkey_lane("data-on", page)

        await _assert_data_around_key(fake, mark, key, unkey)
        # At once again, before the next poll: the state must already say off.
        await _assert_data_around_key(fake, len(fake.commands), key, unkey)
        assert page.codes == []
    finally:
        with contextlib.suppress(Exception):
            await lease.release()
        with contextlib.suppress(Exception):
            await page.close()
        await _tear_down_stack(stack)


@pytest.mark.realtime(reason="real serial fake behind the production servers")
async def test_http_latch_switches_data_around_the_key(tmp_path: Path) -> None:
    stack, fake, _opens = await _stand_up_g7250_serial_stack(tmp_path)
    lease = await stack.radio.audio_session.acquire_tx("voice-test")
    try:
        await _wait_clean_mode(stack)
        mark = len(fake.commands)

        async def latch() -> bool:
            status, reply = await _http_json(
                stack.web.port,
                "POST",
                "/api/v1/managed-transmit/command",
                {"operation": "transmit_on"},
            )
            return status == 202 and bool(reply.get("ok"))

        async def unlatch() -> None:
            status, reply = await _http_json(
                stack.web.port,
                "POST",
                "/api/v1/managed-transmit/command",
                {"operation": "force_off"},
            )
            assert status == 202, reply

        await _assert_data_around_key(fake, mark, latch, unlatch)
        await _wait_released(stack.composition)
    finally:
        with contextlib.suppress(Exception):
            await lease.release()
        await _tear_down_stack(stack)


@pytest.mark.realtime(reason="real serial fake behind the production servers")
async def test_rigctld_key_switches_data_around_the_key(tmp_path: Path) -> None:
    stack, fake, _opens = await _stand_up_g7250_serial_stack(tmp_path)
    client = _RigctldKeyClient("127.0.0.1", stack.rigctld_port)
    lease = await stack.radio.audio_session.acquire_tx("voice-test")
    try:
        await client.connect()
        await _wait_clean_mode(stack)
        mark = len(fake.commands)
        await _assert_data_around_key(fake, mark, client.key, client.unkey)
        await _wait_released(stack.composition)
    finally:
        with contextlib.suppress(Exception):
            await lease.release()
        with contextlib.suppress(Exception):
            await client.close()
        await _tear_down_stack(stack)


@pytest.mark.realtime(reason="real serial fake behind the production servers")
async def test_data_is_put_back_on_the_vfo_that_was_keyed(tmp_path: Path) -> None:
    """The operator goes to the other VFO right after the release.

    Over USB the radio reports two frequencies and no letter (MOR-6630), and
    a DATA write reaches the selected VFO only: B's own DATA stays on. After
    a key on B as well, each VFO gets its DATA back when it is selected.
    """
    stack, fake, _opens = await _stand_up_g7250_serial_stack(tmp_path)
    fake._unselected_frequency_hz = fake.frequency_hz + 50_000
    fake._unselected_data_mode = 1
    page = _Page("127.0.0.1", stack.web.port)
    lease = await stack.radio.audio_session.acquire_tx("voice-test")
    try:
        await page.connect()
        await _wait_clean_mode(stack)
        other = FieldPath.unselected("0", "freq_mode", "freq_hz")
        await await_until(
            lambda: (
                stack.web.command_state_store.snapshot().field(other).value
                == fake._unselected_frequency_hz
            ),
            timeout=30.0,
            description="the other VFO's frequency read from the radio",
        )
        mark = len(fake.commands)
        assert await page.key("data-vfo")
        await _unkey_lane("data-vfo", page)
        await stack.radio.set_vfo_slot("B")
        assert fake._data_mode == 1
        with pytest.raises(AssertionError, match="on the other VFO"):
            await await_until(
                lambda: "data_off" in _wire_order(fake, mark),
                timeout=4 * RELEASE_CHECK_DELAY_S,
                description="DATA written on the other VFO",
            )
        assert (fake._data_mode, fake._unselected_data_mode) == (1, 1)
        # Now a key on B too, with its DATA off: both are owed.
        await stack.radio.set_data_mode(0)
        await _wait_clean_mode(stack)
        mark = len(fake.commands)
        assert await page.key("data-vfo-b")
        await _unkey_lane("data-vfo-b", page)
        await await_until(
            lambda: "data_off" in _wire_order(fake, mark),
            timeout=30.0,
            description="DATA put back on the second VFO",
        )
        assert (fake._data_mode, fake._unselected_data_mode) == (0, 1)
        mark = len(fake.commands)
        await stack.radio.set_vfo_slot("A")
        await await_until(
            lambda: "data_off" in _wire_order(fake, mark),
            timeout=30.0,
            description="DATA put back on the keyed VFO",
        )
        assert (fake._data_mode, fake._unselected_data_mode) == (0, 0)
    finally:
        with contextlib.suppress(Exception):
            await lease.release()
        with contextlib.suppress(Exception):
            await page.close()
        await _tear_down_stack(stack)


@pytest.mark.realtime(reason="real serial fake behind the production servers")
async def test_key_without_a_lease_writes_no_data(tmp_path: Path) -> None:
    stack, fake, _opens = await _stand_up_g7250_serial_stack(tmp_path)
    page = _Page("127.0.0.1", stack.web.port)
    try:
        await page.connect()
        await _wait_clean_mode(stack)
        mark = len(fake.commands)
        page.codes.clear()
        assert await page.key("data-off")
        await _unkey_lane("data-off", page)
        await _wait_released(stack.composition)
        assert "data_on" not in _wire_order(fake, mark)
        assert "data_off" not in _wire_order(fake, mark)
        assert page.codes == []
    finally:
        with contextlib.suppress(Exception):
            await page.close()
        await _tear_down_stack(stack)
