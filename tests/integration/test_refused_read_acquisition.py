"""A read the radio refuses (NAK) is answered, not missing (MOR-4058).

Real radios refuse some declared reads: the bench IC-705 answers ``1C 01``
(tuner status) with a bare ``FA`` at every start
(``tests/fixtures/ic705/civ_pairs.jsonl``), and the IC-7610 USB recording has
no answer for ``1C 01``, ``1C 03`` or ``07 C2``, which its fake refuses. The
refusal used to be dropped: the startup gate waited its 10 s non-critical
deadline for the refused path, and the polling seats logged an
``acquisition_request_timeout`` for it on every cadence.

The seam is real end to end: the serial fake on a PTY, the production serial
backend, its commander and CI-V request tracker, the shared acquisition
scheduler, and the web or rigctld seat on top.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import Any

import pytest

from rigplane.backends.ic705 import Ic705SerialRadio
from rigplane.backends.icom7610 import Icom7610SerialRadio
from rigplane.core.state_diagnostics import StateDiagnosticsRecorder
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.radio import IcomRadio
from rigplane.rigctld.contract import RigctldConfig
from rigplane.rigctld.server import RigctldServer
from rigplane.testing.timing import await_until
from rigplane.web import web_startup
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import _observed_paths
from rigplane_testkit.serial.endpoints import PtyEndpoint, pty_supported
from testkit.ic705_fakes import RADIO_ADDR, ic705_lan_fake, ic705_usb_fake
from testkit.ic7610_fakes import ic7610_usb_fake

pytestmark = [
    pytest.mark.mock_integration,
    pytest.mark.skipif(not pty_supported(), reason="requires a PTY"),
]

TUNER_STATUS = FieldPath.global_("operator_controls", "tuner_status")

_SERIAL_RADIOS = {
    "IC-705": (ic705_usb_fake, Ic705SerialRadio),
    "IC-7610": (ic7610_usb_fake, Icom7610SerialRadio),
}


class _LanLink:
    """The recorded IC-705 LAN personality behind the production LAN backend."""

    def __init__(self) -> None:
        self.sim = ic705_lan_fake()

    async def stop(self) -> None:
        await self.sim.stop()


async def _connected_lan():
    link = _LanLink()
    await link.sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=link.sim.control_port,
        username="refusal",
        password="refusal",
        timeout=2.0,
        model="IC-705",
        radio_addr=RADIO_ADDR,
    )
    try:
        await asyncio.wait_for(radio.connect(), 30)
    except BaseException:
        await link.stop()
        raise
    return link, radio


async def _connected(model: str):
    make_fake, radio_cls = _SERIAL_RADIOS[model]
    fake = make_fake()
    endpoint = PtyEndpoint(fake)
    await endpoint.start()
    radio = radio_cls(device=endpoint.device, _enumerate_serial_ports_fn=lambda: [])
    try:
        await asyncio.wait_for(radio.connect(), 30)
    except BaseException:
        await endpoint.stop()
        raise
    return fake, endpoint, radio


def _gated_web(radio, model: str) -> WebServer:
    return WebServer(
        radio,
        WebConfig(
            host="127.0.0.1",
            port=0,
            discovery=False,
            radio_model=model,
            await_initial_state=True,
        ),
    )


@pytest.mark.parametrize("link", ["usb", "lan"])
@pytest.mark.usefixtures("isolated_eibi_cache")
async def test_ic705_refused_tuner_read_does_not_hold_the_startup_gate(
    link: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bench IC-705 refuses ``1C 01`` on both links: the gate opens on it.

    The proof is an event, not a stopwatch (MOR-5482). The gate releases a
    non-critical path it still waits for only after
    ``_STARTUP_GATE_NON_CRITICAL_DEADLINE_SECONDS``; with that deadline out of
    reach, the listener can open only because the refusal took the tuner path
    out of the unobserved set. A refusal that held the gate would leave
    ``web.start()`` waiting until the 30 s cap below. A wall-clock bound on the
    open time failed whenever a loaded host stalled the loop for a few seconds
    (an unloaded start already takes about 2.5 s).
    """
    monkeypatch.setattr(
        web_startup, "_STARTUP_GATE_NON_CRITICAL_DEADLINE_SECONDS", 3600.0
    )
    if link == "usb":
        fake, endpoint, radio = await _connected("IC-705")
    else:
        endpoint, radio = await _connected_lan()
        fake = None
    web = _gated_web(radio, "IC-705")
    try:
        with caplog.at_level(logging.INFO):
            await asyncio.wait_for(web.start(), 30)
        if fake is not None:
            # Not vacuous: the radio was asked for the tuner status.
            assert any((f.command, f.sub) == (0x1C, 0x01) for f in fake.commands)
        messages = [record.getMessage() for record in caplog.records]
        assert any(
            "refused" in m and str(TUNER_STATUS) in m
            for m in messages
            if m.startswith("acquisition:")
        ), "the refused path is named once at INFO"
        scheduler = radio._acquisition_scheduler
        assert scheduler.startup_defect is None
        assert scheduler.consecutive_refusals(TUNER_STATUS) > 0
        refusal = scheduler.diagnostics()["readRefusals"][str(TUNER_STATUS)]
        assert "The radio refused to report tuner status." in refusal["message"]
    finally:
        await web.stop()
        await radio.disconnect()
        await endpoint.stop()


