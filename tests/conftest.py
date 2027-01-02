"""Shared test fixtures for rigplane tests."""

from __future__ import annotations

import os as _os

_os.environ.setdefault("RIGPLANE_DISABLE_DIAGNOSTIC_LOGGING", "1")
del _os

# MOR-4075: refuse new tests that depend on the real clock (see the plugin's docstring).
# MOR-4373: "pytester" runs child pytest processes for the shard-plugin tests.
pytest_plugins = [
    "rigplane_testkit.ports",
    "rigplane_testkit.realtime_guard",
    # MOR-4333: a test that leaks a connected Radio fails itself, not a neighbour.
    "rigplane_testkit.leaked_radio_guard",
    "pytester",
]

import contextlib  # noqa: E402
import functools  # noqa: E402
import socket  # noqa: E402
import struct  # noqa: E402
from collections.abc import AsyncGenerator, Iterator  # noqa: E402
from functools import partialmethod  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

import pytest  # noqa: E402

from rigplane.radio import IcomRadio  # noqa: TID251, E402
from rigplane.core.transport import PING_PERIOD, IcomTransport  # noqa: E402
from rigplane.types import HEADER_SIZE, PacketType  # noqa: E402
from rigplane.runtime.scope_session import ScopeSession  # noqa: TID251, E402

from _helpers import observe_selected_receiver  # noqa: E402
from _perf_helpers import fast_connect  # noqa: E402
from mock_server import MockIcomRadio  # noqa: E402

from _caps import FULL_ICOM_CAPS as FULL_ICOM_CAPS  # noqa: F401, E402 — re-export
from rigplane.testing.timing import VirtualClock  # noqa: E402

_HEADER_FMT = "<IHHII"


@pytest.fixture
def control_packet() -> bytes:
    """A minimal 0x10-byte control packet (type=0x01, seq=0)."""
    return struct.pack(
        _HEADER_FMT, HEADER_SIZE, PacketType.CONTROL, 0, 0x12345678, 0x9ABCDEF0
    )


@pytest.fixture
def ping_packet() -> bytes:
    """A 0x15-byte ping packet (type=0x07)."""
    header = struct.pack(_HEADER_FMT, 0x15, PacketType.PING, 42, 0xAABBCCDD, 0x11223344)
    payload = b"\x00" + struct.pack("<I", 12345)  # reply=0, time=12345
    return header + payload


@pytest.fixture
def data_packet_with_civ() -> bytes:
    """A data packet (type=0x00) carrying a small CI-V payload."""
    civ_payload = bytes([0xFE, 0xFE, 0x94, 0xE0, 0x03, 0xFD])  # Read freq command
    inner = b"\x00" + struct.pack("<HH", len(civ_payload), 1)  # reply, datalen, sendseq
    header = struct.pack(
        _HEADER_FMT,
        HEADER_SIZE + len(inner) + len(civ_payload),
        PacketType.DATA,
        5,
        0x01,
        0x02,
    )
    return header + inner + civ_payload


