"""Wire-level tests: real MockIcomRadio + a plain UDP client.

These tests start the actual simulator on ephemeral loopback ports and talk
to it with a bare asyncio datagram client — no production code involved —
so drop/duplicate/corrupt/truncate/reorder and the reboot/keepalive-silence
events are observed on the wire, exactly as a real client would see them.
"""

import asyncio
import struct
import time

import pytest

from rigplane.testing.timing import VirtualClock, await_until
from rigplane_testkit.icom import FaultPlan, FaultRule, MockIcomRadio
from rigplane_testkit.icom import simulator as simulator_module

_HOST = "127.0.0.1"
_CLIENT_ID = 0x11223344

# Packet type codes (mirrors of the wire constants the simulator speaks).
_PT_DATA = 0x00
_PT_ARE_YOU_THERE = 0x03
_PT_I_AM_HERE = 0x04
_PT_PING = 0x07

_ERR_PREV_SESSION_ACTIVE = 0xFFFFFFFF


# ---------------------------------------------------------------------------
# Plain UDP client
# ---------------------------------------------------------------------------


class _UdpClient(asyncio.DatagramProtocol):
    """Bare datagram client: what the ports it talks to send lands in ``queue``.

    A datagram from any other port is dropped: under xdist a simulator in
    another worker can still be sending (retransmit rounds to a client it
    let die, an audio stream) to a client port the OS handed this client
    again. A port counts once ``send`` addressed it, or ``expect_from``
    names it for a stream the simulator starts on its own.
    """

    def __init__(self) -> None:
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.transport: asyncio.DatagramTransport | None = None
        self._peers: set[int] = set()

    def connection_made(self, transport) -> None:  # type: ignore[override]
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        if addr[0] == _HOST and addr[1] in self._peers:
            self.queue.put_nowait(data)

    def expect_from(self, port: int) -> None:
        """Accept datagrams from ``port`` without sending to it first."""
        self._peers.add(port)

    def send(self, data: bytes, port: int) -> None:
        assert self.transport is not None
        self._peers.add(port)
        self.transport.sendto(data, (_HOST, port))

    async def recv(self, timeout: float = 2.0) -> bytes:
        return await asyncio.wait_for(self.queue.get(), timeout)

    async def expect_silence(self, duration: float = 0.3) -> None:
        try:
            data = await asyncio.wait_for(self.queue.get(), duration)
        except TimeoutError:
            return
        raise AssertionError(f"expected silence, received {len(data)} bytes")

    def close(self) -> None:
        if self.transport is not None:
            self.transport.close()
            self.transport = None


# ---------------------------------------------------------------------------
# Minimal wire packet builders (client side of the Icom LAN protocol)
# ---------------------------------------------------------------------------


def _header(size: int, ptype: int, seq: int = 0) -> bytearray:
    pkt = bytearray(size)
    struct.pack_into("<I", pkt, 0x00, size)
    struct.pack_into("<H", pkt, 0x04, ptype)
    struct.pack_into("<H", pkt, 0x06, seq)
    struct.pack_into("<I", pkt, 0x08, _CLIENT_ID)
    return pkt


def _ayt() -> bytes:
    return bytes(_header(0x10, _PT_ARE_YOU_THERE))


def _ping(seq: int = 7, stamp: bytes = b"\x01\x02\x03\x04") -> bytes:
    pkt = _header(0x15, _PT_PING, seq=seq)
    pkt[0x10] = 0x00  # request flag
    pkt[0x11:0x15] = stamp  # timestamp to echo
    return bytes(pkt)


def _login() -> bytes:
    pkt = _header(0x80, _PT_DATA)
    struct.pack_into("<H", pkt, 0x1A, 0x0001)  # token request
    return bytes(pkt)


