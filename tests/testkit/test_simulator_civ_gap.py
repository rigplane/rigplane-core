"""Wire-level tests: the simulator's recorded CI-V sequence-gap behaviour.

A bare asyncio datagram client replays the client side of each window of
``tests/fixtures/ic7610/retransmit_gaps.jsonl`` (recorded real IC-7610, LAN
CI-V port, 2026-10-12) against a real ``MockIcomRadio`` and pins the wire
facts: a packet ahead of the expected tracked number opens a gap, later
packets are held, and while any number is missing the radio sends the
retransmit request twice per round — the single form (0x10-byte
type-0x01, header seq = the missing number) when exactly one number is
missing, otherwise one ranges packet (header seq 0, then little-endian u16
``[first, last]`` pairs, one per contiguous missing run). A tracked packet
held while a gap is open draws a round only when the previous round is at
least 75 ms old; the 0.1 s loop is the fallback for a silent client. A tracked packet carrying a missing number (any
tracked kind, idle included) fills it; once nothing is missing the held
packets are processed in sequence order, so a CI-V request held through
the stall is answered after the fill and no CI-V answer goes out while
the gap is open. Pings are answered throughout.

Tracked kinds are idle (0x10 type-0), OpenClose (0x16) and CI-V DATA —
never pings, discovery or retransmit requests. The OpenClose consumes its
header sequence number like any tracked packet (the production client
sends it through ``IcomTransport.send_tracked``). Tracking belongs to the
radio session: a later OpenClose(open) never restarts it, so a number at
or below the last processed one is ignored (recorded real IC-7610,
MOR-3361). Tracking restarts only on a new session (an accepted login, a
conninfo claiming a new session) or after ``drop_session`` / reboot.
Round pacing mirrors the recording: a tracked packet held while a gap is
open draws a round only when the previous round is at least 75 ms old
(recorded rounds are never closer than 77 ms; row 143 @1.005 draws no
round 3 ms after one) — the 0.1 s loop only fills a silent client's gap.

Every client-side sequence number, request kind and range asserted below
comes from the fixture file (loaded by :func:`_fixture_rows`), never from
a hardcoded copy of it.
"""

from __future__ import annotations

import asyncio
import json
import struct
import time
from pathlib import Path

import pytest

from rigplane.radio import IcomRadio
from rigplane.testing.timing import VirtualClock, await_until

from rigplane_testkit.icom import FaultPlan, FaultRule, MockIcomRadio

from _perf_helpers import fast_connect
from testkit.test_simulator_faults import (
    _UdpClient,
    _conninfo,
    _freq_get,
    _header,
    _is_echo_of,
    _is_freq_reply,
    _login,
    _openclose,
    _ping,
)

_HOST = "127.0.0.1"

_PT_DATA = 0x00
_PT_RETRANSMIT = 0x01
_PT_PING = 0x07

_FIXTURE_PATH = (
    Path(__file__).resolve().parent.parent
    / "fixtures"
    / "ic7610"
    / "retransmit_gaps.jsonl"
)


# ---------------------------------------------------------------------------
# Fixture access (M1: the file is the source of every asserted number)
# ---------------------------------------------------------------------------