async def test_refused_tx_target_read_no_longer_fails_startup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The IC-7610 USB recording has no ``1C 03`` (TX target) answer, so its
    fake refuses it. MOR-4433: the TX target is not safety-critical, so a
    refused TX-target read no longer fails startup — the gate opens with it
    unobserved, and the refusal is still counted, not dropped."""
    fake, endpoint, radio = await _connected("IC-7610")
    web = _gated_web(radio, "IC-7610")
    try:
        with caplog.at_level(logging.INFO):
            await asyncio.wait_for(web.start(), 30)
        # Not vacuous: the radio was asked for the TX target.
        assert any((f.command, f.sub) == (0x1C, 0x03) for f in fake.commands)
        messages = [record.getMessage() for record in caplog.records]
        assert any(
            "refused" in m and "global.tx_state.tx_target" in m
            for m in messages
            if m.startswith("acquisition:")
        ), "the refused path is named once at INFO"
        assert (
            radio._acquisition_scheduler.consecutive_refusals(
                FieldPath.global_("tx_state", "tx_target")
            )
            > 0
        )
        assert await _served_tx_target(web) == {
            "status": "unknown",
            "reason": "not-observed",
        }
    finally:
        await web.stop()
        await radio.disconnect()
        await endpoint.stop()


async def _http_get_json(port: int, path: str) -> tuple[int, Any]:
    """GET *path* from the test listener over a raw socket, parsed as JSON."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Connection: close\r\n\r\n".encode()
        )
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(-1), 5.0)
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
    head, _, body = raw.partition(b"\r\n\r\n")
    return int(head.split(b" ", 2)[1]), json.loads(body)


async def _served_tx_target(web: WebServer) -> Any:
    """The ``txTarget`` the running listener serves on ``/api/v1/state``."""
    port = int(web._server.sockets[0].getsockname()[1])  # noqa: SLF001
    status, body = await _http_get_json(port, "/api/v1/state")
    assert status == 200
    return body["txTarget"]


