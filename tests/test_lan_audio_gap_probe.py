"""The bench gap probe tells the four causes of an audio gap apart (MOR-6520)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from pathlib import Path

import pytest

from rigplane.core import transport as core_transport
from rigplane.radio import IcomRadio

from scripts.bench.lan_audio_gap_probe import Recorder, Row, find_gaps
from testkit.ic705_fakes import ic705_lan_fake

_RATE = 100


def _stream(kind: str) -> list[Row]:
    rows = []
    for index in range(600):
        at, seq = index / _RATE, index
        if 200 <= index < 350:
            if kind in ("held", "loop", "process"):
                at = 3.5
            elif kind == "lost":
                continue
        if kind == "radio" and index >= 200:
            at += 1.5
        rows.append(Row("audio", at, seq=seq))
    if kind in ("loop", "process"):
        rows.append(Row("loop_lag", 3.501, lag=1.49))
    if kind == "process":
        rows.append(Row("thread_lag", 3.501, lag=1.49))
    return rows


@pytest.mark.parametrize(
    ("kind", "verdict"),
    [
        ("radio", "RADIO"),
        ("lost", "LOST"),
        ("held", "HELD"),
        ("loop", "OUR EVENT LOOP"),
        ("process", "OUR PROCESS"),
    ],
)
def test_each_cause_gets_its_own_verdict(kind: str, verdict: str) -> None:
    (gap,) = find_gaps(_stream(kind), 0.3)
    assert gap.seconds == pytest.approx(1.51, abs=0.011)
    assert gap.verdict.startswith(verdict)


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator and a really blocked event loop")
async def test_recorder_sees_a_blocked_loop_and_a_radio_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Restores the class method that install() replaces.
    monkeypatch.setattr(
        core_transport._UdpProtocol,
        "datagram_received",
        core_transport._UdpProtocol.datagram_received,
    )
    out = tmp_path / "gaps.jsonl"
    recorder = Recorder(out)
    recorder.install()
    sim = ic705_lan_fake(enable_audio=True, single_owner=True)
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model="IC-705",
        timeout=2.0,
    )
    try:
        await radio.connect()
        sub = await radio.audio_session.subscribe_rx("gap-probe")
        try:
            await asyncio.sleep(1.0)
            time.sleep(1.0)  # noqa: ASYNC251 - the stall under test
            await asyncio.sleep(1.0)
            client = sim._audio_client  # noqa: SLF001
            assert client is not None
            sim.audio_stream_drop()
            await asyncio.sleep(1.5)
            sim._audio_start_rx(*client)  # noqa: SLF001
            await asyncio.sleep(1.0)
        finally:
            await sub.release()
    finally:
        with contextlib.suppress(Exception):
            await radio.disconnect()
        await sim.stop()
        recorder.close()
    rows = [Row(**json.loads(line)) for line in out.read_text().splitlines()]
    verdicts = [gap.verdict for gap in find_gaps(rows, 0.8)]
    assert len(verdicts) == 2, verdicts
    assert verdicts[0].startswith("OUR EVENT LOOP")
    assert verdicts[1].startswith("RADIO")
    assert any(row.kind == "audio" and row.delay_ms >= 120 for row in rows)