def _conninfo(token: int = 0) -> bytes:
    """Client conninfo in the production layout (``core/auth.py``:
    ``build_conninfo_packet``): the rx/tx codec and sample-rate fields the
    production client always sends — rx codec at 0x72, tx codec at 0x73,
    BE u32 rx/tx sample rates at 0x74/0x78, at the IC-7610 profile's legs
    (``rigs/ic7610.toml``: rx PCM_2CH_16BIT, tx PCM_1CH_16BIT, 48 kHz)."""
    pkt = _header(0x90, _PT_DATA)
    pkt[0x15] = 0x03  # requesttype: client conninfo
    struct.pack_into("<I", pkt, 0x1C, token)
    pkt[0x72] = 0x10  # rx codec: AudioCodec.PCM_2CH_16BIT
    pkt[0x73] = 0x04  # tx codec: AudioCodec.PCM_1CH_16BIT
    struct.pack_into(">I", pkt, 0x74, 48000)  # rx sample rate
    struct.pack_into(">I", pkt, 0x78, 48000)  # tx sample rate
    return bytes(pkt)


def _bare_conninfo(token: int = 0) -> bytes:
    """A conninfo with the codec/rate fields left zero — never sent by a
    real client; pins the "no format learned" handling."""
    pkt = _header(0x90, _PT_DATA)
    pkt[0x15] = 0x03  # requesttype: client conninfo
    struct.pack_into("<I", pkt, 0x1C, token)
    return bytes(pkt)


def _conninfo_tx_format(*, tx_codec: int, tx_sample_rate: int, token: int = 0) -> bytes:
    """A production-layout conninfo with an explicit TX codec/rate (e.g. a
    Core client negotiating ``audio_sample_rate=16000``)."""
    pkt = bytearray(_conninfo(token))
    pkt[0x73] = tx_codec
    struct.pack_into(">I", pkt, 0x78, tx_sample_rate)
    return bytes(pkt)


def _renew() -> bytes:
    pkt = _header(0x40, _PT_DATA)
    pkt[0x15] = 0x05  # requesttype: token renew
    return bytes(pkt)


def _freq_get(seq: int = 1) -> bytes:
    """CI-V 'get frequency' (0x03) wrapped in a DATA header for the civ port."""
    frame = b"\xfe\xfe\x98\xe0\x03\xfd"
    pkt = _header(0x15 + len(frame), _PT_DATA, seq=seq)
    pkt[0x10] = 0xC1
    struct.pack_into("<H", pkt, 0x11, len(frame))
    pkt[0x15:] = frame
    return bytes(pkt)


def _openclose(seq: int = 0) -> bytes:
    """OpenClose(open) on the CI-V port — starts the client's data stream.

    A real client sends it through ``IcomTransport.send_tracked``, so it
    carries a header sequence number like any tracked packet.
    """
    pkt = _header(0x16, _PT_DATA, seq=seq)
    pkt[0x15] = 0x04  # open_stream
    return bytes(pkt)


def _is_freq_reply(pkt: bytes) -> bool:
    return len(pkt) > 0x1A and pkt[0x15:0x17] == b"\xfe\xfe" and pkt[0x19] == 0x03


async def _recv_reply(
    client: _UdpClient, request: bytes, timeout: float = 2.0
) -> bytes:
    """Read the radio's reply to ``request``, skipping its LAN CI-V echo.

    ``MockIcomRadio`` echoes every CI-V request back immediately before the
    reply, like the recorded IC-7610 on the LAN CI-V port; raw-UDP tests that
    want "the reply" skip that echo here.
    """
    while True:
        pkt = await client.recv(timeout)
        if not _is_echo_of(pkt, request):
            return pkt


def _scope_simulator_time(monkeypatch: pytest.MonkeyPatch, clock: VirtualClock) -> None:
    """Drive the simulator's own ``time.monotonic`` reads from ``clock``.

    Reboot and keepalive-silence windows are scheduled with
    ``loop.call_later`` (which follows the installed virtual loop time) but
    their edges are stamped and compared with the simulator module's own
    ``time.monotonic``. Scoping only that ``time`` view keeps the
    simulator's ``asyncio.sleep`` background loops on real loop timers
    instead of jumping the clock from inside ``sleep`` — the same split the
    sibling ``test_simulator_events.py`` reboot test uses.
    """
    clock.scope_to(monkeypatch, simulator_module)
    monkeypatch.setattr(simulator_module, "asyncio", asyncio)


_EVENT_TIMEOUT_S = 5.0  # real-time bound for a stuck run, not the expected wait


