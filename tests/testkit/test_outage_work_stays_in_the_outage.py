"""Work a client admits while the radio is gone never acts later (MOR-6296).

The key a client claims after the loss outlives the failed attempts and ends
when the radio is heard again, and with it what the client sent: a tuning
command admitted in the outage and a PTT pressed and held in it stay without
effect. The client's next claim then works. End to end: real web server and control socket, real serial backend,
``CivSerialFake`` on the wire.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any

import pytest

from rigplane.testing.timing import await_until
from testkit.test_sim_cw_text_entry_points import _ws_send_text
from testkit.test_sim_cw_text_usb_recovery import (
    _managed_serial_web,
    _ws_connect_keyed,
)
from testkit.test_sim_ftx1_send_cw_text import _request

_BETWEEN_ATTEMPTS_HZ = 7_111_000
_LAST_ATTEMPT_HZ = 7_122_000
_AFTER_HZ = 7_133_000


@pytest.mark.realtime(
    reason="link-down and recovery budgets are real-clock timeouts on the live watchdog"
)
@pytest.mark.timeout(60)
async def test_outage_command_and_held_ptt_do_not_act_on_the_new_session(
    tmp_path: Path,
) -> None:
    async with _managed_serial_web(tmp_path) as s:
        authority = s.composition.authority

        def tx_ready() -> bool:
            return authority.snapshot_nowait().provider_generation is not None

        assert await await_until(tx_ready, timeout=10.0, description="TX never ready")
        s.fake.usb_vanish()
        assert await await_until(
            lambda: not s.radio.connected and not tx_ready(),
            timeout=10.0,
            description="the lost port was never declared down",
        )
        epoch = s.radio._civ_epoch
        status, grant = await _request(
            s.port, "POST", "/api/v1/controller", {"kind": "browser"}
        )
        assert status == 201, grant
        # Another reopen fails before the client's upgrade arrives.
        assert await await_until(
            lambda: s.radio._civ_epoch > epoch,
            timeout=5.0,
            description="no further reopen was tried",
        )
        reader, writer = await _ws_connect_keyed(
            "127.0.0.1",
            s.port,
            "/api/v1/ws?controller_role=primary",
            f"rigplane-controller-v1.{grant['controller_key']}",
        )

        async def send(name: str, params: dict[str, Any]) -> None:
            await _ws_send_text(
                writer,
                json.dumps(
                    {
                        "type": "cmd",
                        "id": f"{name}-{len(sent)}",
                        "name": name,
                        "params": params,
                    }
                ),
            )
            sent.append(name)

        async def heartbeat() -> None:
            with contextlib.suppress(ConnectionError):
                while True:
                    await _ws_send_text(writer, '{"type": "controller_heartbeat"}')
                    await asyncio.sleep(1.0)

        async def until_closed() -> None:
            with contextlib.suppress(ConnectionError):
                while await reader.read(4096):
                    pass

        sent: list[str] = []
        beating = asyncio.create_task(heartbeat())
        closed = asyncio.create_task(until_closed())
        try:
            before_hz = s.fake.frequency_hz
            bookmark = len(s.fake.commands)
            await send("set_freq", {"freq": _BETWEEN_ATTEMPTS_HZ})
            await send("ptt_on", {})  # pressed, and held from here on
            await asyncio.sleep(0.3)
            assert not s.radio.connected

            # The port is back, the radio has not answered yet: the attempt
            # that is about to succeed has already begun.
            opens = s.fake.open_count
            s.fake.silence(30.0)
            s.fake.usb_reappear()
            assert await await_until(
                lambda: s.fake.open_count > opens,
                timeout=5.0,
                description="the returned port was never opened",
            )
            await send("set_freq", {"freq": _LAST_ATTEMPT_HZ})
            await asyncio.sleep(0.3)
            assert not s.radio.connected
            s.fake.silence(0.0)
            assert await await_until(
                lambda: s.radio.connected and tx_ready(),
                timeout=15.0,
                description="the link never recovered",
            )
            await asyncio.sleep(1.5)  # room for anything held back to go out

            late = s.fake.commands[bookmark:]
            assert s.fake.frequency_hz == before_hz, late
            assert not [
                f for f in late if (f.command, f.sub, f.data) == (0x1C, 0x00, b"\x01")
            ]
            assert s.fake.ptt is False

            # The page's own reaction to the closed channel: claim, reattach.
            assert await await_until(
                closed.done, timeout=5.0, description="the old channel stayed open"
            )
            writer.close()
            status, grant = await _request(
                s.port, "POST", "/api/v1/controller", {"kind": "browser"}
            )
            assert status == 201, grant
            _reader, writer = await _ws_connect_keyed(
                "127.0.0.1",
                s.port,
                "/api/v1/ws?controller_role=primary",
                f"rigplane-controller-v1.{grant['controller_key']}",
            )
            await send("set_freq", {"freq": _AFTER_HZ})
            assert await await_until(
                lambda: s.fake.frequency_hz == _AFTER_HZ,
                timeout=5.0,
                description="the new key does not tune the new session",
            )
            await send("ptt_off", {})
            await send("ptt_on", {})
            assert await await_until(
                lambda: s.fake.ptt is True,
                timeout=5.0,
                description="the new key does not key the new session",
            )
            await send("ptt_off", {})
            assert await await_until(
                lambda: s.fake.ptt is False,
                timeout=5.0,
                description="the new key does not unkey the new session",
            )
        finally:
            beating.cancel()
            closed.cancel()
            await asyncio.gather(beating, closed, return_exceptions=True)
            writer.close()
