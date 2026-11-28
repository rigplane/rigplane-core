"""``SerialCivRecorder`` — a serial CI-V bridge recorder behind a TCP listener.

Mirrors the LAN recorder's tests (``test_recorder.py``) and the CAT fake's
``socket://`` proof (``test_cat_fake.py``): the production
``open_serial_port`` client connects to the recorder's TCP listener with
``device="socket://127.0.0.1:<port>"``, ``CivSerialFake`` sits behind the
bridge through the ``opener`` seam, and every chunk lands in the JSONL.
"""

from __future__ import annotations

import asyncio
import contextlib
import json

import pytest

from rigplane.commands import parse_civ_frame
from rigplane.core.serial_open import open_serial_port
from rigplane.testing.timing import VirtualClock, await_until

from rigplane_testkit.serial import CivSerialFake, SerialCivRecorder, civ_frames

_ID_REQUEST = bytes.fromhex("fefe94e01900fd")  # 19 00 identity read, IC-7300 addr


@pytest.mark.timeout(30)
async def test_bridge_round_trip_records_both_directions(
    tmp_path, virtual_clock: VirtualClock
) -> None:
    fake = CivSerialFake(echo=False)
    out = tmp_path / "session.jsonl"
    rec = SerialCivRecorder("fake-tty", out, baudrate=115200, opener=fake.opener)
    await rec.start()
    reader, writer = await open_serial_port(
        f"socket://127.0.0.1:{rec.listen_port}", baudrate=115200
    )
    answer_task = asyncio.ensure_future(reader.readuntil(b"\xfd"))
    try:
        writer.write(_ID_REQUEST)
        await writer.drain()
        # The answer crosses real sockets, so its arrival is a real event,
        # not a virtual timer: wait for the read to complete with a generous
        # stuck-run bound instead of a raised timeout.
        await await_until(
            lambda: answer_task.done(),
            timeout=2.0,
            description="the identity answer to cross the bridge",
        )
        answer = answer_task.result()
    finally:
        if not answer_task.done():
            answer_task.cancel()
        writer.close()
        await rec.stop()

    parsed = parse_civ_frame(answer)
    assert (parsed.command, parsed.sub) == (0x19, 0x00)
    assert parsed.data == fake.model_id

    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [r["dir"] for r in rows].count("c2r") >= 1
    assert [r["dir"] for r in rows].count("r2c") >= 1
    assert all(r["port"] == "serial" for r in rows)
    assert b"".join(bytes.fromhex(r["hex"]) for r in rows if r["dir"] == "c2r") == (
        _ID_REQUEST
    )
    assert (
        b"".join(bytes.fromhex(r["hex"]) for r in rows if r["dir"] == "r2c") == answer
    )
    ts = [r["t"] for r in rows]
    assert ts == sorted(ts)  # monotonic non-decreasing in file order
    assert rec.records_written == len(rows)


def test_civ_frames_reassembles_split_and_joined_chunks(tmp_path) -> None:
    out = tmp_path / "hand.jsonl"
    rows = [
        # Junk before the first FE FE of c2r: discarded.
        {"t": 0.1, "dir": "c2r", "port": "serial", "hex": "e0"},
        # One frame split over two c2r chunks, interleaved with r2c traffic.
        {"t": 0.2, "dir": "c2r", "port": "serial", "hex": "fefe94e0"},
        {"t": 0.3, "dir": "r2c", "port": "serial", "hex": "fefee09419005cfd"},
        {"t": 0.4, "dir": "c2r", "port": "serial", "hex": "1900fd"},
        # Two complete frames in one r2c chunk.
        {"t": 0.5, "dir": "r2c", "port": "serial", "hex": "fefee094fbfdfefee094fafd"},
    ]
    out.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert list(civ_frames(out)) == [
        (0.3, "r2c", bytes.fromhex("fefee09419005cfd")),
        (0.4, "c2r", bytes.fromhex("fefe94e01900fd")),
        (0.5, "r2c", bytes.fromhex("fefee094fbfd")),
        (0.5, "r2c", bytes.fromhex("fefee094fafd")),
    ]