async def _recv_event(client: _UdpClient, description: str) -> bytes:
    """Wait for the next datagram as a real event (shared ``await_until``).

    ``recv``'s ``wait_for`` deadline runs on the virtual loop clock once the
    virtual clock is installed, so a missing reply would hang until the 30 s
    watchdog; this waits on real time with a named bound instead.
    """
    await await_until(
        lambda: not client.queue.empty(),
        timeout=_EVENT_TIMEOUT_S,
        description=description,
    )
    return client.queue.get_nowait()


async def _recv_reply_event(
    client: _UdpClient, request: bytes, description: str
) -> bytes:
    """``_recv_reply`` over real-event waits: skip the LAN CI-V echo."""
    while True:
        pkt = await _recv_event(client, description)
        if not _is_echo_of(pkt, request):
            return pkt


def _watch_ingress(
    monkeypatch: pytest.MonkeyPatch, server: MockIcomRadio
) -> dict[str, int]:
    """Count datagrams the simulator loop has taken from each socket.

    Test-only observation of the harness mock (its code is untouched): the
    funnel ``MockIcomRadio._on_packet`` runs on the simulator loop and, with
    no fault plan installed, processes each datagram synchronously down to
    the reply's ``sendto``. Once the count for a probe has moved, the probe
    was handled and any reply to it is already in the kernel on its way back.
    """
    ingress = {"ctrl": 0, "civ": 0, "audio": 0}
    taken = server._on_packet

    def counted(data: bytes, addr, label: str, proto) -> None:
        try:
            taken(data, addr, label, proto)
        finally:
            ingress[label] = ingress.get(label, 0) + 1

    monkeypatch.setattr(server, "_on_packet", counted)
    return ingress


async def _send_probe(
    client: _UdpClient,
    ingress: dict[str, int],
    data: bytes,
    port: int,
    label: str,
    description: str,
) -> None:
    """Send one probe and wait (a real event) until the simulator took it.

    Polling never advances the installed virtual clock, so the phase the
    probe was sent in still holds when this returns: a silence observation
    started afterwards covers the probe's whole response window instead of
    racing its kernel delivery.
    """
    before = ingress[label]
    client.send(data, port)
    await await_until(
        lambda: ingress[label] > before,
        timeout=_EVENT_TIMEOUT_S,
        description=description,
    )


async def _settle_real_io(rounds: int = 4) -> None:
    """Pump real socket I/O without moving the virtual clock.

    ``await_until`` on a virtual loop parks on real time between loop turns,
    so a few never-true polls give the kernel a real moment to deliver a
    datagram the simulator already sent. Uses only the shared wait: no sleeps
    or timeouts are authored here.
    """
    seen = 0

    def _turn() -> bool:
        nonlocal seen
        seen += 1
        return seen > rounds

    await await_until(
        _turn, timeout=_EVENT_TIMEOUT_S, description="real socket I/O to settle"
    )


async def _expect_silence_on_clock(
    client: _UdpClient, clock: VirtualClock, duration: float = 0.3
) -> None:
    """``expect_silence`` on a virtual loop.

    The ``wait_for`` inside ``expect_silence`` only fires when the clock
    moves, so advance exactly the watched duration while it watches: a
    stray datagram still fails the assertion, and nothing else observes
    more or less silence than the wall-clock version did. Callers first
    establish via ``_send_probe`` that the simulator took the probe, so the
    watched window covers its response. Afterwards a real I/O barrier gives
    a reply sent just before (or during) the elapse a real moment to land,
    and anything arriving that late still fails the silence verdict instead
    of reaching a later receive or a closed socket unobserved.
    """
    probe = asyncio.ensure_future(client.expect_silence(duration))
    await clock.elapse(duration)
    await probe
    await _settle_real_io()
    late = []
    while not client.queue.empty():
        late.append(client.queue.get_nowait())
    assert not late, f"expected silence, received {len(late)} late datagram(s)"


def _is_echo_of(pkt: bytes, request: bytes) -> bool:
    """The radio's LAN echo of ``request``: the same CI-V bytes in a type-0
    datagram numbered in the radio's own sequence (``retransmit_gaps.jsonl``:
    the echo and the reply carry consecutive radio numbers, MOR-4205)."""
    return (
        len(pkt) == len(request)
        and pkt[4:6] == request[4:6]
        and pkt[0x15:] == request[0x15:]
    )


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


# ---------------------------------------------------------------------------
# Baseline
# ---------------------------------------------------------------------------


