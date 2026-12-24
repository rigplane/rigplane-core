"""Temporary probe (not for commit): every CW frame written vs. the force-off."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from testkit import test_sim_cw_text_civ_cancelled_send as t


@pytest.mark.realtime(reason="temporary probe over a real loopback socket")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "quiet, before_off",
    # as the test is; force-off slower than the quiet window; a radio that stays quiet, with the
    # force-off placed before, around and after the product's own retry time
    [(1.0, 0.1), (1.0, 1.5), (30.0, 0.1), (30.0, 0.9), (30.0, 1.9), (30.0, 2.6)],
)
async def test_probe_order(
    tmp_path: Path, quiet: float, before_off: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(t, "_QUIET_S", quiet)
    async with t._managed_civ_web(tmp_path) as s:
        written: list[tuple[float, str, bool]] = []
        inner = s.fake._on_wire_frame

        def on_wire(connection, frame: bytes):
            if len(frame) > 5 and frame[4] == 0x17:
                silent = time.monotonic() < s.fake._silent_until
                written.append((time.monotonic(), frame[5:6].decode("latin1"), silent))
            return inner(connection, frame)

        s.fake._on_wire_frame = on_wire
        sending = asyncio.create_task(t._OUTCOME["websocket"](s.port, t.TEXT))
        await asyncio.wait_for(s.table.holding.wait(), 5)
        await asyncio.sleep(before_off)
        asked = time.monotonic()
        status, _body = await t._request(
            s.port, "POST", "/api/v1/managed-transmit/command", {"operation": "force_off"}
        )
        accepted = time.monotonic()
        outcome = await asyncio.wait_for(sending, 40)
        ended = time.monotonic()
        await asyncio.sleep(8.0)
        start = written[0][0]
        print(
            f"\nPROBE quiet={quiet} before_off={before_off} status={status} "
            f"cw_frames={[(round(a - start, 3), c, 'dropped' if d else 'heard') for a, c, d in written]} "
            f"asked={asked - start:.3f} accepted={accepted - start:.3f} "
            f"ended={ended - start:.3f} after_accept={sum(a > accepted for a, _c, _d in written)} "
            f"outcome={str(outcome)[:60]} ptt={s.fake.ptt}"
        )
    pytest.fail("temporary probe: read the PROBE line above")