def _fixture_rows(window: str) -> list[dict]:
    """All rows of one fixture window, in file order."""
    rows = []
    with open(_FIXTURE_PATH, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            if row["window"] == window:
                rows.append(row)
    assert rows, f"fixture window {window!r} missing in {_FIXTURE_PATH.name}"
    return rows


def _client_side(rows: list[dict]) -> list[tuple[int, str]]:
    """Client (c2r) ``(seq, kind)`` script of a window, repeats expanded."""
    out = []
    for row in rows:
        if row["dir"] == "c2r":
            out.extend([(row["seq"], row["kind"])] * row.get("repeat", 1))
    return out


def _radio_requests(rows: list[dict]) -> list[tuple[str, int | None, object]]:
    """Radio (r2c) retransmit ``(kind, seq, ranges)`` rows of a window."""
    return [
        (row["kind"], row.get("seq"), row.get("ranges"))
        for row in rows
        if row["dir"] == "r2c" and row["kind"].startswith("retransmit")
    ]


# ---------------------------------------------------------------------------
# Wire builders / parsers (client side)
# ---------------------------------------------------------------------------


def _idle(seq: int) -> bytes:
    """A tracked idle keepalive: 0x10-byte type-0 control packet with a seq."""
    return bytes(_header(0x10, _PT_DATA, seq=seq))


def _parse_retransmit(pkt: bytes) -> tuple | None:
    """Classify a radio retransmit request, or return None for other packets.

    Returns ``("single", seq)`` for the 0x10-byte form and
    ``("ranges", [(first, last), ...])`` for the longer form.
    """
    if len(pkt) < 0x10:
        return None
    if struct.unpack_from("<H", pkt, 4)[0] != _PT_RETRANSMIT:
        return None
    if len(pkt) == 0x10:
        return ("single", struct.unpack_from("<H", pkt, 6)[0])
    pairs = []
    off = 0x10
    while off + 4 <= len(pkt):
        first, last = struct.unpack_from("<HH", pkt, off)
        pairs.append((first, last))
        off += 4
    return ("ranges", pairs)


async def _collect(client: _UdpClient, duration: float) -> list[bytes]:
    """Gather every packet arriving within ``duration`` seconds."""
    out: list[bytes] = []
    end = time.monotonic() + duration
    while True:
        remaining = end - time.monotonic()
        if remaining <= 0:
            return out
        try:
            out.append(await client.recv(remaining))
        except TimeoutError:
            return out


async def _open_stream(
    client: _UdpClient, server: MockIcomRadio, open_seq: int
) -> None:
    """Open the CI-V stream with a tracked OpenClose and swallow its marker.

    The open consumes ``open_seq``: the next tracked packet must carry
    ``open_seq + 1``, the way ``IcomTransport.send_tracked`` numbers a
    real client's stream.
    """
    client.send(_openclose(seq=open_seq), server.civ_port)
    marker = await client.recv()
    assert _parse_retransmit(marker) is None


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def server():
    s = MockIcomRadio()
    await s.start()
    yield s
    await s.stop()


@pytest.fixture
async def client():
    loop = asyncio.get_running_loop()
    proto = _UdpClient()
    await loop.create_datagram_endpoint(lambda: proto, local_addr=(_HOST, 0))
    yield proto
    proto.close()


@pytest.fixture
async def pacing_clock(request: pytest.FixtureRequest):
    loop = asyncio.get_running_loop()
    clock = VirtualClock(start=request.param)
    clock.install(loop)
    try:
        yield clock
    finally:
        clock.uninstall(loop)


@pytest.fixture
async def paced_server(pacing_clock: VirtualClock):
    """A simulator whose repeat loop runs on the test's virtual clock.

    ``clock=`` is the pacing clock and the same clock is the event loop's
    ``loop.time``, so the 0.1 s tick timer and the round decision read one
    clock that moves only on ``pacing_clock.elapse``.
    """
    s = MockIcomRadio(clock=pacing_clock)
    await s.start()
    yield s
    await s.stop()


async def _recv_soon(client: _UdpClient, description: str) -> bytes:
    """One datagram under a REAL deadline (``await_until``).

    ``_UdpClient.recv`` bounds its wait in loop time: on a virtual loop
    frozen between two ``elapse`` calls it never expires. ``await_until``
    keeps a real deadline and still turns the loop so the socket callbacks
    run.
    """
    got: list[bytes] = []

    def _poll() -> bool:
        if client.queue.empty():
            return False
        got.append(client.queue.get_nowait())
        return True

    await await_until(_poll, description=description)
    return got[0]


# ---------------------------------------------------------------------------
# gap_lost_buffered: single missing number, resent, delayed answer
# ---------------------------------------------------------------------------


async def test_lost_tracked_packet_gets_single_requests_then_fill(
    server: MockIcomRadio, client: _UdpClient
) -> None:
    """Packet 133 never arrives: at the next tracked packet (134) the radio
    asks for 133 in single form, twice; the resent 133 is answered."""
    rows = _fixture_rows("gap_lost_buffered")
    script = _client_side(rows)
    # The file's client script: 130/131/132 answered, 134 opens the gap,
    # 133 refills it (the file's doubled resend is a capture of the
    # client's own retry and is replayed once here).
    assert script[:5] == [
        (130, "civ_data"),
        (131, "civ_data"),
        (132, "civ_data"),
        (134, "idle"),
        (133, "civ_data"),
    ]
    (req_kind, req_seq, _), *_ = _radio_requests(rows)
    assert (req_kind, req_seq) == ("retransmit_single", 133)

    await _open_stream(client, server, 129)
    for seq in (130, 131, 132):
        req = _freq_get(seq=seq)
        client.send(req, server.civ_port)
        assert _is_echo_of(await client.recv(), req)  # LAN echo
        assert _is_freq_reply(await client.recv())
    assert server.civ_gap_open is False
    assert server.civ_retransmit_requests == 0

    client.send(_idle(134), server.civ_port)
    pair = [await client.recv() for _ in range(2)]
    assert all(_parse_retransmit(p) == ("single", req_seq) for p in pair)
    assert server.civ_gap_open is True
    assert server.civ_retransmit_requests == 2

    # The resent 133 fills the gap: echo + reply, and the held idle 134
    # (an idle) stays silent.
    resend = _freq_get(seq=133)
    client.send(resend, server.civ_port)
    assert _is_echo_of(await client.recv(), resend)
    assert _is_freq_reply(await client.recv())
    assert server.civ_gap_open is False

    # Quiesce (a pre-fill round may still be in flight), then the request
    # loop must go silent and the counter must stop.
    await _collect(client, 0.15)
    sent = server.civ_retransmit_requests
    assert await _collect(client, 0.3) == []
    assert server.civ_retransmit_requests == sent


# ---------------------------------------------------------------------------
# gap_never_filled: ranges request, twice per round, stall, pings live
# ---------------------------------------------------------------------------


@pytest.mark.timeout(30)
@pytest.mark.parametrize("pacing_clock", [2**19 + 0.5, 2**23 + 0.5], indirect=True)
async def test_unfilled_gap_repeats_ranges_twice_per_round(
    paced_server: MockIcomRadio, client: _UdpClient, pacing_clock: VirtualClock
) -> None:
    """Skipped 154-156: the radio repeats ``ranges [[154, 156]]`` twice per
    0.1 s round, answers no CI-V data, and still answers pings.

    Time is the virtual clock: the gap opens at one instant and
    ``elapse(0.55)`` fires the 0.1 s repeat loop exactly five times, so the
    count is exact and a loaded runner (a loop thread that gets a tick
    late) cannot change it (MOR-5231). Every receive waits for the real
    datagram under a real deadline.

    At both fixed starts, subtracting consecutive tick times gives a
    difference just below 0.1 s, so a subtraction-based gate skips rounds.
    """
    rows = _fixture_rows("gap_never_filled")
    script = _client_side(rows)
    # The file opens the window with an idle 153 and the gap-opening
    # CI-V DATA 157; every later client row is an idle.
    assert script[0] == (153, "idle")
    assert script[1] == (157, "civ_data")
    assert all(kind == "idle" for _, kind in script[2:])
    first_req = _radio_requests(rows)[0]
    assert first_req[0] == "retransmit_ranges"
    expected_ranges = [tuple(pair) for pair in first_req[2]]
    assert expected_ranges == [(154, 156)]
    assert all(
        (kind, seq) == ("retransmit_ranges", 0)
        and [tuple(pair) for pair in ranges] == expected_ranges
        for kind, seq, ranges in _radio_requests(rows)
    )

    server = paced_server
    client.send(_openclose(seq=152), server.civ_port)  # the open consumes 152
    assert _parse_retransmit(await _recv_soon(client, "the stream marker")) is None
    client.send(_idle(153), server.civ_port)
    held = _freq_get(seq=157)
    client.send(held, server.civ_port)
    first = [await _recv_soon(client, "the first retransmit pair") for _ in range(2)]
    assert all(_parse_retransmit(p) == ("ranges", expected_ranges) for p in first)
    assert server.civ_gap_open is True

    # 0.55 s: the repeat loop ticks at +0.1 ... +0.5 (the sixth tick is past
    # the window) and every tick draws one round of two — the immediate pair
    # plus five rounds. Every packet is the same ranges request, never the
    # held echo.
    await pacing_clock.elapse(0.55)
    assert server.civ_retransmit_requests == 12
    stamps = [at for at, _ in server.civ_retransmit_request_log]
    assert len(stamps) == 6  # one stamp per round, on the virtual clock
    gaps = [after - before for before, after in zip(stamps, stamps[1:])]
    assert all(0.1 - 1e-6 <= gap <= 0.1 + 1e-6 for gap in gaps), gaps
    window = [await _recv_soon(client, "a repeat round") for _ in range(10)]
    assert all(_parse_retransmit(p) == ("ranges", expected_ranges) for p in window)
    assert all(p != held for p in window)
    assert server.civ_gap_open is True

    # No virtual time passes, so the loop stays quiet: the ping is answered
    # while tracked-packet processing is stalled, and nothing else arrives.
    client.send(_ping(), server.civ_port)
    pkt = await _recv_soon(client, "the ping reply")
    assert len(pkt) == 0x15
    assert struct.unpack_from("<H", pkt, 4)[0] == _PT_PING
    assert pkt[0x10] == 0x01
    assert server.civ_retransmit_requests == 12


# ---------------------------------------------------------------------------
# gap_filled_by_idle: fills release the held CI-V request in order
# ---------------------------------------------------------------------------


async def test_idle_fills_release_held_request_in_order(
    server: MockIcomRadio, client: _UdpClient
) -> None:
    """Skipped 131-133, then idle fills for 131/133 switch the request to
    single 132, and the idle carrying 132 releases the CI-V request held
    through the stall (answered after the fill)."""
    rows = _fixture_rows("gap_filled_by_idle")
    script = _client_side(rows)
    # The window's first client packet opens the gap; the last processed
    # number before it (130) is replayed as a preamble after the open.
    assert script[0] == (134, "idle")
    fill_1 = script.index((131, "idle"))
    assert script[fill_1 + 1] == (133, "idle")
    stall_idles = [seq for seq, kind in script[1:fill_1] if kind == "idle"]
    assert stall_idles == list(range(135, 143))
    held_seq = next(seq for seq, kind in script if kind == "civ_data")
    assert held_seq == 158
    req_rows = _radio_requests(rows)
    assert req_rows[0][2] == [[131, 133]]
    assert req_rows[0][0] == "retransmit_ranges"
    narrowed = next(r for r in req_rows if r[0] == "retransmit_single")
    assert narrowed[:2] == ("retransmit_single", 132)

    await _open_stream(client, server, 129)
    req130 = _freq_get(seq=130)
    client.send(req130, server.civ_port)
    assert _is_echo_of(await client.recv(), req130)
    assert _is_freq_reply(await client.recv())

    client.send(_idle(134), server.civ_port)
    pair = [await client.recv() for _ in range(2)]
    assert all(_parse_retransmit(p) == ("ranges", [(131, 133)]) for p in pair)

    # A CI-V request sent during the stall is held: no echo, no reply —
    # only the ranges request keeps arriving. The stall-time idles arrive
    # first (like the fixture's 135..178), so the later drain can walk the
    # whole held chain in order.
    for seq in range(135, 158):
        client.send(_idle(seq), server.civ_port)
    held = _freq_get(seq=held_seq)
    client.send(held, server.civ_port)
    window = await _collect(client, 0.25)
    assert window
    assert all(_parse_retransmit(p) == ("ranges", [(131, 133)]) for p in window)
    assert server.civ_gap_open is True

    # Idle fills for 131 and 133: the request narrows to single 132.
    client.send(_idle(131), server.civ_port)
    client.send(_idle(133), server.civ_port)
    soon = await _collect(client, 0.2)
    assert 2 <= len(soon) <= 8
    assert all(_parse_retransmit(p) == ("single", 132) for p in soon)

    # The idle carrying 132 closes the gap: the held 134 (idle, silent) and
    # 158 (CI-V DATA: echo + reply) are processed in sequence order.
    client.send(_idle(132), server.civ_port)
    got_echo = got_reply = False
    deadline = time.monotonic() + 2.0
    while not (got_echo and got_reply):
        pkt = await client.recv(timeout=max(0.1, deadline - time.monotonic()))
        if _is_echo_of(pkt, held):
            got_echo = True
        elif _is_freq_reply(pkt):
            got_reply = True
        else:
            assert _parse_retransmit(pkt) is not None  # pre-fill straggler
    assert server.civ_gap_open is False

    await _collect(client, 0.15)
    sent = server.civ_retransmit_requests
    assert await _collect(client, 0.3) == []
    assert server.civ_retransmit_requests == sent


# ---------------------------------------------------------------------------
# single_gap_filled_by_idle: one missing number via idle
# ---------------------------------------------------------------------------


async def test_single_gap_fill_resumes(server, client) -> None:
    """Skipped 199 draws single requests; the idle carrying 199 closes the
    gap and later CI-V requests are answered normally."""
    rows = _fixture_rows("single_gap_filled_by_idle")
    script = _client_side(rows)
    assert script[0] == (198, "idle")
    assert script[1] == (200, "idle")
    fill_at = script.index((199, "idle"))
    assert fill_at > 1
    (req_kind, req_seq, _), *_ = _radio_requests(rows)
    assert (req_kind, req_seq) == ("retransmit_single", 199)

    await _open_stream(client, server, 197)
    client.send(_idle(198), server.civ_port)
    client.send(_idle(200), server.civ_port)
    pair = [await client.recv() for _ in range(2)]
    assert all(_parse_retransmit(p) == ("single", req_seq) for p in pair)
    assert server.civ_gap_open is True

    client.send(_idle(199), server.civ_port)
    await _collect(client, 0.15)  # drain pre-fill stragglers
    assert server.civ_gap_open is False
    assert await _collect(client, 0.3) == []

    req = _freq_get(seq=201)
    client.send(req, server.civ_port)
    assert _is_echo_of(await client.recv(), req)
    assert _is_freq_reply(await client.recv())


# ---------------------------------------------------------------------------
# MOR-3361: tracking survives OpenClose(open) within one radio session
# ---------------------------------------------------------------------------


async def test_reopened_stream_ignores_stale_numbers_until_passing_last(
    server: MockIcomRadio, client: _UdpClient
) -> None:
    """A re-sent OpenClose never restarts sequence tracking (MOR-3361).

    A raw client opens (consuming 0), sends five tracked packets, then
    re-sends OpenClose and restarts its numbering at 0. Every renumbered
    packet at or below the last processed number is ignored — no echo, no
    reply, no retransmit request — and answers resume only once the new
    numbering passes it.
    """
    await _open_stream(client, server, 0)
    last = 5
    for seq in range(1, last + 1):
        req = _freq_get(seq=seq)
        client.send(req, server.civ_port)
        assert _is_echo_of(await client.recv(), req)
        assert _is_freq_reply(await client.recv())
    assert server.civ_gap_open is False

    # The re-sent OpenClose keeps the stream alive (its marker may still
    # arrive) but must not touch the tracker's numbering.
    client.send(_openclose(), server.civ_port)
    await _collect(client, 0.2)

    before = server.civ_retransmit_requests
    for seq in range(last + 1):
        client.send(_freq_get(seq=seq), server.civ_port)
    assert await _collect(client, 0.35) == []
    assert server.civ_gap_open is False
    assert server.civ_retransmit_requests == before

    req = _freq_get(seq=last + 1)
    client.send(req, server.civ_port)
    assert _is_echo_of(await client.recv(), req)
    assert _is_freq_reply(await client.recv())
    assert server.civ_gap_open is False


# ---------------------------------------------------------------------------
# B1: a tracked OpenClose consumes its header sequence number
# ---------------------------------------------------------------------------


async def test_tracked_openclose_consumes_its_number(
    server: MockIcomRadio, client: _UdpClient
) -> None:
    """Data 1-3 answered, tracked OpenClose 4, data 5: no false gap.

    The production client sends OpenClose through ``send_tracked``, so the
    open at 4 is the expected number and data 5 follows it in order —
    ``civ_gap_open`` stays False and no request goes out. Before the fix
    the open never reached the tracker: 5 opened ``single 4`` and was
    held forever.
    """
    await _open_stream(client, server, 0)
    for seq in (1, 2, 3):
        req = _freq_get(seq=seq)
        client.send(req, server.civ_port)
        assert _is_echo_of(await client.recv(), req)
        assert _is_freq_reply(await client.recv())

    client.send(_openclose(seq=4), server.civ_port)
    assert _parse_retransmit(await client.recv()) is None  # stream marker
    assert server.civ_gap_open is False

    req = _freq_get(seq=5)
    client.send(req, server.civ_port)
    assert _is_echo_of(await client.recv(), req)
    assert _is_freq_reply(await client.recv())
    assert server.civ_gap_open is False

    await _collect(client, 0.15)
    assert server.civ_retransmit_requests == 0
    assert await _collect(client, 0.3) == []


async def test_production_client_nudge_opens_no_gap() -> None:
    """The CI-V watchdog's OpenClose nudge takes a tracked number and the
    simulator consumes it: ``civ_gap_open`` is False afterwards and no
    retransmit request goes out."""
    sim = MockIcomRadio()
    await sim.start()
    try:
        radio = IcomRadio(
            host="127.0.0.1",
            port=sim.control_port,
            username="testuser",
            password="testpass",
            model="IC-7610",
        )
        with fast_connect():
            await radio.connect()
        assert radio.connected
        assert await asyncio.wait_for(radio.get_freq(), timeout=10.0) == 14_074_000
        assert sim.civ_gap_open is False

        sent = sim.civ_retransmit_requests
        await radio._send_open_close(open_stream=True)
        # More tracked traffic after the nudge: pre-fix this data packet
        # opened a gap for the nudge's ignored number and was held.
        assert await asyncio.wait_for(radio.get_freq(), timeout=10.0) == 14_074_000
        await asyncio.sleep(0.4)  # let any timer-driven round arrive
        assert sim.civ_gap_open is False
        assert sim.civ_retransmit_requests == sent
        await radio.disconnect()
    finally:
        await sim.stop()


# ---------------------------------------------------------------------------
# B2: the last missing number arriving ahead still releases the stall
# ---------------------------------------------------------------------------


async def test_out_of_order_fills_release_held_request(
    server: MockIcomRadio, client: _UdpClient
) -> None:
    """Gap 134-136 filled as 135, 134, 136: the held CI-V request is
    answered in order and no new request goes out afterwards.

    The same shape as the reported 131-133 / 132-131-133 probe, shifted
    past a 131-133 preamble so the gap opens identically before and
    after the OpenClose-numbering fix.
    """
    await _open_stream(client, server, 130)
    for seq in (131, 132, 133):
        req = _freq_get(seq=seq)
        client.send(req, server.civ_port)
        assert _is_echo_of(await client.recv(), req)
        assert _is_freq_reply(await client.recv())
    opener = _idle(137)
    client.send(opener, server.civ_port)
    pair = [await client.recv() for _ in range(2)]
    assert all(_parse_retransmit(p) == ("ranges", [(134, 136)]) for p in pair)

    held = _freq_get(seq=138)
    client.send(held, server.civ_port)
    await _collect(client, 0.15)  # the round answering the held packet
    assert server.civ_gap_open is True

    # Out-of-order fills: 135 arrives ahead, 134 in order, 136 last —
    # and still ahead of the expected number.
    client.send(_idle(135), server.civ_port)
    client.send(_idle(134), server.civ_port)
    client.send(_idle(136), server.civ_port)
    got_echo = got_reply = False
    deadline = time.monotonic() + 2.0
    while not (got_echo and got_reply):
        pkt = await client.recv(timeout=max(0.1, deadline - time.monotonic()))
        if _is_echo_of(pkt, held):
            got_echo = True
        elif _is_freq_reply(pkt):
            got_reply = True
        else:
            assert _parse_retransmit(pkt) is not None  # pre-fill straggler
    assert server.civ_gap_open is False

    # After the fill the request loop goes silent: no re-marked gap for
    # numbers already received.
    await _collect(client, 0.15)
    sent = server.civ_retransmit_requests
    assert await _collect(client, 0.3) == []
    assert server.civ_retransmit_requests == sent


# ---------------------------------------------------------------------------
# B3: every tracker-restart site serves restarted numbering from 0
# ---------------------------------------------------------------------------


async def test_reboot_clears_gap_tracking(
    server: MockIcomRadio, client: _UdpClient
) -> None:
    """After a reboot a client numbering from 0 is served.

    No login or new claim happens between the gap and the reboot, so the
    cleared gap below is the reboot's own clear. Without it the old
    numbering lingers and the restarted stream is ignored.
    """
    await _open_stream(client, server, 0)
    for seq in (1, 2, 3):
        req = _freq_get(seq=seq)
        client.send(req, server.civ_port)
        assert _is_echo_of(await client.recv(), req)
        assert _is_freq_reply(await client.recv())
    client.send(_idle(5), server.civ_port)
    pair = [await client.recv() for _ in range(2)]
    assert all(_parse_retransmit(p) == ("single", 4) for p in pair)
    assert server.civ_gap_open is True

    server.reboot(at=0, down_for=0, busy_for=0)
    await asyncio.sleep(0.1)
    assert server.civ_gap_open is False
    await _collect(client, 0.2)  # drain pre-reboot requests in flight

    # Fresh login after the reboot: numbering from 0 is served.
    client.send(_login(), server.control_port)
    await client.recv()
    client.send(_conninfo(), server.control_port)
    await client.recv()
    await _open_stream(client, server, 0)
    req = _freq_get(seq=1)
    client.send(req, server.civ_port)
    assert _is_echo_of(await client.recv(), req)
    assert _is_freq_reply(await client.recv())
    assert server.civ_gap_open is False


async def test_drop_session_clears_gap_tracking(
    server: MockIcomRadio, client: _UdpClient
) -> None:
    """After ``drop_session`` a client numbering from 0 is served.

    No login or new claim happens between the gap and the drop, so the
    cleared gap below is the drop's own clear. Without it the old
    numbering lingers and the restarted stream is ignored.
    """
    await _open_stream(client, server, 0)
    for seq in (1, 2, 3):
        req = _freq_get(seq=seq)
        client.send(req, server.civ_port)
        assert _is_echo_of(await client.recv(), req)
        assert _is_freq_reply(await client.recv())
    client.send(_idle(5), server.civ_port)
    pair = [await client.recv() for _ in range(2)]
    assert all(_parse_retransmit(p) == ("single", 4) for p in pair)
    assert server.civ_gap_open is True

    server.drop_session(at=0, notice=False)
    await asyncio.sleep(0.1)
    assert server.civ_gap_open is False
    await _collect(client, 0.2)  # drain pre-drop requests in flight

    # Fresh login after the drop: numbering from 0 is served.
    client.send(_login(), server.control_port)
    await client.recv()
    client.send(_conninfo(), server.control_port)
    await client.recv()
    await _open_stream(client, server, 0)
    req = _freq_get(seq=1)
    client.send(req, server.civ_port)
    assert _is_echo_of(await client.recv(), req)
    assert _is_freq_reply(await client.recv())
    assert server.civ_gap_open is False


async def test_new_claim_clears_gap_tracking() -> None:
    """After a conninfo claims a new session, numbering from 0 is served.

    No login happens anywhere here, so the cleared tracking below is the
    new claim's own clear. Without it the previous session's numbering
    lingers and the restarted stream is ignored.
    """
    sim = MockIcomRadio(single_owner=True)
    await sim.start()
    loop = asyncio.get_running_loop()
    proto = _UdpClient()
    await loop.create_datagram_endpoint(lambda: proto, local_addr=(_HOST, 0))
    try:
        # A first session claims, opens (consuming 0) and numbers 1-3.
        proto.send(_conninfo(), sim.control_port)
        await proto.recv()
        await _open_stream(proto, sim, 0)
        for seq in (1, 2, 3):
            req = _freq_get(seq=seq)
            proto.send(req, sim.civ_port)
            assert _is_echo_of(await proto.recv(), req)
            assert _is_freq_reply(await proto.recv())

        # The session is released (close, no tracking clear) and a new
        # conninfo claims a new session: past numbering must not apply.
        close = bytearray(_openclose())
        close[0x15] = 0x00
        proto.send(bytes(close), sim.civ_port)
        # The close and the conninfo go to different sockets, so delivery
        # does not order them: a close handled after the new claim would
        # open a gap in the new session's numbering. Send the conninfo
        # only once the close has released the session.
        released = await asyncio.wait_for(sim.wait_session_released(), 5.0)
        # A client end (never a hold expiry).
        assert released in MockIcomRadio.CLIENT_END_REASONS, released
        proto.send(_conninfo(), sim.control_port)
        await proto.recv()

        # Numbering from 0 is served on the new session.
        await _open_stream(proto, sim, 0)
        req = _freq_get(seq=1)
        proto.send(req, sim.civ_port)
        assert _is_echo_of(await proto.recv(), req)
        assert _is_freq_reply(await proto.recv())
        assert sim.civ_gap_open is False
    finally:
        proto.close()
        await sim.stop()


# ---------------------------------------------------------------------------
# B1: paced rounds match the recorded rate, per window
# ---------------------------------------------------------------------------


def _close(seq: int) -> bytes:
    """Tracked OpenClose(close): same header as the open, close magic."""
    pkt = bytearray(_openclose(seq=seq))
    pkt[0x15] = 0x00
    return bytes(pkt)


class _ManualClock:
    """A hand-advanced clock driving the simulator's retransmit pacing.

    The simulator stamps and compares round times through its ``clock``
    attribute; freezing it here removes wall time from the pacing
    assertion below. Starts at an arbitrary nonzero base.
    """

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def _drain(client: _UdpClient, timeout: float = 0.05) -> list[bytes]:
    """Collect every packet that arrives before ``timeout`` runs dry."""
    out: list[bytes] = []
    while True:
        try:
            out.append(await client.recv(timeout=timeout))
        except TimeoutError:
            return out


async def _paced_sim(clock: _ManualClock) -> MockIcomRadio:
    """A started simulator whose rounds answer only to ``clock``.

    Stops the silent-client repeat loop, so every round below is
    packet-triggered and stamped with ``clock``. The fallback itself
    stays pinned by
    ``test_unfilled_gap_repeats_ranges_twice_per_round``. The caller
    must ``await sim.stop()``.
    """
    sim = MockIcomRadio(clock=clock)
    await sim.start()
    loop_task = sim._civ_gap_task
    sim._civ_gap_task = None
    if loop_task is not None:
        loop_task.cancel()
        try:
            await loop_task
        except (asyncio.CancelledError, Exception):
            pass
    return sim


async def _replay_rounds(window: str) -> tuple[int, list[float]]:
    """Drive one window's recorded c2r timeline against a fresh simulator.

    Returns the recorded round count (one per r2c retransmit row) and the
    simulator-clock time of each observed round. Client packets go out at
    their recorded offsets on a manual clock, so round spacing is measured
    on the simulator's clock, never wall time.
    """
    rows = _fixture_rows(window)
    script = [
        (row["t"], row["seq"], row["kind"])
        for row in rows
        if row["dir"] == "c2r"
        for _ in range(row.get("repeat", 1))
    ]
    recorded = sum(
        1
        for row in rows
        if row["dir"] == "r2c" and row["kind"].startswith("retransmit")
    )
    clock = _ManualClock()
    sim = await _paced_sim(clock)
    loop = asyncio.get_running_loop()
    proto = _UdpClient()
    await loop.create_datagram_endpoint(lambda: proto, local_addr=(_HOST, 0))
    try:
        pre = window == "gap_filled_by_idle"
        await _open_stream(proto, sim, 129 if pre else script[0][1] - 1)
        if pre:  # the window's last processed number before the gap opens
            req = _freq_get(seq=130)
            proto.send(req, sim.civ_port)
            assert _is_echo_of(await proto.recv(), req)
            assert _is_freq_reply(await proto.recv())
        base = script[0][0]
        starts: list[float] = []
        retransmits = 0
        for stamp, seq, kind in script:
            # The simulator processes this packet while the clock still
            # reads the step's time, so an observed round is stamped here.
            clock.now = 1000.0 + (stamp - base)
            before = sim.civ_retransmit_requests
            proto.send(
                _idle(seq) if kind == "idle" else _freq_get(seq=seq), sim.civ_port
            )
            for pkt in await _drain(proto):
                if _parse_retransmit(pkt) is not None:
                    retransmits += 1
            delta = sim.civ_retransmit_requests - before
            assert delta % 2 == 0, (window, delta)
            starts.extend([clock.now] * (delta // 2))
        assert retransmits == sim.civ_retransmit_requests, (window, retransmits)
    finally:
        proto.close()
        await sim.stop()
    assert len(starts) * 2 == retransmits, (window, retransmits)
    return recorded, starts


async def test_round_rate_matches_recording() -> None:
    """Each window's client timeline draws about its recorded rounds.

    Per window the observed round count is within ±20 % of the recorded
    one and no two rounds are closer than 70 ms — both measured on the
    simulator's injected manual clock, so a loaded runner cannot skew
    them. The tail pins row 143 @1.005 of gap_filled_by_idle: fills 131/133
    narrow the request to single 132: a packet 3 ms after that round
    draws no round, one 53 ms after it is still silent, while the next
    one past the pacing window draws a round.
    """
    for window in (
        "gap_lost_buffered",
        "gap_never_filled",
        "single_gap_filled_by_idle",
        "gap_filled_by_idle",
    ):
        recorded, starts = await _replay_rounds(window)
        assert abs(len(starts) - recorded) * 5 <= recorded, (window, len(starts))
        if len(starts) >= 2:
            gaps = [after - before for before, after in zip(starts, starts[1:])]
            assert min(gaps) >= 0.070, (window, min(gaps))

    clock = _ManualClock()
    sim = await _paced_sim(clock)
    loop = asyncio.get_running_loop()
    proto = _UdpClient()
    await loop.create_datagram_endpoint(lambda: proto, local_addr=(_HOST, 0))
    try:
        await _open_stream(proto, sim, 129)
        req = _freq_get(seq=130)
        proto.send(req, sim.civ_port)
        assert _is_echo_of(await proto.recv(), req)
        assert _is_freq_reply(await proto.recv())
        proto.send(_idle(134), sim.civ_port)
        pair = [await proto.recv() for _ in range(2)]
        assert all(_parse_retransmit(p) == ("ranges", [(131, 133)]) for p in pair)
        clock.advance(0.09)
        proto.send(_idle(131), sim.civ_port)  # in order: fills, no round
        proto.send(_idle(133), sim.civ_port)  # narrows to single 132: round
        pair = [await proto.recv() for _ in range(2)]
        assert all(_parse_retransmit(p) == ("single", 132) for p in pair)
        clock.advance(0.003)
        proto.send(_idle(135), sim.civ_port)  # ~3 ms after the round: silence
        assert await _drain(proto) == []
        clock.advance(0.05)  # ~53 ms after the round: still inside the window
        proto.send(_idle(136), sim.civ_port)
        assert await _drain(proto) == []
        clock.advance(0.1)
        proto.send(_idle(137), sim.civ_port)
        pair = [await proto.recv() for _ in range(2)]
        assert all(_parse_retransmit(p) == ("single", 132) for p in pair)
    finally:
        proto.close()
        await sim.stop()


async def test_tracked_openclose_close_consumes_its_number(
    server: MockIcomRadio, client: _UdpClient
) -> None:
    """Data 1-3 answered, tracked OpenClose(close) 4, data 5: answered.

    The close consumes its header number like any tracked packet, so 5
    arrives in order: no gap, no request. Without the gate 5 opens
    single 4 and is held forever.
    """
    await _open_stream(client, server, 0)
    for seq in (1, 2, 3):
        req = _freq_get(seq=seq)
        client.send(req, server.civ_port)
        assert _is_echo_of(await client.recv(), req)
        assert _is_freq_reply(await client.recv())
    client.send(_close(4), server.civ_port)
    req = _freq_get(seq=5)
    client.send(req, server.civ_port)
    assert _is_echo_of(await client.recv(), req)
    assert _is_freq_reply(await client.recv())
    assert server.civ_gap_open is False
    await _collect(client, 0.15)
    assert server.civ_retransmit_requests == 0
    assert await _collect(client, 0.3) == []


async def test_new_gap_never_remarks_held_numbers(
    server: MockIcomRadio, client: _UdpClient
) -> None:
    """Idle 141 after fills 131-133 requests only (135,139): 140 is held.

    Open 129, data 130, idle 134 opens ranges [[131,133]], idle 140 is
    held; once 131-133 fill in order, 141 opens a new gap that must skip
    the still-held 140. Before the fix the radio asked for (135,140).
    """
    await _open_stream(client, server, 129)
    req = _freq_get(seq=130)
    client.send(req, server.civ_port)
    assert _is_echo_of(await client.recv(), req)
    assert _is_freq_reply(await client.recv())
    client.send(_idle(134), server.civ_port)
    pair = [await client.recv() for _ in range(2)]
    assert all(_parse_retransmit(p) == ("ranges", [(131, 133)]) for p in pair)
    await asyncio.sleep(0.09)
    client.send(_idle(140), server.civ_port)
    pair = [await client.recv() for _ in range(2)]
    assert all(_parse_retransmit(p) == ("ranges", [(131, 133)]) for p in pair)
    for seq in (131, 132, 133):
        client.send(_idle(seq), server.civ_port)
    await asyncio.sleep(0.09)
    client.send(_idle(141), server.civ_port)
    pair = [await client.recv() for _ in range(2)]
    assert all(_parse_retransmit(p) == ("ranges", [(135, 139)]) for p in pair)
    assert server.civ_gap_open is True


# ---------------------------------------------------------------------------
# End to end: a dropped CI-V DATA packet is resent from the client buffer
# ---------------------------------------------------------------------------


async def test_dropped_civ_data_is_resent_from_buffer_and_read_completes() -> None:
    """With one client→radio CI-V packet lost, the simulator's retransmit
    request makes the production client resend from its buffer: the read
    completes (only the exact missing number unblocks the held packets)
    and the gap closes."""
    sim = MockIcomRadio()
    await sim.start()
    try:
        radio = IcomRadio(
            host="127.0.0.1",
            port=sim.control_port,
            username="testuser",
            password="testpass",
            model="IC-7610",
        )
        with fast_connect():
            await radio.connect()
        assert radio.connected
        plan = FaultPlan(civ_from_client=FaultRule(drop_probability=1.0, max_packets=1))
        sim.fault_plan = plan
        assert await asyncio.wait_for(radio.get_freq(), timeout=10.0) == 14_074_000
        assert plan.civ_from_client.dropped == 1
        assert sim.civ_retransmit_requests >= 2
        assert sim.civ_gap_open is False
        await radio.disconnect()
    finally:
        await sim.stop()