class FakeRadio:
    """Mock Icom radio that responds to UDP packets.

    Simulates the radio side of the protocol for testing handshake
    and packet exchange without real hardware.
    """

    def __init__(self, radio_id: int = 0xDEADBEEF) -> None:
        self.radio_id = radio_id
        self.received: list[bytes] = []
        self.token: int = 0x12345678
        self.tok_request: int = 0

    def handle(self, data: bytes) -> bytes | None:
        """Process an incoming packet and return a response (or None).

        Args:
            data: Raw packet bytes from the client.

        Returns:
            Response bytes or None if no response needed.
        """
        self.received.append(data)
        if len(data) < HEADER_SIZE:
            return None

        ptype = struct.unpack_from("<H", data, 4)[0]
        sender_id = struct.unpack_from("<I", data, 8)[0]

        # "Are you there" (type=0x03) -> respond with "I am here" (type=0x04)
        if len(data) == 0x10 and ptype == 0x03:
            return self._control_response(sender_id, ptype=0x04)

        # "Are you ready" (type=0x06) -> respond with "I am ready" (type=0x06)
        if len(data) == 0x10 and ptype == 0x06:
            return self._control_response(sender_id, ptype=0x06)

        # Login packet (0x80 bytes)
        if len(data) == 0x80:
            return self._login_response(data, sender_id)

        # Ping -> respond with ping reply
        if len(data) == 0x15 and ptype == 0x07:
            return self._ping_response(data, sender_id)

        return None

    def _control_response(self, client_id: int, *, ptype: int) -> bytes:
        pkt = bytearray(0x10)
        struct.pack_into("<I", pkt, 0, 0x10)
        struct.pack_into("<H", pkt, 4, ptype)
        struct.pack_into("<I", pkt, 8, self.radio_id)
        struct.pack_into("<I", pkt, 0x0C, client_id)
        return bytes(pkt)

    def _ping_response(self, data: bytes, client_id: int) -> bytes:
        pkt = bytearray(0x15)
        struct.pack_into("<I", pkt, 0, 0x15)
        struct.pack_into("<H", pkt, 4, PacketType.PING)
        seq = struct.unpack_from("<H", data, 6)[0]
        struct.pack_into("<H", pkt, 6, seq)
        struct.pack_into("<I", pkt, 8, self.radio_id)
        struct.pack_into("<I", pkt, 0x0C, client_id)
        pkt[0x10] = 0x01  # reply
        pkt[0x11:0x15] = data[0x11:0x15]  # echo time
        return bytes(pkt)

    def _login_response(self, data: bytes, client_id: int) -> bytes:
        self.tok_request = struct.unpack_from("<H", data, 0x1A)[0]
        pkt = bytearray(0x60)
        struct.pack_into("<I", pkt, 0, 0x60)
        struct.pack_into("<I", pkt, 8, self.radio_id)
        struct.pack_into("<I", pkt, 0x0C, client_id)
        struct.pack_into("<H", pkt, 0x1A, self.tok_request)
        struct.pack_into("<I", pkt, 0x1C, self.token)
        # error = 0 (success)
        conn = b"FTTH"
        pkt[0x40 : 0x40 + len(conn)] = conn
        return bytes(pkt)


@pytest.fixture
def fake_radio() -> FakeRadio:
    """Create a FakeRadio instance for testing."""
    return FakeRadio()


# ---------------------------------------------------------------------------
# Mock radio server fixtures (full UDP server)
# ---------------------------------------------------------------------------


@pytest.fixture
async def mock_radio() -> AsyncGenerator[MockIcomRadio]:
    """Start a mock IC-7610 UDP server for each test, stop it after."""
    server = MockIcomRadio()
    await server.start()
    yield server
    await server.stop()


# Accelerated keepalive hold for the fast suite (D7). Real radios hold the
# session for ~40-60 s after a non-graceful drop; the fast tests shorten that so a
# silently-dropped session frees quickly without a long wall-clock wait. The one
# near-real timing test passes ~45-60 s explicitly.
#
# The hold is counted in the production client's own ping cadence (MOR-4946):
# the simulator renews the hold only on the owner's control pings, sent every
# ``PING_PERIOD`` (0.5 s). A hold equal to one ping period (the old 0.5 s) has
# no margin at all: any event-loop stall on a loaded CI worker lets the hold
# timer fire before the next ping lands, and a live, pinging client loses its
# session mid-test (T3 on Core 3.5.0rc1, 3.11 run 46230243197). The real radio
# keeps a pinging client for ~170 ping periods; here a client keeps its session
# until it has missed this many pings in a row.
FAST_KEEPALIVE_MISSED_PINGS = 4
FAST_KEEPALIVE_HOLD_S = FAST_KEEPALIVE_MISSED_PINGS * PING_PERIOD


@pytest.fixture
async def single_owner_radio() -> AsyncGenerator[MockIcomRadio]:
    """A mock IC-7610 that enforces single-owner session semantics.

    Models the real radio's network CI-V lifecycle: it holds ONE owning session
    (keyed by ``(remote_addr, control my_id)``), rejects a foreign conninfo while
    held with ``civ_port=0`` + ``error=0xFFFFFFFF`` (previous-session-active),
    frees immediately on token-remove / OpenClose(close), and otherwise
    auto-releases after the accelerated ``keepalive_hold_s`` window.
    """
    server = MockIcomRadio(
        single_owner=True,
        keepalive_hold_s=FAST_KEEPALIVE_HOLD_S,
    )
    await server.start()
    yield server
    await server.stop()