async def test_silent_tx_target_read_does_not_hold_the_startup_gate() -> None:
    """MOR-4433 (Icom shape): a silent ``1C 03`` neither aborts nor starves.

    The fake answers everything except the TX-target read — which stays
    silent instead of NAKed — through the production serial backend and
    poller. PTT and split still arrive, the gate opens with the TX target
    unobserved, the silence is counted as timeouts (not dropped), and the
    real HTTP state reports the TX target unknown.
    """
    fake, endpoint, radio = await _connected("IC-7610")
    real_answer = fake._answer  # noqa: SLF001

    def _answer_all_but_tx_target(parsed, connection, frame):
        if parsed.command == 0x1C and parsed.sub == 0x03:
            return None  # the radio stays silent on 1C 03; the rest answers
        return real_answer(parsed, connection, frame)

    fake._answer = _answer_all_but_tx_target  # noqa: SLF001
    web = _gated_web(radio, "IC-7610")
    tx_target = FieldPath.global_("tx_state", "tx_target")
    try:
        await asyncio.wait_for(web.start(), 30)
        # Not vacuous: the radio was asked for the TX target — and stayed
        # silent, so the request timed out instead of being refused.
        assert any((f.command, f.sub) == (0x1C, 0x03) for f in fake.commands)
        await await_until(
            lambda: (
                radio._acquisition_scheduler.consecutive_request_timeouts(tx_target) > 0
            ),
            timeout=15.0,
            description="silent 1C 03 request timeout",
        )
        assert radio._acquisition_scheduler.consecutive_refusals(tx_target) == 0
        scheduler = radio._acquisition_scheduler
        assert scheduler.startup_defect is None
        # Profile-spelled observed paths (the store spells receivers
        # ``0``/``1``; ``_observed_paths`` resolves the alias).
        observed = _observed_paths(web, scheduler)
        assert tx_target not in observed
        for path in (
            FieldPath.active("main", "freq_mode", "freq_hz"),
            FieldPath.active("main", "freq_mode", "mode"),
            FieldPath.global_("tx_state", "ptt"),
            FieldPath.global_("tx_state", "split"),
        ):
            assert path in observed, path
        assert await _served_tx_target(web) == {
            "status": "unknown",
            "reason": "not-observed",
        }
    finally:
        await web.stop()
        await radio.disconnect()
        await endpoint.stop()


@pytest.mark.parametrize(
    ("path_name", "command", "sub"),
    [("ptt", 0x1C, 0x00), ("split", 0x0F, None)],
)
async def test_refused_ptt_or_split_read_opens_with_tx_unknown(
    path_name: str, command: int, sub: int | None, caplog: pytest.LogCaptureFixture
) -> None:
    """A refused PTT/split read opens with it unknown (MOR-4456, MOR-4058).

    MOR-4456 moves PTT (``1C 00``) and split (``0F``) the way MOR-4433
    moved the TX target: out of the startup-critical set. A radio that
    NAKs either one opens with it unobserved — the refusal is still
    counted, not dropped, and no startup defect is recorded. The refused
    path leaves the unobserved set at once, so the gate opens well under
    the non-critical deadline with no ``no answer for`` WARNING. When the
    refused path is PTT itself, the transmit state is unknown.
    """
    from rigplane.runtime.tx_interlock import RfState, resolve_rf_state

    fake, endpoint, radio = await _connected("IC-7610")
    for _ in range(30):
        fake.refuse_next(command)
    web = _gated_web(radio, "IC-7610")
    path = FieldPath.global_("tx_state", path_name)
    try:
        with caplog.at_level(logging.INFO):
            await asyncio.wait_for(web.start(), 30)
        # Not vacuous: the radio was asked for the refused read.
        assert any((f.command, f.sub) == (command, sub) for f in fake.commands)
        messages = [record.getMessage() for record in caplog.records]
        # The refused path leaves the unobserved set at once: the
        # deadline WARNING — driven by unrelated never-answering SUB
        # paths on this recording — must not name it.
        assert not [m for m in messages if "no answer for" in m and str(path) in m], (
            messages
        )
        assert any(
            "refused" in m and str(path) in m
            for m in messages
            if m.startswith("acquisition:")
        ), "the refused path is named once at INFO"
        assert radio._acquisition_scheduler.consecutive_refusals(path) > 0
        assert radio._acquisition_scheduler.startup_defect is None
        assert path not in _observed_paths(web, radio._acquisition_scheduler)
        if path_name == "ptt":
            assert (
                resolve_rf_state(web.command_state_store.snapshot()) is RfState.UNKNOWN
            )
    finally:
        await web.stop()
        await radio.disconnect()
        await endpoint.stop()