async def test_udp_client_drops_datagrams_from_ports_it_never_addressed(client):
    # A stray from another worker's simulator: a port this client never sent to.
    client.datagram_received(b"stray", (_HOST, 40_001))
    assert client.queue.empty()
    client.send(b"hello", 40_002)  # addressing a port admits what it sends back
    client.datagram_received(b"reply", (_HOST, 40_002))
    client.datagram_received(b"other host", ("127.0.0.2", 40_002))
    client.expect_from(40_003)  # a stream the simulator starts on its own
    client.datagram_received(b"stream", (_HOST, 40_003))
    assert [client.queue.get_nowait() for _ in range(client.queue.qsize())] == [
        b"reply",
        b"stream",
    ]


async def test_no_plan_behaves_as_before(server, client):
    request = _freq_get()
    client.send(request, server.civ_port)
    reply = await _recv_reply(client, request)
    assert _is_freq_reply(reply)


async def test_unsolicited_frequency_uses_transceive_opcode(client: _UdpClient) -> None:
    sim = MockIcomRadio(unsolicited_civ=True)
    await sim.start()
    try:
        client.send(_openclose(seq=1), sim.civ_port)
        async with asyncio.timeout(5.0):
            while True:
                frame = (await client.recv(timeout=5.0))[0x15:]
                if len(frame) == 11:  # five frequency bytes after the CI-V header
                    break
        assert frame[:5] == bytes.fromhex("FEFE009800")
    finally:
        await sim.stop()


async def test_echo_precedes_every_reply_by_default(server, client):
    """The LAN CI-V echo: the request's CI-V frame comes back first, the
    reply second (recorded IC-7610 behaviour; the conformance suite replays
    all recorded requests against this)."""
    request = _freq_get()
    client.send(request, server.civ_port)
    assert _is_echo_of(await client.recv(), request)
    assert _is_freq_reply(await client.recv())

    server.lan_civ_echo = False
    client.send(request, server.civ_port)
    assert _is_freq_reply(await client.recv())


# ---------------------------------------------------------------------------
# Fault plan on the wire (radio → client unless noted)
# ---------------------------------------------------------------------------


async def test_drop_bounded_to_next_packet(server, client):
    """'Lose the next civ reply': the first answer vanishes, the second lands."""
    server.lan_civ_echo = False  # drop the reply itself, not its echo
    server.fault_plan = FaultPlan(
        civ_to_client=FaultRule(drop_probability=1.0, max_packets=1)
    )
    client.send(_freq_get(), server.civ_port)
    await client.expect_silence(0.3)
    client.send(_freq_get(), server.civ_port)
    assert _is_freq_reply(await client.recv())
    assert server.fault_plan.civ_to_client.dropped == 1


async def test_duplicate_sends_two_identical_copies(server, client):
    server.lan_civ_echo = False  # duplicate the reply itself, not its echo
    server.fault_plan = FaultPlan(
        civ_to_client=FaultRule(duplicate_probability=1.0, duplicate_delay_s=0.05)
    )
    request = _freq_get()
    client.send(request, server.civ_port)
    first = await _recv_reply(client, request)
    second = await client.recv()
    assert _is_freq_reply(first)
    assert first == second


async def test_corrupt_flips_bytes_on_the_wire(server, client):
    # Flip every byte of the reply (corrupt_bytes above the packet length):
    # the length header no longer matches the datagram size.
    server.lan_civ_echo = False  # corrupt the reply itself, not its echo
    server.fault_plan = FaultPlan(
        civ_to_client=FaultRule(corrupt_probability=1.0, corrupt_bytes=64)
    )
    client.send(_freq_get(), server.civ_port)
    reply = await client.recv()
    assert struct.unpack_from("<I", reply, 0)[0] != len(reply)


async def test_truncate_cuts_reply_on_the_wire(server, client):
    server.lan_civ_echo = False  # truncate the reply itself, not its echo
    server.fault_plan = FaultPlan(
        civ_to_client=FaultRule(truncate_probability=1.0, truncate_to=6)
    )
    client.send(_freq_get(), server.civ_port)
    reply = await client.recv()
    assert len(reply) == 6


