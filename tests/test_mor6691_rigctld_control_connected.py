"""MOR-6691: an external rigctld radio publishes ``controlConnected``.

A client that requires it must see the radio as connected while the link to
rigctld is up. A silent radio behind a live rigctld shows in ``radioReady``.
"""

from __future__ import annotations

import pytest

from fake_rigctld import FakeRigctldBehavior, FakeRigctldServer
from rigplane.backends.rigctld_client import RigctldClientRadio
from rigplane.backends.rigctld_client.observations import (
    RigctldClientObservationAdapter,
)
from rigplane.web.server import WebConfig, WebServer


def _connection(radio: RigctldClientRadio) -> tuple[bool, bool, bool]:
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
    block = server.build_public_state()["connection"]
    return block["rigConnected"], block["radioReady"], block["controlConnected"]


@pytest.mark.asyncio
async def test_live_link_is_published_as_control_connected() -> None:
    async with FakeRigctldServer() as daemon:
        radio = RigctldClientRadio(host=daemon.host, port=daemon.port)
        await radio.connect()
        try:
            assert _connection(radio) == (True, True, True)
        finally:
            await radio.disconnect()
        assert _connection(radio) == (False, False, False)


@pytest.mark.asyncio
async def test_dropped_link_is_published_as_not_control_connected() -> None:
    behavior = FakeRigctldBehavior()
    async with FakeRigctldServer(behavior=behavior) as daemon:
        radio = RigctldClientRadio(host=daemon.host, port=daemon.port)
        await radio.connect()
        try:
            behavior.disconnect_commands.add("f")
            with pytest.raises(Exception):
                await RigctldClientObservationAdapter(radio).read_freq()

            assert _connection(radio) == (False, False, False)
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_silent_radio_keeps_the_link_and_reads_not_ready() -> None:
    behavior = FakeRigctldBehavior(malformed_responses={"f": b"RPRT -5\n"})
    async with FakeRigctldServer(behavior=behavior) as daemon:
        radio = RigctldClientRadio(host=daemon.host, port=daemon.port)
        await radio.connect()
        try:
            adapter = RigctldClientObservationAdapter(radio)
            for _ in range(3):
                with pytest.raises(Exception):
                    await adapter.read_freq()

            assert _connection(radio) == (True, False, True)
        finally:
            await radio.disconnect()