@pytest.mark.parametrize("model", sorted(_SERIAL_RADIOS))
async def test_refused_reads_never_count_as_timeouts_while_writes_stay_fast(
    model: str,
) -> None:
    fake, endpoint, radio = await _connected(model)
    # Per-request failure attribution: the seat records every failure with
    # its paths, so a timeout is attributed to the exact request it fired
    # for (StateDiagnosticsRecorder is the shared test-support recorder).
    recorder = StateDiagnosticsRecorder(enabled=True)
    radio._state_diagnostics = recorder
    server = RigctldServer(radio, RigctldConfig(host="127.0.0.1", port=0))
    writer = None
    try:
        await server.start()
        port = server._server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        scheduler = radio._acquisition_scheduler
        window_end = time.monotonic() + 15.0
        latencies = []
        target = fake.frequency_hz
        while time.monotonic() < window_end:
            target += 100
            sent = time.monotonic()
            writer.write(f"F {target}\n".encode())
            await writer.drain()
            assert await asyncio.wait_for(reader.readline(), 5) == b"RPRT 0\n"
            while fake.frequency_hz != target:
                await asyncio.sleep(0.005)
            latencies.append(time.monotonic() - sent)
            await asyncio.sleep(1.0)
        # Not vacuous: the refused reads were polled during the window.
        refusals = scheduler.diagnostics()["failureCountByReason"]
        assert refusals.get("acquisition_request_refused", 0) > 0, refusals
        # A refused read is answered, never a timeout (MOR-4058): no timed-out
        # request may name a refused path. Other traffic shares the window —
        # each write queues a post-write confirmation on its own short
        # budget, and a late one under load is unrelated to the refused
        # reads — so the timeout assertion is attributed per request instead
        # of an absolute zero over every counter.
        refused_paths = {str(path) for path in scheduler.refused_paths()}
        assert refused_paths, refusals
        timed_out_refused = sorted(
            {
                path
                for event in recorder.events()
                if event.kind == "acquisition_request_failed"
                and event.details.get("reason") == "acquisition_request_timeout"
                for path in event.details.get("paths", ())
                if path in refused_paths
            }
        )
        assert timed_out_refused == [], refusals
        assert max(latencies) < 1.0, latencies
    finally:
        if writer is not None:
            writer.close()
            await writer.wait_closed()
        await server.stop()
        await radio.disconnect()
        await endpoint.stop()


@pytest.mark.parametrize("model", sorted(_SERIAL_RADIOS))
async def test_rigctld_set_survives_a_slow_loop_turn_as_its_ack_arrives(
    model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOR-6489: the radio's ACK is not lost when the RX wait expires with it.

    The serial link re-arms a short receive wait; a loop turn slower than the
    rest of that wait lets the wait expire in the turn that reads the ACK. The
    ACK used to be dropped there: the radio had applied the frequency, and the
    client got ``RPRT -5`` two seconds later.
    """
    fake, endpoint, radio = await _connected(model)
    server = RigctldServer(radio, RigctldConfig(host="127.0.0.1", port=0))
    stream = radio._civ_transport._civ_link._reader
    feed_data = stream.feed_data
    stalled = False

    def feed_ack_in_a_slow_turn(data: bytes) -> None:
        nonlocal stalled
        feed_data(data)
        if not stalled and b"\xfb\xfd" in data:
            stalled = True
            # Longer than the RX loop's 0.2 s receive wait.
            time.sleep(0.25)  # real-time: the slow loop turn under test

    writer = None
    try:
        await server.start()
        port = server._server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        monkeypatch.setattr(stream, "feed_data", feed_ack_in_a_slow_turn)
        target = fake.frequency_hz + 100
        writer.write(f"F {target}\n".encode())
        await writer.drain()
        assert await asyncio.wait_for(reader.readline(), 5) == b"RPRT 0\n"
        assert stalled, "the ACK arrived in the slow turn"
        assert fake.frequency_hz == target
    finally:
        if writer is not None:
            writer.close()
            await writer.wait_closed()
        await server.stop()
        await radio.disconnect()
        await endpoint.stop()