async def test_reorder_permutes_replies(server, client):
    server.lan_civ_echo = False  # permute three replies, not echo+reply pairs
    server.fault_plan = FaultPlan(civ_to_client=FaultRule(reorder_window=3))
    for seq in (1, 2, 3):
        client.send(_freq_get(seq=seq), server.civ_port)
    replies = [await client.recv() for _ in range(3)]
    seqs = [struct.unpack_from("<H", r, 0x06)[0] for r in replies]
    assert sorted(seqs) == [1, 2, 3]  # nothing lost
    # and permuted: the per-stream RNG (seed 0xC0FFEE, civ:to_client) shuffles
    # [1, 2, 3] to [3, 2, 1]
    assert seqs != [1, 2, 3]


@pytest.mark.parametrize("direction", ["to_client", "from_client"])
async def test_reorder_flush_releases_held_burst_on_idle(server, client, direction):
    """A single request can never fill a reorder_window=4 rule: the reply
    only arrives because MockIcomRadio._arm_reorder_flush fires the idle
    flush after FaultRule.reorder_flush_s seconds."""
    rule = FaultRule(reorder_window=4, reorder_flush_s=0.05)
    server.fault_plan = FaultPlan(**{f"civ_{direction}": rule})
    request = _freq_get()
    client.send(request, server.civ_port)
    assert _is_freq_reply(await _recv_reply(client, request, timeout=1.0))
    assert rule.held == 0


async def test_inbound_drop_silences_the_server(server, client):
    """client → radio direction: dropped requests get no answer at all."""
    server.fault_plan = FaultPlan(control_from_client=FaultRule(drop_probability=1.0))
    client.send(_ayt(), server.control_port)
    await client.expect_silence(0.3)
    # Clearing the plan restores normal behaviour.
    server.fault_plan = None
    client.send(_ayt(), server.control_port)
    reply = await client.recv()
    assert struct.unpack_from("<H", reply, 4)[0] == _PT_I_AM_HERE


# ---------------------------------------------------------------------------
# Scheduled events
# ---------------------------------------------------------------------------


@pytest.mark.timeout(30)
async def test_reboot_drops_session_then_busy_then_recovers(
    server, client, virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
):
    _scope_simulator_time(monkeypatch, virtual_clock)
    ingress = _watch_ingress(monkeypatch, server)
    # Phase 1 — clean login and conninfo before the reboot.
    client.send(_login(), server.control_port)
    login1 = await _recv_event(client, "the pre-reboot login reply")
    assert len(login1) == 0x60
    assert struct.unpack_from("<I", login1, 0x30)[0] == 0  # error OK
    token1 = struct.unpack_from("<I", login1, 0x1C)[0]
    client.send(_conninfo(), server.control_port)
    status = await _recv_event(client, "the pre-reboot conninfo status")
    assert struct.unpack_from(">H", status, 0x42)[0] == server.civ_port

    # Reboot: down [+0.2, +1.6], busy [+1.6, +2.8] — every probe below keeps
    # a ≥0.5 s margin from the window edge it exercises.
    server.reboot(at=0.2, down_for=1.4, busy_for=1.2)
    t0 = virtual_clock()

    # Phase 2 — powered off: discovery goes unanswered. Probe at +0.75; the
    # 0.3 s silence observation ends at +1.05, still ≥0.5 s inside the window.
    await virtual_clock.elapse(0.75)
    await _send_probe(
        client,
        ingress,
        _ayt(),
        server.control_port,
        "ctrl",
        "the simulator taking the down-window discovery probe",
    )
    await _expect_silence_on_clock(client, virtual_clock)

    # Phase 3 — busy window: conninfo rejected previous-session-active.
    await virtual_clock.elapse(max(0.0, 2.2 - (virtual_clock() - t0)))
    client.send(_conninfo(), server.control_port)
    busy = await _recv_event(client, "the busy-window conninfo reject")
    assert struct.unpack_from("<I", busy, 0x30)[0] == _ERR_PREV_SESSION_ACTIVE
    assert struct.unpack_from(">H", busy, 0x42)[0] == 0

    # Phase 4 — recovered: fresh conninfo and a login with a rotated token.
    await virtual_clock.elapse(max(0.0, 3.3 - (virtual_clock() - t0)))
    client.send(_conninfo(), server.control_port)
    status2 = await _recv_event(client, "the recovered conninfo status")
    assert struct.unpack_from("<I", status2, 0x30)[0] == 0
    assert struct.unpack_from(">H", status2, 0x42)[0] == server.civ_port
    client.send(_login(), server.control_port)
    login2 = await _recv_event(client, "the post-reboot login reply")
    token2 = struct.unpack_from("<I", login2, 0x1C)[0]
    assert token2 != token1
    assert server.reboot_count == 1