@pytest.fixture
async def unsolicited_radio() -> AsyncGenerator[MockIcomRadio]:
    """A mock IC-7610 that streams unsolicited CI-V frames on its own cadence.

    Exercises the CI-V pump and the data-flow watchdog: the radio evolves its
    frequency state and emits transceive-style frames every
    ``unsolicited_interval_s``. Use ``stall_for(...)`` to starve the stream.
    """
    server = MockIcomRadio(
        single_owner=True,
        keepalive_hold_s=FAST_KEEPALIVE_HOLD_S,
        unsolicited_civ=True,
        unsolicited_interval_s=0.05,
    )
    await server.start()
    yield server
    await server.stop()


@pytest.fixture
async def connected_radio(mock_radio: MockIcomRadio) -> AsyncGenerator[IcomRadio]:
    """An IcomRadio that has already completed the connect() handshake."""
    radio = IcomRadio(
        host="127.0.0.1",
        port=mock_radio.control_port,
        username="testuser",
        password="testpass",
        timeout=5.0,
        model="IC-7610",
    )
    with fast_connect():
        await radio.connect()
    # fast_connect skips the initial state fetch, whose 0x07 0xD2 answer
    # establishes the selected receiver (MOR-3591): deliver MAIN here.
    observe_selected_receiver(radio, 0)
    yield radio
    await radio.disconnect()


@pytest.fixture
def observed_rx_dispatch_premise(monkeypatch: pytest.MonkeyPatch) -> None:
    """State the RF premise for suites that call ``RadioPoller._execute`` directly.

    MOR-1884 moved the TX-interlock seat to the head of ``_execute`` so that
    uncommanded internal emits are gated exactly like queued commands. Suites
    that reach into ``_execute`` to exercise a *dispatch body* therefore have to
    say what the radio was doing — an un-seeded StateStore reads UNKNOWN, and
    the seat correctly fails closed on it.

    These suites test dispatch, never the seat: the seat's own matrix (RX pass /
    TX refuse / UNKNOWN refuse, emergency structural pass, the DEFER lane, the
    single bootstrap exemption) lives in ``test_radio_poller_tx_interlock.py``.
    Opt in with ``pytestmark = pytest.mark.usefixtures(...)``; a suite that wants
    to assert refusal must not use this fixture.
    """
    from rigplane.runtime.tx_interlock import RfState
    from rigplane.web.radio_poller import RadioPoller

    monkeypatch.setattr(
        RadioPoller,
        "_current_rf_state",
        lambda self, snapshot=None: RfState.RX,
    )


@pytest.fixture(autouse=True)
def _reserved_civ_socket_starts_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop datagrams that reached a client's reserved port before it connected.

    All xdist workers share one loopback, and a port the kernel hands out again
    can still be addressed by another test's peer. One such numbered packet
    anchors the client's ordered ingress, and every reply from this test's
    radio then counts as old (MOR-7220).
    """
    original = IcomTransport.connect

    @functools.wraps(original)
    async def connect(self: IcomTransport, host: str, port: int, **kwargs: Any) -> None:
        sock = kwargs.get("sock")
        # The exact type: a mock socket would answer ``recv`` for ever.
        if type(sock) is socket.socket:
            # Connect first, so nothing foreign can be queued after the drain.
            sock.connect((host, port))
            sock.setblocking(False)
            with contextlib.suppress(BlockingIOError):
                while True:
                    sock.recv(65535)
        await original(self, host, port, **kwargs)

    monkeypatch.setattr(IcomTransport, "connect", connect)


@pytest.fixture(autouse=True)
def _isolate_resident_lock_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Point the CLI single-instance guard at a per-test tmp dir.

    MOR-3391: CLI commands take a REAL OS file lock in the default user
    cache and hold it for the pytest worker's life, so parallel workers
    running the same radio identity refuse each other. Redirecting the
    guard's default lock directory per test keeps workers independent;
    closing and clearing the held locks on teardown keeps tests in one
    worker independent too.
    """
    from rigplane.cli import _instance_guard as _guard

    monkeypatch.setattr(_guard, "_default_lock_dir", lambda: tmp_path)
    yield
    for lock in list(_guard._HELD.values()):
        try:
            lock.close()
        except OSError:
            pass
    _guard._HELD.clear()


@pytest.fixture
def isolated_eibi_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep web startup from using the user's EiBi cache."""
    from rigplane.web.eibi import EiBiProvider

    monkeypatch.setattr(EiBiProvider, "_get_cache_dir", lambda self: tmp_path)


