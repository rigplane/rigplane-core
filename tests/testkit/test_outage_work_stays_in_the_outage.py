"""Work a client admits while the radio is gone never acts later (MOR-6296).

One radio outage begins one provider generation, so the key a client claims
after the loss lives on into the new session. What the client sent with that
key while the link was down must not: a tuning command admitted in the outage
and a PTT pressed and held in it stay without effect, and the same key then
works. End to end: real web server and control socket, real serial backend,
``CivSerialFake`` on the wire.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from rigplane.testing.timing import await_until
from test_serial_backend_smoke import _ws_recv_frame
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
            while True:
                await _ws_send_text(writer, '{"type": "controller_heartbeat"}')
                await asyncio.sleep(1.0)

        async def receive() -> None:
            while True:
                try:
                    _opcode, payload = await _ws_recv_frame(reader)
                except TimeoutError:
                    continue
                received.append(json.loads(payload))

        def ended_unsent(command_id: str) -> bool:
            return any(
                (m.get("id") == command_id and m.get("ok") is False)
                or (
                    m.get("commandId") == command_id
                    and m.get("state") in ("failed", "timed_out", "superseded")
                )
                for m in received
            )

        sent: list[str] = []
        received: list[dict[str, Any]] = []
        beating = asyncio.gather(heartbeat(), receive())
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
            # The client is told: set_freq, ptt_on, set_freq in sending order.
            for command_id in ("set_freq-0", "ptt_on-1", "set_freq-2"):
                assert ended_unsent(command_id), (command_id, received)

            # The same key, in the new session.
            await send("set_freq", {"freq": _AFTER_HZ})
            assert await await_until(
                lambda: s.fake.frequency_hz == _AFTER_HZ,
                timeout=5.0,
                description="the re-claimed key does not tune the new session",
            )
            await send("ptt_off", {})
            await send("ptt_on", {})
            assert await await_until(
                lambda: s.fake.ptt is True,
                timeout=5.0,
                description="the re-claimed key does not key the new session",
            )
            await send("ptt_off", {})
            assert await await_until(
                lambda: s.fake.ptt is False,
                timeout=5.0,
                description="the re-claimed key does not unkey the new session",
            )
        finally:
            beating.cancel()
            await asyncio.gather(beating, return_exceptions=True)
            writer.close()