@pytest.mark.timeout(30)
async def test_keepalive_silence_stops_ping_replies_but_keeps_receiving(
    server,
    client,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
):
    _scope_simulator_time(monkeypatch, virtual_clock)
    ingress = _watch_ingress(monkeypatch, server)
    # Baseline: pings are answered (ptype 0x07, reply flag 0x01).
    client.send(_ping(), server.control_port)
    reply = await _recv_event(client, "the baseline ping reply")
    assert struct.unpack_from("<H", reply, 4)[0] == _PT_PING
    assert reply[0x10] == 0x01

    # Silence window [+0.2, +1.8]: pings received but never answered. Probes
    # below keep a ≥0.5 s margin from both window edges.
    server.keepalive_silence(at=0.2, for_seconds=1.6)
    t0 = virtual_clock()
    await virtual_clock.elapse(0.7)

    # Still receiving: discovery is answered inside the silence window.
    client.send(_ayt(), server.control_port)
    discovery = await _recv_event(client, "the in-window discovery reply")
    assert struct.unpack_from("<H", discovery, 4)[0] == _PT_I_AM_HERE

    # But ping replies are suppressed (observation ends ~+1.0, margin 0.8 s).
    # The post-window recovery ping below carries its own sequence number and
    # timestamp, so a late reply to this probe cannot masquerade as recovery:
    # its bytes would fail the identity assertions there.
    await _send_probe(
        client,
        ingress,
        _ping(),
        server.control_port,
        "ctrl",
        "the simulator taking the silence-window ping",
    )
    await _expect_silence_on_clock(client, virtual_clock)

    # After the window, pings are answered again (+2.3, 0.5 s past the edge).
    await virtual_clock.elapse(max(0.0, 2.3 - (virtual_clock() - t0)))
    client.send(_ping(seq=8, stamp=b"\x05\x06\x07\x08"), server.control_port)
    reply = await _recv_event(client, "the post-window ping reply")
    assert struct.unpack_from("<H", reply, 4)[0] == _PT_PING
    assert reply[0x10] == 0x01
    assert struct.unpack_from("<H", reply, 6)[0] == 8
    assert reply[0x11:0x15] == b"\x05\x06\x07\x08"


@pytest.mark.timeout(30)
async def test_reboot_fences_stale_client_until_fresh_open(
    server, client, virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
):
    """After a reboot the radio shuts out the pre-reboot client: its CI-V data
    and pings get silence until it completes a fresh OpenClose(open)."""
    _scope_simulator_time(monkeypatch, virtual_clock)
    ingress = _watch_ingress(monkeypatch, server)
    # Log in, open the data port, and confirm the client is served.
    client.send(_login(), server.control_port)
    await _recv_event(client, "the pre-reboot login reply")
    client.send(_conninfo(), server.control_port)
    await _recv_event(client, "the pre-reboot conninfo status")
    client.send(_openclose(), server.civ_port)
    await _recv_event(client, "the unsolicited CI-V frame on open")
    request = _freq_get()
    client.send(request, server.civ_port)
    assert _is_freq_reply(
        await _recv_reply_event(client, request, "the pre-reboot frequency reply")
    )

    # Reboot: down [+0.2, +0.8], busy [+0.8, +1.6].
    server.reboot(at=0.2, down_for=0.6, busy_for=0.8)
    t0 = virtual_clock()

    # The radio is back (probe at +1.3: 0.5 s past the down window), but the
    # stale client is fenced — CI-V data and pings are ignored.
    await virtual_clock.elapse(max(0.0, 1.3 - (virtual_clock() - t0)))
    await _send_probe(
        client,
        ingress,
        _ping(),
        server.civ_port,
        "civ",
        "the simulator taking the fenced CI-V ping",
    )
    fenced_request = _freq_get()
    await _send_probe(
        client,
        ingress,
        fenced_request,
        server.civ_port,
        "civ",
        "the simulator taking the fenced CI-V request",
    )
    await _expect_silence_on_clock(client, virtual_clock)

    # A fresh login from a new client succeeds and is served (probe at +2.1:
    # 0.5 s past the busy window ending at +1.6).
    fresh = _UdpClient()
    await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: fresh, local_addr=(_HOST, 0)
    )
    try:
        await virtual_clock.elapse(max(0.0, 2.1 - (virtual_clock() - t0)))
        fresh.send(_login(), server.control_port)
        login = await _recv_event(fresh, "the fresh login reply")
        assert struct.unpack_from("<I", login, 0x30)[0] == 0
        fresh.send(_conninfo(), server.control_port)
        status = await _recv_event(fresh, "the fresh conninfo status")
        assert struct.unpack_from(">H", status, 0x42)[0] == server.civ_port
        fresh.send(_openclose(), server.civ_port)
        await _recv_event(fresh, "the fresh unsolicited CI-V frame on open")
        fresh_request = _freq_get()
        fresh.send(fresh_request, server.civ_port)
        assert _is_freq_reply(
            await _recv_reply_event(fresh, fresh_request, "the fresh frequency reply")
        )
        # ...while the stale client is still fenced.
        await _send_probe(
            client,
            ingress,
            _freq_get(),
            server.civ_port,
            "civ",
            "the simulator taking the still-fenced CI-V request",
        )
        await _expect_silence_on_clock(client, virtual_clock)
    finally:
        fresh.close()