@pytest.fixture(autouse=True)
def _reset_shared_portaudio_pool() -> Iterator[None]:
    """Restore the shared bounded PortAudio pool to a pristine state in place.

    ``rigplane.audio.usb_driver.bounded_portaudio_pool`` is a module
    singleton that ``audio/bridge.py`` and ``web/server.py`` import by name,
    so swapping in a fresh object would not isolate anything — the reset has
    to happen on the object itself. A test whose wedged PortAudio operation
    outlives its (function-scoped) event loop otherwise leaves retained
    streams and pending futures bound to that closed loop in the pool, and a
    later test reusing the same fake device ids inherits them: its open waits
    the full ``capture_open_timeout`` on a future that can never settle (the
    cascade pinned by tests/test_usb_audio_pool_isolation.py). Tests that
    never touched the pool pay only the five attribute checks below.
    """
    yield
    from rigplane.audio import usb_driver

    pool = usb_driver.bounded_portaudio_pool
    if (
        pool.inflight == 0
        and not pool._opens
        and not pool._stops
        and not pool._cleanup_streams
        and not pool._stream_resources
    ):
        return
    # The old executor may still host a wedged worker; retire it without
    # waiting and re-run the initialiser so every field (executor, inflight,
    # _opens, _stops, _cleanup_streams, _stream_resources) is pristine.
    pool._executor.shutdown(wait=False)
    pool.__init__()


@pytest.fixture
async def virtual_clock() -> AsyncGenerator[VirtualClock, None]:
    """A clock that moves only on ``await virtual_clock.elapse(dt)``.

    Installed as ``loop.time`` of this test's own loop and nowhere else (see
    ``src/rigplane/testing/timing.py``). Pair it with ``@pytest.mark.timeout``: a test
    that awaits a timer nobody advances waits forever.
    """
    async with VirtualClock.on_running_loop() as clock:
        yield clock


def _assert_no_gui_opener_calls(calls: list[Path]) -> None:
    assert not calls, (
        "a test reached the real radio-probe folder opener "
        f"({len(calls)} call(s), first: {calls[0]}): "
        "the probe must open the result folder only for an interactive run "
        "(stdin and stdout both terminals). A test that needs the folder "
        "path must stub the opener itself (e.g. open_folder=recorder); "
        "protection stubs are not needed anymore."
    )


@pytest.fixture(autouse=True)
def _no_real_gui_opener(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[list[Path]]:
    """Fail any test that reaches the real radio-probe folder opener (MOR-4214).

    The probe's save step used to call ``open`` on macOS for every run
    whose stdin looked like a terminal, so suite runs opened dozens of
    "pytest-of-moroz" Finder windows on the test hosts. The probe now
    opens the folder only when stdin and stdout are both terminals, and
    this guard is the backstop: it replaces the per-test protection
    stubs by recording any call to the real
    ``rigplane.cli._probe.open_result_folder`` and failing the test at
    teardown. It cannot raise at call time because the probe swallows
    opener errors by design, so the failure is reported here instead.
    A test that asserts on the opener overrides this with its own stub.
    A recorded call stays fatal even under a non-strict ``xfail`` mark:
    without the stash reset below, ``_pytest.skipping`` turns the teardown
    assertion into the test's own XFAIL and the run exits 0.
    """
    from _pytest.skipping import xfailed_key  # the conversion this defeats lives there

    from rigplane.cli import _probe

    calls: list[Path] = []
    monkeypatch.setattr(_probe, "open_result_folder", calls.append)
    yield calls
    if calls:
        # A violation must stay a teardown error, not become the test's
        # XFAIL: ``_pytest.skipping``'s report hook converts a teardown
        # exception of an xfail-marked item to XFAIL (raises=None matches
        # every exception). Clearing the item's xfail evaluation here runs
        # before the teardown report is made, while the call-phase report
        # is already finished — the test's own xfail outcome is untouched.
        # Fails closed: a pytest that moves this private key breaks the
        # guard loudly for every test instead of silently disarming it
        # (pinned by tests/test_no_gui_opener_guard.py).
        request.node.stash[xfailed_key] = None
    _assert_no_gui_opener_calls(calls)


@pytest.fixture
def no_web_scope_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    """For rows about WHAT is restored after the last web viewer leaves, not when.

    The 5 s web grace itself (MOR-5420) is covered on the virtual clock in
    tests/runtime/test_scope_session.py.
    """
    monkeypatch.setattr(
        ScopeSession,
        "__init__",
        partialmethod(ScopeSession.__init__, disable_grace_seconds=0),
    )
