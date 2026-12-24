"""Capture what a station publishes while its radio is away (MOR-6363).

One state envelope and one capability document per reconnect attempt, from the
real web server over the outage rigs of ``test_mor6111_outage_keeps_sockets``:
an Icom whose USB port disappears after a working link and a Yaesu whose port
does not exist. ``scripts/gen_frontend_producer_fixtures.py`` turns the capture
into the fixture of the page test that counts emptied views and scope channel
closes.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypedDict

import pytest

from rigplane.core.state_store import FreshnessClock
from rigplane.testing.timing import VirtualClock

# Importable under pytest and from the generator script alike, like
# ``liveness_ws_trace``.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_managed_tx_production_fake_wire import _HttpWriter  # noqa: E402
from test_mor6111_outage_keeps_sockets import (  # noqa: E402
    _icom_serial_rig,
    _yaesu_rig,
)

ATTEMPTS = 3
FAMILIES = ("icom", "yaesu")


class Published(TypedDict):
    """What a page can read about one provider generation."""

    capabilities: dict[str, Any]
    envelope: dict[str, Any]


class Outage(TypedDict):
    away: list[Published]
    back: Published


async def _published(server: Any) -> Published:
    writer = _HttpWriter()
    await server._serve_capabilities(writer)  # noqa: SLF001
    assert writer.status == 200
    body = bytes(writer.buffer).partition(b"\r\n\r\n")[2]
    return {
        "capabilities": json.loads(body),
        "envelope": json.loads(json.dumps(server.build_state_update_envelope())),
    }


def capture_outage(family: str) -> Outage:
    """Lose the radio, retry it ``ATTEMPTS`` times, then let it return."""
    clock = VirtualClock(100.0)
    with pytest.MonkeyPatch.context() as monkeypatch:

        async def scenario() -> Outage:
            rig: SimpleNamespace = (
                _icom_serial_rig(monkeypatch, clock)
                if family == "icom"
                else _yaesu_rig()
            )
            monkeypatch.setattr(
                rig.server.command_state_store,
                "_freshness_clock",
                FreshnessClock(start=100.0),
            )
            try:
                if family == "icom":
                    await rig.recover()
                    await rig.lose()
                away = []
                for _ in range(ATTEMPTS):
                    await rig.lose()
                    away.append(await _published(rig.server))
                await rig.recover()
                return {"away": away, "back": await _published(rig.server)}
            finally:
                await rig.close()
                await asyncio.sleep(0)

        return clock.run(scenario)