@pytest.mark.timeout(30)
async def test_reboot_ignores_control_packets_carrying_the_old_token(
    server, client, virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
):
    """After a reboot a conninfo carrying the pre-reboot token gets no answer,
    while the same conninfo carrying the token from a fresh login is served."""
    _scope_simulator_time(monkeypatch, virtual_clock)
    ingress = _watch_ingress(monkeypatch, server)
    client.send(_login(), server.control_port)
    old_token = struct.unpack_from(
        "<I", await _recv_event(client, "the pre-reboot login reply"), 0x1C
    )[0]

    # Reboot: down [+0.1, +0.4], no busy window.
    server.reboot(at=0.1, down_for=0.3, busy_for=0.0)
    await virtual_clock.elapse(0.9)

    await _send_probe(
        client,
        ingress,
        _conninfo(old_token),
        server.control_port,
        "ctrl",
        "the simulator taking the old-token conninfo",
    )
    await _expect_silence_on_clock(client, virtual_clock)

    client.send(_login(), server.control_port)
    new_token = struct.unpack_from(
        "<I", await _recv_event(client, "the post-reboot login reply"), 0x1C
    )[0]
    assert new_token != old_token
    client.send(_conninfo(new_token), server.control_port)
    status = await _recv_event(client, "the fresh-token conninfo status")
    assert struct.unpack_from(">H", status, 0x42)[0] == server.civ_port


async def test_token_renew_reply_swaps_endpoint_ids(server, client):
    """The 0x40/0x05 renew answer carries the radio id as sender and the
    client id as receiver (pinned by the reply bytes below)."""
    client.send(_renew(), server.control_port)
    reply = await client.recv()
    assert len(reply) == 0x40
    assert reply[0x15] == 0x05
    assert struct.unpack_from("<I", reply, 0x08)[0] == server.radio_id
    assert struct.unpack_from("<I", reply, 0x0C)[0] == _CLIENT_ID


@pytest.mark.realtime(reason="measures a real loop-timer delay on the wire")
async def test_configured_delay_applies_once_end_to_end(server, client):
    """One configured CI-V delay, end to end: the reply lands ~delay late.

    The delay is the shared outbound rule's own emission — not a second
    queue on top of the inherited dispatch delay, which stacked the same
    configured value twice.
    """
    server.lan_civ_echo = False  # time the reply itself, not its echo
    server.fault_plan = FaultPlan(
        civ_to_client=FaultRule(delay_s=0.2, preserve_order=True)
    )
    started = time.monotonic()
    client.send(_freq_get(), server.civ_port)
    reply = await client.recv()
    elapsed = time.monotonic() - started
    assert _is_freq_reply(reply)
    assert elapsed >= 0.2, "the configured delay must apply"
    assert elapsed < 0.35, f"one delay, not two: {elapsed:.3f}s for delay_s=0.2"