def test_civ_frames_reassembles_preamble_split_across_chunks(tmp_path) -> None:
    out = tmp_path / "preamble-split.jsonl"
    rows = [
        # Split between the two FE bytes: the lone FE must survive until
        # the next chunk completes the preamble.
        {"t": 0.1, "dir": "c2r", "port": "serial", "hex": "fe"},
        {"t": 0.2, "dir": "c2r", "port": "serial", "hex": "fe94e01900fd"},
        # Split between FE FE and the address byte.
        {"t": 0.3, "dir": "r2c", "port": "serial", "hex": "fefe"},
        {"t": 0.4, "dir": "r2c", "port": "serial", "hex": "e09419005cfd"},
    ]
    out.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert list(civ_frames(out)) == [
        (0.2, "c2r", bytes.fromhex("fefe94e01900fd")),
        (0.4, "r2c", bytes.fromhex("fefee09419005cfd")),
    ]


@pytest.mark.timeout(30)
async def test_failed_device_open_keeps_existing_recording(
    tmp_path, virtual_clock: VirtualClock
) -> None:
    fake = CivSerialFake(echo=False)
    out = tmp_path / "session.jsonl"
    out.write_text('{"t": 0.5, "dir": "c2r", "port": "serial", "hex": "fe9494"}\n')
    fake.usb_vanish()
    # The vanish is a loop timer: move the virtual clock instead of sleeping
    # out the wall clock, so the device is gone before start.
    await virtual_clock.elapse(0.05)
    rec = SerialCivRecorder("fake-tty", out, opener=fake.opener)
    with pytest.raises(OSError):
        await rec.start()
    assert "fe9494" in out.read_text()  # the old recording was not truncated


@pytest.mark.timeout(30)
async def test_serve_forever_returns_when_the_device_goes_away(
    tmp_path, virtual_clock: VirtualClock
) -> None:
    fake = CivSerialFake(echo=False)
    rec = SerialCivRecorder("fake-tty", tmp_path / "session.jsonl", opener=fake.opener)
    await rec.start()
    serve_task = asyncio.ensure_future(rec.serve_forever())
    fake.usb_vanish()
    try:
        # The pump's end of stream is a real event delivered through the
        # loop: wait for the task instead of bounding it with a raised timeout.
        await await_until(
            lambda: serve_task.done(),
            timeout=2.0,
            description="serve_forever to return after the device goes away",
        )
        # Retrieve the outcome: a serve_forever failure must fail the test
        # here, and this assert proves serve_forever itself stopped the
        # bridge (cleanup's rec.stop() below must not be what closes it).
        await serve_task
        assert rec.listen_port == 0  # serve_forever stopped the bridge
    finally:
        if not serve_task.done():
            serve_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await serve_task
        await rec.stop()


@pytest.mark.timeout(30)
async def test_second_client_is_rejected(tmp_path, virtual_clock: VirtualClock) -> None:
    fake = CivSerialFake(echo=False)
    rec = SerialCivRecorder("fake-tty", tmp_path / "session.jsonl", opener=fake.opener)
    await rec.start()
    first_reader, first_writer = await open_serial_port(
        f"socket://127.0.0.1:{rec.listen_port}", baudrate=115200
    )
    answer_task = asyncio.ensure_future(first_reader.readuntil(b"\xfd"))
    try:
        # A round trip proves the bridge registered this client before the
        # second connections arrive.
        first_writer.write(_ID_REQUEST)
        await first_writer.drain()
        await await_until(
            lambda: answer_task.done(),
            timeout=2.0,
            description="the first client's round trip to complete",
        )
        answer_task.result()
        for _ in range(2):
            reader, writer = await asyncio.open_connection("127.0.0.1", rec.listen_port)
            closed_task = asyncio.ensure_future(reader.read())
            try:
                await await_until(
                    lambda: closed_task.done(),
                    timeout=2.0,
                    description="the rejected second connection to close",
                )
                assert closed_task.result() == b""
            finally:
                if not closed_task.done():
                    closed_task.cancel()
                writer.close()
        assert rec.rejected_connections == 2
    finally:
        if not answer_task.done():
            answer_task.cancel()
        first_writer.close()
        await rec.stop()