@pytest.mark.realtime(reason="measures a real control-port round trip on the wire")
async def test_civ_delay_leaves_control_traffic_untouched(server, client):
    """A CI-V outbound delay never slows the control port.

    The old per-harness queue delayed request dispatch for every label, so
    control traffic paid the CI-V latency too. The shared plan is per
    (port, direction): control rules stay noop here.
    """
    server.fault_plan = FaultPlan(
        civ_to_client=FaultRule(delay_s=0.3, preserve_order=True)
    )
    assert server.fault_plan.is_noop("control", "to_client")
    assert server.fault_plan.is_noop("control", "from_client")
    started = time.monotonic()
    client.send(_ping(), server.control_port)
    await client.recv()
    assert time.monotonic() - started < 0.15


async def test_delayed_burst_schedules_one_timer_per_packet(server, client):
    """Bounded scheduled work: jittered delay orders but never multiplies.

    Every delayed packet schedules exactly one loop timer; nothing chains
    a second pump behind it, and the burst drains in send order with the
    reorder buffer empty at the end.
    """
    server.lan_civ_echo = False  # count replies, not echo+reply pairs
    rule = FaultRule(delay_s=0.05, jitter_s=0.05, preserve_order=True)
    server.fault_plan = FaultPlan(civ_to_client=rule, seed=0xC0FFEE)
    loop = asyncio.get_running_loop()
    real_call_at = loop.call_at
    scheduled = 0

    def counting_call_at(when, callback, *args, **kwargs):
        nonlocal scheduled
        if callback == server._deliver_planned:
            scheduled += 1
        return real_call_at(when, callback, *args, **kwargs)

    count = 30
    loop.call_at = counting_call_at  # type: ignore[method-assign]
    try:
        for seq in range(1, count + 1):
            client.send(_freq_get(seq=seq), server.civ_port)
        replies = [await client.recv(timeout=5.0) for _ in range(count)]
    finally:
        loop.call_at = real_call_at  # type: ignore[method-assign]
    assert all(_is_freq_reply(reply) for reply in replies)
    assert [struct.unpack_from("<H", reply, 0x06)[0] for reply in replies] == list(
        range(1, count + 1)
    ), "jitter delays but never reorders"
    assert scheduled == count, f"one timer per delayed packet, got {scheduled}"
    assert rule.held == 0
    await client.expect_silence(0.3)


@pytest.mark.realtime(reason="simulates a real scheduling stall on the loop thread")
async def test_preserve_order_survives_a_stall_between_decision_and_timer(
    server, client
):
    """A pause after the plan's clock read must not reorder the burst.

    ``preserve_order`` spaces the per-packet due times by 100 microseconds.
    On a loaded host the loop thread can be descheduled for longer than that
    between the plan reading the clock and the timer being armed. If the
    timer is armed with a *relative* delay, that pause shifts the packet's
    real fire time past its successor's and the burst arrives shuffled
    (seen on CI as ...14,16,15,17...). Simulate the pause on every other
    packet: the due times the plan chose must be the times the loop uses.
    """
    server.lan_civ_echo = False
    rule = FaultRule(delay_s=0.05, jitter_s=0.05, preserve_order=True)
    plan = FaultPlan(civ_to_client=rule, seed=0xC0FFEE)
    server.fault_plan = plan
    real_decide = plan.decide
    calls = 0

    def decide_then_stall(*args, **kwargs):
        nonlocal calls
        result = real_decide(*args, **kwargs)
        calls += 1
        if calls % 2:  # a 1 ms descheduling right after the clock read
            stall_until = time.monotonic() + 0.001
            while time.monotonic() < stall_until:
                pass
        return result

    plan.decide = decide_then_stall  # type: ignore[method-assign]
    count = 30
    for seq in range(1, count + 1):
        client.send(_freq_get(seq=seq), server.civ_port)
    replies = [await client.recv(timeout=5.0) for _ in range(count)]
    assert [struct.unpack_from("<H", reply, 0x06)[0] for reply in replies] == list(
        range(1, count + 1)
    ), "a stall after the decision clock-read must not reorder the burst"
