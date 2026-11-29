"""Virtual-clock acceptance tests for the CI-V idle liveness probe (MOR-4930 / C24).

Each test says in its docstring how it relates to ``main``:

- **RED on main** — the assertion that fails on ``main`` is a wire or
  lifecycle assertion (a ``19 00`` on the wire, ``radio_ready``, a link-down
  instant, a rebuild count), reached through public or pre-existing entry
  points; no test calls a C24-only method before its behavioural assertions.
- **Guard** — ``main`` has no probe, so it passes there; the test pins a
  rule the probe must not break (standby silence, PTT-off first, nothing on
  the wire after stop entry). Where round 1 (``aab28c0dc7``) broke the rule,
  the docstring says so.

Harness: the loop clock is frozen (``virtual_clock`` fixture) while the driven
modules read ``time.monotonic`` from it and keep the real ``asyncio.sleep``.
Every product await therefore runs through ``_drive``, which fires one timer
at a time and leaves the clock on the await's last event.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import struct
import types
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from typing import Any, TypeVar
from unittest.mock import patch

import pytest

from rigplane.backends.ic705 import Ic705SerialRadio
from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.commands.command_map import CommandMap, ReverseCommandIndex
from rigplane.commands.commander import Priority
from rigplane.core.civ import iter_civ_frames
from rigplane.core.exceptions import CommandError
from rigplane.core.radio_protocol import RadioIdentity, RadioIdentityStatus
from rigplane.core.transport import ConnectionState
from rigplane.core.tx_safety import TxOwner, TxPhase, TxSource
from rigplane.core.types import CivFrame, bcd_encode
from rigplane.profiles import resolve_radio_profile
from rigplane.runtime._civ_rx import (
    CIV_HEADER_SIZE,
)
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.runtime._control_phase import CONNINFO_SIZE, STATUS_SIZE
from rigplane.runtime.radio import IcomRadio
from rigplane.testing.timing import VirtualClock
from rigplane_testkit.serial import CivSerialFake

_IC7610_ADDR = 0x98
_IC7610_ID = b"\x98"
_OWNER = TxOwner(TxSource.WEBSOCKET, "ws-c24")

#: How long a mock transport's discovery keeps trying while the network is
#: down. The real one retries "are you there" ``DISCOVERY_RETRIES`` times,
#: one second each (``core/transport.py``), so a short outage is waited out
#: inside ``connect()``; it never fails the connect at once.
_DISCOVERY_BUDGET_S = 10.0

#: Adviser ruling for C24 round 2: with nobody polling, a silent USB link
#: is declared down at most this long after its last frame (2 s idle before
#: the probe, the 4.2 s serial silence limit, watchdog-tick phase).
_ADVISER_SERIAL_LINK_DOWN_BOUND_S = 6.8

_T = TypeVar("_T")


def _is_probe_frame(frame: CivFrame) -> bool:
    return frame.command == 0x19 and frame.sub == 0x00 and not frame.data


def _spy_serial_wire(
    fake: CivSerialFake, clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[float, CivFrame]]:
    """Record every host frame the fake radio sees, silent or not, with its time."""
    wire: list[tuple[float, CivFrame]] = []
    original = fake._on_wire_frame

    def _spy(connection: Any, frame: bytes) -> None:
        with contextlib.suppress(ValueError):
            wire.append((clock(), parse_civ_frame(frame)))
        original(connection, frame)

    monkeypatch.setattr(fake, "_on_wire_frame", _spy)
    return wire


def _no_id_profile(model: str) -> Any:
    """``model``'s profile with ``get_transceiver_id`` removed from its command map."""
    base_profile = resolve_radio_profile(model=model)
    base_map = base_profile.command_map or CommandMap({})
    # ``CommandMap`` is not a dict: it iterates its names and answers ``get``.
    entries = {
        name: base_map.get(name) for name in base_map if name != "get_transceiver_id"
    }
    no_id_map = CommandMap(entries)
    return replace(
        base_profile,
        command_map=no_id_map,
        reverse_index=ReverseCommandIndex(no_id_map),
    )


def _next_timer_at() -> float | None:
    """When the earliest live timer of this loop is due (CPython ``loop._scheduled``)."""
    due = [
        handle.when()
        for handle in asyncio.get_running_loop()._scheduled  # type: ignore[attr-defined]
        if not handle.cancelled()
    ]
    return min(due) if due else None


async def _drive(
    clock: VirtualClock, awaitable: Awaitable[_T], *, budget_s: float = 60.0
) -> _T:
    """Await product code on the frozen loop, firing one timer at a time.

    The modules on the driven path read ``time.monotonic`` from the virtual
    clock but keep the real ``asyncio.sleep``, so a product await that
    sleeps (a discovery pause, an answer window, CI-V pacing) returns only
    once time moves. Time is advanced to the next due timer only, so when
    the await finishes the clock reads the instant of its last event, never
    a step past it.
    """
    task = asyncio.ensure_future(awaitable)
    try:
        await clock.elapse(0.0)
        deadline = clock() + budget_s
        while not task.done():
            due = _next_timer_at()
            if due is None or due > deadline:
                raise AssertionError(
                    f"still pending after {budget_s:.0f} s of virtual time "
                    f"(virtual now={clock():.3f}): it waits for an event "
                    "nothing in this harness delivers"
                )
            await clock.elapse(max(0.0, due - clock()))
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _scope_module_time_only(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, module: Any
) -> None:
    """Point ``module.time.monotonic`` at ``clock`` while keeping timer sleeps."""
    probe = types.ModuleType("clock_probe")
    probe.time = None  # type: ignore[attr-defined]
    probe.asyncio = None  # type: ignore[attr-defined]
    clock.scope_to(monkeypatch, probe)
    if hasattr(module, "time"):
        monkeypatch.setattr(module, "time", probe.time)


def _install_virtual_time(clock: VirtualClock, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bind ``time.monotonic`` across every runtime/serial/testkit module used."""
    for mod_name in (
        "rigplane.core.civ",
        "rigplane.runtime._civ_rx",
        "rigplane.runtime._control_phase",
        "rigplane.runtime.radio",
        "rigplane.runtime.radio_initial_state",
        "rigplane.runtime.radio_reconnect",
        "rigplane.runtime.managed_radio_runtime",
        "rigplane.runtime.session_lifecycle",
        "rigplane.runtime.startup_checks",
        "rigplane.backends._icom_serial_base",
        "rigplane.backends.icom7610.drivers.serial_civ_link",
        "rigplane_testkit.serial.civ_serial",
    ):
        _scope_module_time_only(clock, monkeypatch, importlib.import_module(mod_name))


def _wrap_civ_udp(civ_bytes: bytes, *, seq: int = 0) -> bytes:
    total = CIV_HEADER_SIZE + len(civ_bytes)
    pkt = bytearray(total)
    struct.pack_into("<I", pkt, 0, total)
    struct.pack_into("<H", pkt, 4, 0x00)
    struct.pack_into("<I", pkt, 8, 0x55667788)
    struct.pack_into("<I", pkt, 0x0C, 0x11223344)
    pkt[0x10] = 0xC1
    struct.pack_into("<H", pkt, 0x11, len(civ_bytes))
    struct.pack_into(">H", pkt, 0x13, seq & 0xFFFF)
    pkt[CIV_HEADER_SIZE:] = civ_bytes
    return bytes(pkt)


class _FakeBindSocket:
    """What ``socket.socket()`` returns under the patched control phase.

    ``ControlPhaseRuntime._resolve_local_bind_host`` opens one to
    ``connect()`` a probe socket and read the routed local address; the
    data-port sockets are only ``bind()``-ed and asked for their name.
    """

    def __init__(self, port: int) -> None:
        self._port = port

    def connect(self, addr: tuple[str, int]) -> None:
        _ = addr

    def bind(self, addr: tuple[str, int]) -> None:
        _ = addr

    def getsockname(self) -> tuple[str, int]:
        return ("127.0.0.1", self._port)

    def close(self) -> None:
        return None


async def _await_network(rig: _MockLanRig) -> None:
    """Wait out a network outage the way real discovery does."""
    deadline = rig.clock() + _DISCOVERY_BUDGET_S
    while rig.network_down:
        if rig.clock() >= deadline:
            raise TimeoutError("discovery timed out")
        await asyncio.sleep(0.1)


class _MockLanRig:
    """Deterministic virtual-clock LAN radio link for C24 acceptance tests."""

    def __init__(
        self,
        clock: VirtualClock,
        *,
        radio_addr: int = _IC7610_ADDR,
        model_id: bytes = _IC7610_ID,
        civ_answering: bool = True,
    ) -> None:
        self.clock = clock
        self.radio_addr = radio_addr
        self.model_id = model_id
        self.civ_answering = civ_answering
        #: Set by a test whose radio talks CI-V again on the rebuilt port:
        #: the rebuild's own first reads (identity, PTT probe) are answered.
        #: Without it the reads a rebuild sends in the instant it connects
        #: are lost, and the next identity retry is 3 s away.
        self.resume_answers_on_rebuild = False
        self.pings_flowing = True
        self.network_down = False
        self.renewal_mode: str = "ok"  # "ok" | "reject" | "silent"
        self.dead_tokens: set[int] = set()
        self.next_token = 0x1000
        self.active_token: int | None = None
        self.login_count = 0
        self.soft_civ_connects = 0
        self.token_removes: list[int] = []
        self.sent_civ: list[CivFrame] = []
        self.probe_sends: list[float] = []
        self.ptt_writes: list[tuple[float, bool]] = []
        self.radio_ptt_on = False
        self.freq_hz = 14_074_000
        self.reply_override: Callable[[CivFrame], bytes | None] | None = None
        self.send_gate: asyncio.Event | None = None
        self._civ_transports: list[_MockCivTransport] = []
        self.ctrl_transport = _MockCtrlTransport(self)
        self._next_port = 51000

    def next_socket(self, *_args: object, **_kwargs: object) -> _FakeBindSocket:
        self._next_port += 1
        return _FakeBindSocket(self._next_port)

    def make_civ_transport(self) -> _MockCivTransport:
        t = _MockCivTransport(self)
        self._civ_transports.append(t)
        return t

    @property
    def current_civ_transport(self) -> _MockCivTransport | None:
        return self._civ_transports[-1] if self._civ_transports else None

    def emit_busy_zero_notice(self) -> None:
        cb = self.ctrl_transport._conninfo_notice_callback
        assert cb is not None
        pkt = bytearray(CONNINFO_SIZE)
        struct.pack_into("<I", pkt, 0, CONNINFO_SIZE)
        struct.pack_into("<I", pkt, 0x60, 0)  # busy = 0
        cb(bytes(pkt))

    async def stop_all(self) -> None:
        for t in list(self._civ_transports):
            await t.disconnect()
        await self.ctrl_transport.disconnect()


class _MockCtrlTransport:
    """The control port (UDP 50001) of the fake radio.

    A reply is queued the way the real transport queues a received datagram
    and counted in ``rx_packet_count``, which the control watchdog
    (``radio_reconnect.watchdog_loop``) reads on both transports at every
    check.
    """

    def __init__(self, rig: _MockLanRig) -> None:
        self._rig = rig
        self.my_id = 0x11223344
        self.remote_id = 0x55667788
        self.send_seq = 0
        self.rx_packet_count = 0
        self.state = ConnectionState.DISCONNECTED
        self._udp_transport: object | None = None
        self._discard_data_packets = False
        self._conninfo_notice_callback: Callable[[bytes], None] | None = None
        self._token_reply_callback: Callable[[bytes], None] | None = None
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()

    def _receive(self, packet: bytes) -> None:
        self.rx_packet_count += 1
        self._queue.put_nowait(packet)

    async def connect(
        self, host: str, port: int, *, local_host: str | None = None
    ) -> None:
        _ = (host, port, local_host)
        await _await_network(self._rig)
        self.remote_id = 0x55667788
        self._udp_transport = object()
        self.state = ConnectionState.CONNECTING

    async def reconnect(
        self, host: str, port: int, *, local_host: str | None = None
    ) -> None:
        if self.remote_id == 0:
            await self.connect(host, port, local_host=local_host)
            return
        await _await_network(self._rig)
        self._udp_transport = object()
        self.state = ConnectionState.CONNECTING

    def start_ping_loop(self) -> None:
        return None

    def start_retransmit_loop(self) -> None:
        return None

    async def disconnect(self) -> None:
        self._udp_transport = None
        self.state = ConnectionState.DISCONNECTED

    async def receive_packet(self, timeout: float = 1.0) -> bytes:
        return await asyncio.wait_for(self._queue.get(), timeout=timeout)

    async def send_tracked(self, packet: bytes) -> None:
        if self._rig.network_down:
            return
        # Login packet (0x80)
        if len(packet) == 0x80:
            self._rig.login_count += 1
            self._rig.next_token += 1
            token = self._rig.next_token
            self._rig.active_token = token
            tok_req = struct.unpack_from("<H", packet, 0x1A)[0]
            auth = bytearray(0x60)
            struct.pack_into("<I", auth, 0, 0x60)
            struct.pack_into("<H", auth, 0x1A, tok_req)
            struct.pack_into("<I", auth, 0x1C, token)
            self._receive(bytes(auth))
            conn = bytearray(CONNINFO_SIZE)
            struct.pack_into("<I", conn, 0, CONNINFO_SIZE)
            conn[0x20:0x30] = b"\xaa" * 16
            self._receive(bytes(conn))
            return
        # Client conninfo (0x90) -> status packet (0x50)
        if len(packet) == CONNINFO_SIZE:
            status = bytearray(STATUS_SIZE)
            struct.pack_into("<I", status, 0, STATUS_SIZE)
            struct.pack_into(">H", status, 0x42, 50002)
            struct.pack_into(">H", status, 0x46, 50003)
            self._receive(bytes(status))
            return
        # Token packet (0x40)
        if len(packet) == 0x40 and packet[0x14] == 0x01:
            magic = packet[0x15]
            token = struct.unpack_from("<I", packet, 0x1C)[0]
            if magic == 0x01:
                self._rig.token_removes.append(token)
                return
            if magic == 0x05 and self._rig.renewal_mode != "silent":
                cb = self._token_reply_callback
                if cb is not None:
                    reply = bytearray(0x40)
                    struct.pack_into("<I", reply, 0, 0x40)
                    reply[0x13] = 0x30
                    reply[0x14] = 0x02
                    reply[0x15] = 0x05
                    reply[0x16:0x18] = packet[0x16:0x18]
                    struct.pack_into("<I", reply, 0x1C, token)
                    reply[0x24:0x26] = b"\x07\x98"
                    rejected = self._rig.renewal_mode == "reject"
                    struct.pack_into(
                        "<I", reply, 0x30, 0xFFFFFFFF if rejected else 0x00000000
                    )
                    self.rx_packet_count += 1
                    cb(bytes(reply))


class _MockCivTransport:
    def __init__(self, rig: _MockLanRig) -> None:
        self._rig = rig
        self.my_id = 0x11223344
        self.remote_id = 0x55667788
        self.send_seq = 0
        self.rx_packet_count = 0
        self.ordered_ingress = True
        self._udp_transport: object | None = None
        self._packet_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._scope_shed_callback: Callable[[], None] | None = None
        self._ping_handle: asyncio.TimerHandle | None = None
        self._seq = 0
        self._session_token_at_open: int | None = None
        self.sent_packets: list[bytes] = []

    async def connect(
        self,
        host: str,
        port: int,
        *,
        local_host: str | None = None,
        local_port: int = 0,
        sock: object | None = None,
    ) -> None:
        _ = (host, port, local_host, local_port, sock)
        await _await_network(self._rig)
        self._rig.soft_civ_connects += 1
        self._udp_transport = object()
        self._session_token_at_open = self._rig.active_token
        if self._rig.resume_answers_on_rebuild:
            self._rig.civ_answering = True

    def start_ping_loop(self) -> None:
        if self._ping_handle is None:
            self._schedule_ping()

    def start_retransmit_loop(self) -> None:
        return None

    def start_idle_loop(self) -> None:
        return None

    def _schedule_ping(self) -> None:
        if self._udp_transport is None:
            self._ping_handle = None
            return
        self._ping_handle = asyncio.get_running_loop().call_later(0.5, self._on_ping)

    def _on_ping(self) -> None:
        self._ping_handle = None
        if self._udp_transport is None:
            return
        if not self._rig.network_down and self._rig.pings_flowing:
            self.rx_packet_count += 1
        self._schedule_ping()

    async def disconnect(self) -> None:
        self._udp_transport = None
        if self._ping_handle is not None:
            self._ping_handle.cancel()
            self._ping_handle = None

    async def receive_packet(self, timeout: float = 0.2) -> bytes:
        return await asyncio.wait_for(self._packet_queue.get(), timeout=timeout)

    def inject_raw_udp(self, pkt: bytes) -> None:
        self.rx_packet_count += 1
        self._packet_queue.put_nowait(pkt)

    def inject_civ(self, civ_bytes: bytes) -> None:
        self._seq += 1
        self.inject_raw_udp(_wrap_civ_udp(civ_bytes, seq=self._seq))

    async def send_tracked(
        self,
        packet: bytes,
        *,
        is_current: Callable[[], bool] | None = None,
    ) -> None:
        if self._rig.send_gate is not None:
            await self._rig.send_gate.wait()
        if is_current is not None and not is_current():
            raise CommandError("refused by currency guard before wire")
        self.sent_packets.append(bytes(packet))
        if len(packet) <= CIV_HEADER_SIZE:
            return
        now = self._rig.clock()
        for raw_frame in iter_civ_frames(packet[CIV_HEADER_SIZE:]):
            frame = parse_civ_frame(raw_frame)
            self._rig.sent_civ.append(frame)
            if frame.command == 0x19 and frame.sub == 0x00:
                self._rig.probe_sends.append(now)
            if frame.command == 0x1C and frame.sub == 0x00 and len(frame.data) == 1:
                on = bool(frame.data[0])
                self._rig.ptt_writes.append((now, on))
            if (
                self._rig.network_down
                or not self._rig.civ_answering
                or (
                    self._session_token_at_open is not None
                    and self._session_token_at_open in self._rig.dead_tokens
                )
            ):
                continue
            reply = self._build_reply(frame)
            if reply is not None:
                self.inject_civ(reply)

    def _build_reply(self, frame: CivFrame) -> bytes | None:
        if self._rig.reply_override is not None:
            return self._rig.reply_override(frame)
        addr = self._rig.radio_addr
        if frame.to_addr != addr:
            return None
        if frame.command == 0x19 and frame.sub == 0x00 and not frame.data:
            return bytes(
                build_civ_frame(
                    CONTROLLER_ADDR, addr, 0x19, sub=0x00, data=self._rig.model_id
                )
            )
        if frame.command == 0x03 and frame.sub is None and not frame.data:
            return bytes(
                build_civ_frame(
                    CONTROLLER_ADDR, addr, 0x03, data=bcd_encode(self._rig.freq_hz)
                )
            )
        if frame.command == 0x07 and frame.data == b"\xd2":
            return bytes(build_civ_frame(CONTROLLER_ADDR, addr, 0x07, data=b"\xd2\x00"))
        if frame.command == 0x1C and frame.sub == 0x00:
            if not frame.data:
                val = b"\x01" if self._rig.radio_ptt_on else b"\x00"
                return bytes(
                    build_civ_frame(CONTROLLER_ADDR, addr, 0x1C, sub=0x00, data=val)
                )
            self._rig.radio_ptt_on = bool(frame.data[0])
            return bytes(build_civ_frame(CONTROLLER_ADDR, addr, 0xFB))
        return bytes(build_civ_frame(CONTROLLER_ADDR, addr, 0xFB))


@contextlib.contextmanager
def _patched_lan_stack(rig: _MockLanRig) -> Iterator[None]:
    async def _fast_fetch(self: IcomRadio) -> None:
        return None

    async def _no_audio_transport(self: IcomRadio) -> None:
        # Audio is not under test here, and the real builder opens a UDP
        # endpoint (``_audio_runtime_mixin.IcomTransport``, unpatched) from
        # inside every soft reconnect's tail.
        return None

    with (
        patch(
            "rigplane.runtime._control_phase._socket.socket",
            side_effect=rig.next_socket,
        ),
        patch(
            "rigplane.transport.IcomCivTransport",
            side_effect=rig.make_civ_transport,
        ),
        patch(
            "rigplane.runtime.radio_reconnect.IcomTransport",
            return_value=rig.ctrl_transport,
        ),
        patch.object(IcomRadio, "_fetch_initial_state", _fast_fetch),
        patch.object(IcomRadio, "_ensure_audio_transport", _no_audio_transport),
    ):
        yield


async def _connect_lan(clock: VirtualClock, radio: IcomRadio) -> None:
    """``radio.connect()`` on the frozen loop (see :func:`_drive`)."""
    await _drive(clock, radio.connect())


async def _probe_due_window(clock: VirtualClock, rig: _MockLanRig) -> None:
    """Advance into an idle window in which the watchdog owes a probe.

    The watchdog asks at its first tick more than 2.0 s after the last
    frame, the answer re-stamps that frame, and its ticks are 1.0 s apart,
    so the next ask comes 3.0 s after this one. Right after the first probe
    of a quiet healthy link is answered, 2.1 s later the link is past the
    2.0 s idle mark and still at least 0.8 s short of the tick that would
    ask again: that tick owes a probe unless a gate refuses it.
    """
    waited = 0.0
    while not rig.probe_sends and waited < 10.0:
        await clock.elapse(0.1)
        waited += 0.1
    assert rig.probe_sends, "watchdog never asked a quiet healthy link"
    await clock.elapse(2.1)


def _build_lan_radio(rig: _MockLanRig, *, profile: Any = None) -> IcomRadio:
    kwargs: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": 50001,
        "username": "u",
        "password": "p",
        "auto_reconnect": True,
        "reconnect_delay": 0.2,
        "reconnect_max_delay": 0.5,
    }
    if profile is not None:
        kwargs["profile"] = profile
    else:
        kwargs["model"] = "IC-7610"
    radio = IcomRadio(**kwargs)
    radio._ctrl_transport = rig.ctrl_transport
    radio._civ_min_interval = 0.012
    return radio


def _build_serial_radio(
    model: str,
    fake: CivSerialFake,
    *,
    profile: Any = None,
    link: SerialCivLink | None = None,
) -> Ic705SerialRadio | Ic7300SerialRadio:
    if link is None:
        link = SerialCivLink(
            device="civ-serial-fake",
            open_serial_connection=fake.open_serial_connection,
        )
    cls = Ic705SerialRadio if model == "IC-705" else Ic7300SerialRadio
    kwargs: dict[str, Any] = {}
    if profile is not None:
        kwargs["profile"] = profile
    radio = cls(
        device="civ-serial-fake",
        civ_link=link,
        _enumerate_serial_ports_fn=lambda: [],
        **kwargs,
    )
    return radio


# ---------------------------------------------------------------------------
# Section 3: ORIGINAL R3 (LAN) and Serial twin
# ---------------------------------------------------------------------------


@pytest.mark.timeout(30)
async def test_probe_healthy_link_goes_silent(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ORIGINAL R3: healthy LAN link goes ping-only silent with nobody asking.

    Not ready <= 7 s, holds the 60 s standby patience (no early hand-off),
    hands off <= 62 s after going unready, and becomes ready again once the
    mock answers CI-V.
    """
    _install_virtual_time(virtual_clock, monkeypatch)
    rig = _MockLanRig(virtual_clock)
    with _patched_lan_stack(rig):
        radio = _build_lan_radio(rig)
        try:
            await _connect_lan(virtual_clock, radio)
            assert radio.radio_ready is True
            assert radio._civ_recovering is False
            rig.probe_sends.clear()

            # Healthy link goes ping-only silent; nobody polls or sends.
            # ``_drive`` leaves the clock on connect()'s last frame, so this
            # is also the moment the radio's last frame arrived.
            t_silent = virtual_clock()
            rig.civ_answering = False

            t_unready: float | None = None
            while virtual_clock() - t_silent < 10.0:
                await virtual_clock.elapse(0.2)
                if not radio.radio_ready and not radio._civ_stream_ready:
                    t_unready = virtual_clock()
                    break

            assert t_unready is not None, "radio_ready stayed True on silent link"
            assert t_unready - t_silent <= 7.0
            # Exactly one probe asked in this idle episode.
            assert len(rig.probe_sends) == 1
            assert 2.0 <= rig.probe_sends[0] - t_silent <= 3.5

            # Standby patience (60 s) holds: no recovery rebuild before 55 s.
            connects_before = rig.soft_civ_connects
            await virtual_clock.elapse(50.0)
            assert rig.soft_civ_connects == connects_before
            assert len(rig.probe_sends) == 1

            # Hand-off happens within <= 62 s of going unready.
            t_handoff: float | None = None
            while virtual_clock() - t_unready <= 62.0:
                await virtual_clock.elapse(0.2)
                if rig.soft_civ_connects > connects_before:
                    t_handoff = virtual_clock()
                    break

            assert t_handoff is not None, "watchdog never handed off after patience"
            assert t_handoff - t_unready <= 62.0

            # Radio starts answering again -> link recovers to ready.
            rig.civ_answering = True
            while virtual_clock() - t_handoff < 15.0 and not radio.radio_ready:
                await virtual_clock.elapse(0.2)
            assert radio.radio_ready is True
        finally:
            try:
                await _drive(virtual_clock, radio.disconnect())
            finally:
                await rig.stop_all()


@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", ["IC-7300", "IC-705"])
async def test_serial_probe_pulled_cable_no_io_error(
    model: str,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Serial twin of ORIGINAL R3: the USB link really idles (no poller at all)
    and goes silent with no OSError.

    RED on main: nothing asks the radio, so the link stays CONNECTED and no
    link-down is declared. With C24: exactly one ``19 00`` probe in the idle
    window, none after its own answer window ran out, and link-down within
    the adviser's 6.8 s of the last frame.
    """
    _install_virtual_time(virtual_clock, monkeypatch)
    fake = (
        CivSerialFake(model="IC-705", model_id=b"\xa4")
        if model == "IC-705"
        else CivSerialFake(model="IC-7300")
    )
    wire = _spy_serial_wire(fake, virtual_clock, monkeypatch)
    radio = _build_serial_radio(model, fake)
    # Read the link-down instant off the clock inside the watchdog's own
    # declaration, not at the next poll of the connection state.
    link_down_at: list[float] = []
    declare_link_down = radio._declare_serial_link_down

    async def _declare_link_down_stamped() -> None:
        link_down_at.append(virtual_clock())
        await declare_link_down()

    try:
        with patch.object(
            radio, "_declare_serial_link_down", _declare_link_down_stamped
        ):
            await _drive(virtual_clock, radio.connect())
            assert radio.connected is True
            assert radio.radio_ready is True
            # One frame slightly into the first watchdog tick so the last
            # frame is not aligned with a tick, then silence the wire with no
            # OSError. Nothing polls from here on.
            await virtual_clock.elapse(0.05)
            assert await _drive(virtual_clock, radio.get_freq()) > 0
            t_silent = virtual_clock()
            fake.silence(120.0)

            while (
                virtual_clock() - t_silent <= _ADVISER_SERIAL_LINK_DOWN_BOUND_S + 1.0
                and not link_down_at
            ):
                await virtual_clock.elapse(0.1)

            assert link_down_at, "serial link stayed CONNECTED with pulled cable"
            t_down = link_down_at[0]
            assert t_down - t_silent <= _ADVISER_SERIAL_LINK_DOWN_BOUND_S
            probes = [
                at
                for at, frame in wire
                if t_silent <= at <= t_down and _is_probe_frame(frame)
            ]
            assert len(probes) == 1, f"probes in the idle window: {probes}"
            # The single probe carried the silence clock past its own answer
            # window: no second probe was sent when it timed out.
            assert t_down - probes[0] > radio._civ_get_timeout
            assert radio.connected is False
            assert radio.radio_ready is False

        # Restore wire replies: watchdog + identity re-read bring ready back.
        fake.silence(0.0)
        t_restore = virtual_clock()
        while virtual_clock() - t_restore < 25.0 and not radio.radio_ready:
            await virtual_clock.elapse(0.2)
        assert radio.connected is True
        assert radio.radio_ready is True
    finally:
        await _drive(virtual_clock, radio.disconnect())


@pytest.mark.timeout(30)
async def test_serial_no_identity_profile_is_not_ready_without_a_frame(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """USB readiness only from a routed current-generation frame (finding 6).

    RED on main: ``_latch_serial_connected`` and the serial watchdog set
    stream readiness from the open session, so a silent link reports
    ``radio_ready=True`` with zero frames. The no-ID connection contract
    holds either way: the link connects without an identity answer.
    """
    _install_virtual_time(virtual_clock, monkeypatch)
    fake = CivSerialFake(model="IC-7300")
    fake.silence(120.0)
    radio = _build_serial_radio("IC-7300", fake, profile=_no_id_profile("IC-7300"))
    try:
        await _drive(virtual_clock, radio.connect(), budget_s=90.0)
        assert radio.connected is True
        assert radio.radio_ready is False
        # Watchdog ticks on the open, silent link do not make it ready.
        await virtual_clock.elapse(3.0)
        assert radio.connected is True
        assert radio.radio_ready is False

        # The first routed frame from the radio does.
        fake.silence(0.0)
        assert await _drive(virtual_clock, radio.get_freq()) > 0
        assert radio.radio_ready is True
    finally:
        await _drive(virtual_clock, radio.disconnect())


# ---------------------------------------------------------------------------
# Section 3: R1, R1b, R2, R3, R9
# ---------------------------------------------------------------------------


@pytest.mark.timeout(30)
@pytest.mark.parametrize("outage_s", [1.5, 0.2], ids=["R1-1.5s", "R1b-0.2s"])
async def test_r1_and_r1b_c24_notice_loss_ping_only_recovers_and_delivers_owed_off(
    outage_s: float,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 & R1b: notice -> brief loss -> return onto ping-only dead session with TX held.

    Rebuild with no frame triggers the 5 s rebuild-owed deadline (not 60 s),
    escalates SOFT -> FULL, keeps the same ``managed_tx`` supervisor, delivers
    the owed PTT OFF, and restores ``radio_ready``.
    """
    _install_virtual_time(virtual_clock, monkeypatch)
    rig = _MockLanRig(virtual_clock)
    with _patched_lan_stack(rig):
        radio = _build_lan_radio(rig)
        try:
            await _connect_lan(virtual_clock, radio)
            assert radio.radio_ready is True
            supervisor = radio.managed_tx
            assert supervisor is not None
            runtime = radio._managed_tx_runtime
            assert runtime is not None

            # Key PTT under managed TX supervision.
            await _drive(virtual_clock, runtime.request_fresh_ptt())
            key_transition = await _drive(virtual_clock, runtime.request_on(_OWNER))
            lease_id = key_transition.snapshot.lease_id
            assert lease_id is not None
            # The transition is the reducer's answer to the key request, taken
            # while the write is still unconfirmed; the readback that confirms
            # it is what the live snapshot holds once ``request_on`` returned.
            assert key_transition.snapshot.phase is TxPhase.KEY_PENDING
            assert runtime.tx_snapshot.phase is TxPhase.KEYED
            assert rig.radio_ptt_on is True

            # C24 fault: radio drops session (busy=0 notice), brief outage, then
            # returns answering pings/renewals while the first post-outage login's
            # CI-V stream is dead (ping-only) until a fresh FULL login replaces it.
            t_fault = virtual_clock()
            rig.network_down = True

            async def _restore_into_ping_only() -> None:
                await asyncio.sleep(outage_s)
                rig.network_down = False
                # Mark whatever token is claimed next as CI-V-dead (ping-only).
                # The notice escalates straight to a full login, so that login
                # lands with 0 frames: 5 s rebuild-owed deadline -> SOFT rebuild
                # on the same dead token -> 5 s -> FULL login on a live one.
                rig.dead_tokens.add(rig.next_token + 1)

            restore_task = asyncio.create_task(_restore_into_ping_only())
            rig.emit_busy_zero_notice()

            # Operator releases TX while link is recovering (owed OFF).
            await virtual_clock.elapse(0.05)
            await _drive(virtual_clock, runtime.request_off(_OWNER, lease_id))

            # Must recover to ready + PTT OFF well within 30 s (about 23-25 s:
            # the outage, 5 s of patience on the dead login, the SOFT rebuild,
            # 5 s more, then the live login), never waiting out the 60 s
            # standby patience.
            while virtual_clock() - t_fault < 28.0:
                await virtual_clock.elapse(0.2)
                if radio.radio_ready and not rig.radio_ptt_on:
                    break

            await restore_task
            elapsed = virtual_clock() - t_fault
            assert elapsed < 28.0, f"R1/R1b stranded ({elapsed:.1f}s)"
            assert radio.radio_ready is True
            assert radio.managed_tx is supervisor
            assert rig.radio_ptt_on is False
            assert any(not on for _, on in rig.ptt_writes)
        finally:
            try:
                await _drive(virtual_clock, radio.disconnect())
            finally:
                await rig.stop_all()


@pytest.mark.timeout(30)
async def test_r2_reboot_hold_single_login_and_owed_off_after_answer(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2: reboot hold with held TX — 1 recovery login, owed OFF after radio answers."""
    _install_virtual_time(virtual_clock, monkeypatch)
    rig = _MockLanRig(virtual_clock)
    with _patched_lan_stack(rig):
        radio = _build_lan_radio(rig)
        try:
            await _connect_lan(virtual_clock, radio)
            supervisor = radio.managed_tx
            runtime = radio._managed_tx_runtime
            assert supervisor is not None and runtime is not None

            await _drive(virtual_clock, runtime.request_fresh_ptt())
            key_transition = await _drive(virtual_clock, runtime.request_on(_OWNER))
            lease_id = key_transition.snapshot.lease_id
            assert lease_id is not None
            assert rig.radio_ptt_on is True
            logins_before = rig.login_count

            # Radio reboots cleanly: sends busy=0 notice, stays dark for 3 s,
            # then comes back answering CI-V on the new login.
            t0 = virtual_clock()
            rig.network_down = True

            async def _finish_reboot() -> None:
                await asyncio.sleep(3.0)
                rig.network_down = False

            reboot_task = asyncio.create_task(_finish_reboot())
            rig.emit_busy_zero_notice()
            await virtual_clock.elapse(0.1)
            await _drive(virtual_clock, runtime.request_off(_OWNER, lease_id))

            while virtual_clock() - t0 < 20.0:
                await virtual_clock.elapse(0.2)
                if radio.radio_ready and not rig.radio_ptt_on:
                    break

            await reboot_task
            assert radio.radio_ready is True
            assert rig.login_count - logins_before == 1
            assert rig.radio_ptt_on is False
            assert radio.managed_tx is supervisor
        finally:
            try:
                await _drive(virtual_clock, radio.disconnect())
            finally:
                await rig.stop_all()


@pytest.mark.timeout(30)
async def test_r3_ping_only_stall_after_recovery_uses_short_rebuild_deadline(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3: a ping-only stall right after a real watchdog recovery.

    Driven only through the radio's own entry points: the CI-V port goes
    fully silent, the data watchdog runs its own recovery, the rebuilt port
    answers pings but no CI-V. Nothing in the test clears recovery flags,
    identity owners or activity stamps. With C24 the rebuild that owes its
    first frame hands off on the 5 s deadline, and the next rebuild (which
    answers) brings the radio back.

    Expected RED on main if main keeps the 60 s non-silent deadline on the
    ping-only rebuild; the dispatcher's main run decides (see NOTES.md).
    """
    _install_virtual_time(virtual_clock, monkeypatch)
    rig = _MockLanRig(virtual_clock)
    with _patched_lan_stack(rig):
        radio = _build_lan_radio(rig)
        try:
            await _connect_lan(virtual_clock, radio)
            assert radio.radio_ready is True
            connects_at_start = rig.soft_civ_connects

            # The CI-V port goes completely silent (no frames, no pings):
            # the watchdog's own port-silent path rebuilds the CI-V port.
            rig.civ_answering = False
            rig.pings_flowing = False
            t_fault = virtual_clock()
            while (
                virtual_clock() - t_fault < 20.0
                and rig.soft_civ_connects == connects_at_start
            ):
                await virtual_clock.elapse(0.1)
            assert rig.soft_civ_connects > connects_at_start, (
                "watchdog never rebuilt a silent CI-V port"
            )

            # The rebuilt port answers pings, not CI-V: the ping-only stall.
            # The rebuild after it talks CI-V again from its first frame.
            rig.pings_flowing = True
            rig.resume_answers_on_rebuild = True
            t_rebuild = virtual_clock()
            connects_after_first_rebuild = rig.soft_civ_connects
            while (
                virtual_clock() - t_rebuild < 12.0
                and rig.soft_civ_connects == connects_after_first_rebuild
            ):
                await virtual_clock.elapse(0.1)

            assert rig.soft_civ_connects > connects_after_first_rebuild, (
                "post-recovery ping-only stall did not hand off on the 5 s deadline"
            )
            while virtual_clock() - t_rebuild < 15.0 and not radio.radio_ready:
                await virtual_clock.elapse(0.2)
            assert radio.radio_ready is True
            assert virtual_clock() - t_rebuild < 15.0
        finally:
            try:
                await _drive(virtual_clock, radio.disconnect())
            finally:
                await rig.stop_all()


async def _wait_identity_loop_done(clock: VirtualClock, radio: IcomRadio) -> None:
    """Wait past the bounded LAN identity retry loop after a standby connect.

    The loop re-reads after 1, 2, 4 and 8 s, each with the 2.0 s answer
    window, so it ends 23.0 s after connect() returned.
    """
    identity_read = radio._identity_read_task
    assert identity_read is not None
    waited = 0.0
    while not identity_read.done() and waited < 30.0:
        await clock.elapse(0.5)
        waited += 0.5
    assert identity_read.done(), "LAN identity retry loop never ended"


@pytest.mark.timeout(30)
async def test_probe_silent_on_standby_from_start(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R9: standby from the start (pings + renewals OK, never had a valid frame).

    Guard: main never probes, so this passes on main. It pins that the probe
    stays out of a session with no frame history: zero ``19 00`` after the
    identity hold finishes, zero extra logins, zero CI-V rebuilds.
    """
    _install_virtual_time(virtual_clock, monkeypatch)
    rig = _MockLanRig(virtual_clock, civ_answering=False)
    with _patched_lan_stack(rig):
        radio = _build_lan_radio(rig)
        try:
            await _connect_lan(virtual_clock, radio)
            assert radio.last_valid_frame_monotonic is None
            assert radio.radio_ready is False
            logins_after_connect = rig.login_count
            assert logins_after_connect == 1

            await _wait_identity_loop_done(virtual_clock, radio)
            rig.probe_sends.clear()
            connects_before = rig.soft_civ_connects

            await virtual_clock.elapse(35.0)
            assert rig.probe_sends == []
            assert rig.login_count == logins_after_connect
            assert rig.soft_civ_connects == connects_before
        finally:
            try:
                await _drive(virtual_clock, radio.disconnect())
            finally:
                await rig.stop_all()


@pytest.mark.timeout(30)
async def test_r9_standby_after_stop_during_recovery_has_no_frame_history(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R9 extended: owner stop during a recovery, then a connect to standby.

    Guard on main (no probe there); RED on round 1, which credited the
    interrupted session's frame history to the next owner and so probed a
    standby radio that never sent a frame on the new session. Frame history
    belongs to the owner that received it: the new session stays silent.
    """
    _install_virtual_time(virtual_clock, monkeypatch)
    rig = _MockLanRig(virtual_clock)
    with _patched_lan_stack(rig):
        radio = _build_lan_radio(rig)
        try:
            await _connect_lan(virtual_clock, radio)
            assert radio.radio_ready is True
            assert radio.last_valid_frame_monotonic is not None

            # The radio frees the session and drops off the network: the
            # notice starts a recovery that waits in discovery.
            rig.network_down = True
            rig.emit_busy_zero_notice()
            t_notice = virtual_clock()
            while (
                virtual_clock() - t_notice < 5.0
                and radio.conn_state is not RadioConnectionState.RECONNECTING
            ):
                await virtual_clock.elapse(0.1)
            assert radio.conn_state is RadioConnectionState.RECONNECTING

            # The owner stops mid-recovery.
            await _drive(virtual_clock, radio.disconnect())
            assert radio.conn_state is RadioConnectionState.DISCONNECTED

            # The radio comes back in standby: pings and renewals, no CI-V.
            rig.civ_answering = False
            rig.network_down = False
            await _connect_lan(virtual_clock, radio)
            assert radio.radio_ready is False
            logins_after_connect = rig.login_count

            await _wait_identity_loop_done(virtual_clock, radio)
            rig.probe_sends.clear()
            connects_before = rig.soft_civ_connects

            await virtual_clock.elapse(35.0)
            assert rig.probe_sends == []
            assert rig.login_count == logins_after_connect
            assert rig.soft_civ_connects == connects_before
        finally:
            try:
                await _drive(virtual_clock, radio.disconnect())
            finally:
                await rig.stop_all()


# ---------------------------------------------------------------------------
# Hard requirements & further VC tests
# ---------------------------------------------------------------------------


@pytest.mark.timeout(30)
async def test_one_probe_per_idle_window_and_zero_while_poller_sends(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hard req #1: 1 probe per idle window when quiet; 0 while a poller sends.

    RED on main: main sends no ``19 00`` in the quiet windows.
    """
    _install_virtual_time(virtual_clock, monkeypatch)
    rig = _MockLanRig(virtual_clock)
    with _patched_lan_stack(rig):
        radio = _build_lan_radio(rig)
        try:
            await _connect_lan(virtual_clock, radio)
            rig.probe_sends.clear()

            # Three ~3 s quiet windows on a healthy answering link -> 1 probe each.
            for window_idx in range(3):
                before = len(rig.probe_sends)
                await virtual_clock.elapse(3.1)
                sent_in_window = len(rig.probe_sends) - before
                assert sent_in_window == 1, (
                    f"window {window_idx}: expected 1 probe, got {sent_in_window}"
                )
                assert radio.radio_ready is True

            # Fake poller sending 0x03 every 1.0 s -> 0 probes over 15 s.
            rig.probe_sends.clear()
            stop_poller = asyncio.Event()

            async def _fake_poller() -> None:
                freq_req = radio._commands.get_freq(to_addr=radio._radio_addr)
                while not stop_poller.is_set():
                    await radio._send_civ_raw(
                        freq_req,
                        priority=Priority.BACKGROUND,
                        wait_response=False,
                        wait_dispatch=False,
                    )
                    await asyncio.sleep(1.0)

            poller_task = asyncio.create_task(_fake_poller())
            try:
                await virtual_clock.elapse(15.0)
            finally:
                stop_poller.set()
                poller_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await poller_task

            assert rig.probe_sends == []
        finally:
            try:
                await _drive(virtual_clock, radio.disconnect())
            finally:
                await rig.stop_all()


@pytest.mark.timeout(30)
async def test_queued_ptt_suppresses_probe_and_ptt_off_never_waits_behind_probe(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hard req #2 (LAN): a queued or owed TX command keeps the probe off the wire.

    Guard: main never probes, so this passes on main. Driven by the real
    watchdog ticks only. (a) A PTT-off held at the transport through an
    idle window: no ``19 00`` goes out, and the OFF is first on the wire
    when the transport frees. (b) Managed TX keyed through an idle window:
    no probe while keyed, and the release's OFF reaches the wire at once.
    """
    _install_virtual_time(virtual_clock, monkeypatch)
    rig = _MockLanRig(virtual_clock)
    with _patched_lan_stack(rig):
        radio = _build_lan_radio(rig)
        try:
            await _connect_lan(virtual_clock, radio)
            rig.probe_sends.clear()
            rig.ptt_writes.clear()

            # (a) The OFF is in flight at the transport across an idle window.
            gate = asyncio.Event()
            rig.send_gate = gate
            ptt_task = asyncio.create_task(radio.set_ptt(False))
            await virtual_clock.elapse(3.5)
            assert rig.probe_sends == []
            sent_at_gate = len(rig.sent_civ)
            gate.set()
            rig.send_gate = None
            await _drive(virtual_clock, ptt_task)
            await virtual_clock.elapse(0.05)
            assert [on for _, on in rig.ptt_writes] == [False]
            first_after_gate = rig.sent_civ[sent_at_gate]
            assert first_after_gate.command == 0x1C

            # (b) Keyed under managed TX through an idle window: no probe.
            runtime = radio._managed_tx_runtime
            assert runtime is not None
            await _drive(virtual_clock, runtime.request_fresh_ptt())
            key_transition = await _drive(virtual_clock, runtime.request_on(_OWNER))
            lease_id = key_transition.snapshot.lease_id
            assert lease_id is not None
            assert rig.radio_ptt_on is True
            rig.probe_sends.clear()
            rig.ptt_writes.clear()
            await virtual_clock.elapse(3.5)
            assert rig.probe_sends == []

            t_off = virtual_clock()
            off_task = asyncio.create_task(runtime.request_off(_OWNER, lease_id))
            await virtual_clock.elapse(0.05)
            assert rig.ptt_writes and rig.ptt_writes[0][1] is False
            assert rig.ptt_writes[0][0] - t_off < 0.05
            assert rig.probe_sends == []
            await _drive(virtual_clock, off_task)
            assert rig.radio_ptt_on is False
        finally:
            rig.send_gate = None
            try:
                await _drive(virtual_clock, radio.disconnect())
            finally:
                await rig.stop_all()


@pytest.mark.timeout(30)
async def test_serial_keyed_link_never_parks_a_probe_ahead_of_ptt_off(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hard req #2 (USB): a parked serial drain cannot hold the PTT-off.

    The fake writer's drain parks after any ``19 00`` it writes, the way a
    stalled USB port would hold the one serial writer. The radio is keyed
    (decoded PTT readback) and the link idles past the probe threshold.

    Guard: passes on main (no probe). RED on round 1, which admitted the
    probe while keyed, so its parked drain held the queued OFF off the wire.
    Then an owner stop from the keyed-then-released link: nothing goes on
    the wire as a probe from stop entry on.
    """
    _install_virtual_time(virtual_clock, monkeypatch)
    fake = CivSerialFake(model="IC-7300")
    wire = _spy_serial_wire(fake, virtual_clock, monkeypatch)
    link = SerialCivLink(
        device="civ-serial-fake",
        open_serial_connection=fake.open_serial_connection,
    )
    radio = _build_serial_radio("IC-7300", fake, link=link)
    drain_released = asyncio.Event()
    try:
        await _drive(virtual_clock, radio.connect())
        assert radio.radio_ready is True

        writer = link._writer
        assert writer is not None
        original_drain = writer.drain

        async def _drain_parks_after_probe() -> None:
            if wire and _is_probe_frame(wire[-1][1]):
                await drain_released.wait()
            await original_drain()

        monkeypatch.setattr(writer, "drain", _drain_parks_after_probe)

        # Key, and let the radio's own PTT readback record it.
        await _drive(virtual_clock, radio.set_ptt(True))
        ptt_read = build_civ_frame(radio._radio_addr, CONTROLLER_ADDR, 0x1C, sub=0x00)
        await _drive(
            virtual_clock,
            radio._send_civ_raw(
                ptt_read,
                priority=Priority.IMMEDIATE,
                wait_response=False,
                wait_dispatch=False,
            ),
        )
        await virtual_clock.elapse(0.2)
        assert fake.ptt is True
        assert radio._radio_state.ptt is True

        # Idle well past the probe threshold while keyed.
        t_idle = virtual_clock()
        await virtual_clock.elapse(3.5)
        assert [at for at, f in wire if at >= t_idle and _is_probe_frame(f)] == []

        # The OFF reaches the wire at once: nothing holds the writer.
        t_off = virtual_clock()
        off_task = asyncio.create_task(radio.set_ptt(False))
        await virtual_clock.elapse(0.1)
        offs = [
            at
            for at, f in wire
            if at >= t_off and f.command == 0x1C and f.sub == 0x00 and f.data == b"\x00"
        ]
        assert offs and offs[0] - t_off < 0.1
        await _drive(virtual_clock, off_task)

        # Owner stop: from its entry on, no probe reaches the wire.
        stop_entry = len(wire)
        await _drive(virtual_clock, radio.disconnect())
        await virtual_clock.elapse(3.0)
        assert [f for _, f in wire[stop_entry:] if _is_probe_frame(f)] == []
    finally:
        drain_released.set()
        await _drive(virtual_clock, radio.disconnect())


@pytest.mark.timeout(30)
async def test_no_probe_during_identity_hold_or_recovery_and_no_identity_mutation(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hard req #3: no probe while an identity owner or a recovery runs; a
    mismatching probe answer still counts as liveness without touching identity.

    RED on main: the first idle window sends no ``19 00`` (the helper's wire
    assertion), and later the mismatching answer never arrives. The two
    owner-gate legs alone are guards.
    """
    _install_virtual_time(virtual_clock, monkeypatch)
    rig = _MockLanRig(virtual_clock)
    with _patched_lan_stack(rig):
        radio = _build_lan_radio(rig)
        try:
            await _connect_lan(virtual_clock, radio)
            await _probe_due_window(virtual_clock, rig)
            rig.probe_sends.clear()

            # A running LAN identity owner: the watchdog's idle windows pass
            # with no probe.
            hold_gate = asyncio.Event()

            async def _parked_owner() -> None:
                await hold_gate.wait()

            radio._identity_read_task = asyncio.create_task(_parked_owner())
            try:
                await virtual_clock.elapse(3.5)
                assert rig.probe_sends == []
            finally:
                hold_gate.set()
                await radio._identity_read_task
                radio._identity_read_task = None

            # A running recovery: same.
            rec_gate = asyncio.Event()

            async def _parked_recovery() -> None:
                await rec_gate.wait()

            radio._civ_runtime._reconnect_task = asyncio.create_task(_parked_recovery())
            try:
                await virtual_clock.elapse(3.5)
                assert rig.probe_sends == []
            finally:
                rec_gate.set()
                await radio._civ_runtime._reconnect_task
                radio._civ_runtime._reconnect_task = None

            # Mismatching 19 00 answer to the probe updates liveness, NOT identity.
            before_identity = radio.connection_identity
            assert before_identity == RadioIdentity(
                status=RadioIdentityStatus.VERIFIED,
                expected_model="IC-7610",
                answered_model="IC-7610",
                answered_id="98",
            )
            rig.model_id = b"\x94"  # IC-7300 id on IC-7610 profile
            before_frame = radio.last_valid_frame_monotonic
            await virtual_clock.elapse(3.5)
            assert len(rig.probe_sends) >= 1
            assert radio.last_valid_frame_monotonic != before_frame
            assert radio.connection_identity == before_identity
        finally:
            try:
                await _drive(virtual_clock, radio.disconnect())
            finally:
                await rig.stop_all()


@pytest.mark.timeout(30)
async def test_stop_fences_probe_admission_from_stop_entry(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hard req #4: from the first statement of ``disconnect()`` on, no probe.

    The managed TX release at the head of ``disconnect()`` is widened to
    2.5 s (it still runs, after the wait) so eligible watchdog ticks fall
    inside the stop. The wire is checked from stop entry, not from when
    ``disconnect()`` returns.

    Guard: passes on main (no probe). RED on round 1, whose watchdog kept
    admitting probes while the owner awaited the managed TX teardown.
    """
    _install_virtual_time(virtual_clock, monkeypatch)
    rig = _MockLanRig(virtual_clock)
    with _patched_lan_stack(rig):
        radio = _build_lan_radio(rig)
        try:
            await _connect_lan(virtual_clock, radio)
            # Enter the stop where the next watchdog tick owes a probe.
            await _probe_due_window(virtual_clock, rig)
            release = radio._shutdown_managed_tx

            async def _slow_release() -> None:
                await asyncio.sleep(2.5)
                await release()

            monkeypatch.setattr(radio, "_shutdown_managed_tx", _slow_release)
            probes_at_entry = len(rig.probe_sends)
            await _drive(virtual_clock, radio.disconnect())
            await virtual_clock.elapse(5.0)
            assert len(rig.probe_sends) == probes_at_entry
        finally:
            try:
                await _drive(virtual_clock, radio.disconnect())
            finally:
                await rig.stop_all()


@pytest.mark.timeout(30)
async def test_no_probe_for_profile_without_get_transceiver_id(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Profile without ``get_transceiver_id`` sends zero probes and logs once.

    Guard: passes on main (no probe there).
    """
    _install_virtual_time(virtual_clock, monkeypatch)

    profile_no_id = _no_id_profile("IC-7610")

    rig = _MockLanRig(virtual_clock)
    with _patched_lan_stack(rig), caplog.at_level(logging.WARNING):
        radio = _build_lan_radio(rig, profile=profile_no_id)
        try:
            # Seed initial frame once pump is live so startup ready completes.
            async def _seed_frame_after_open() -> None:
                while radio._conn_state is not RadioConnectionState.CONNECTED:
                    await asyncio.sleep(0.05)
                assert rig.current_civ_transport is not None
                rig.current_civ_transport.inject_civ(
                    build_civ_frame(
                        CONTROLLER_ADDR,
                        _IC7610_ADDR,
                        0x03,
                        data=bcd_encode(14_074_000),
                    )
                )

            seed_task = asyncio.create_task(_seed_frame_after_open())
            await _connect_lan(virtual_clock, radio)
            await _drive(virtual_clock, seed_task)
            assert radio.radio_ready is True

            undeclared_at_connect = [
                r
                for r in caplog.records
                if "get_transceiver_id is not declared" in r.getMessage()
            ]
            assert len(undeclared_at_connect) == 1

            await virtual_clock.elapse(20.0)
            assert rig.probe_sends == []
            undeclared_after_idle = [
                r
                for r in caplog.records
                if "get_transceiver_id is not declared" in r.getMessage()
            ]
            assert len(undeclared_after_idle) == 1
        finally:
            try:
                await _drive(virtual_clock, radio.disconnect())
            finally:
                await rig.stop_all()


@pytest.mark.timeout(30)
async def test_stale_generation_or_foreign_address_frame_does_not_set_ready(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Readiness comes ONLY from a current-generation frame passing address gates.

    RED on main: main sets stream readiness on any CI-V-port packet longer
    than the header (step 1). The readiness flags are set by hand only as
    the starting state; every change after that comes from routed packets.
    """
    _install_virtual_time(virtual_clock, monkeypatch)
    rig = _MockLanRig(virtual_clock)
    with _patched_lan_stack(rig):
        radio = _build_lan_radio(rig)
        try:
            await _connect_lan(virtual_clock, radio)
            civ_t = rig.current_civ_transport
            assert civ_t is not None

            radio._civ_stream_ready = False
            radio._civ_recovering = True

            # 1) Non-CI-V payload longer than CIV_HEADER_SIZE on CI-V UDP port.
            civ_t.inject_raw_udp(b"\x00" * (CIV_HEADER_SIZE + 8))
            await virtual_clock.elapse(0.25)
            assert radio._civ_stream_ready is False
            assert radio.radio_ready is False

            # 2) Foreign radio address (0x94 != 0x98).
            civ_t.inject_civ(
                build_civ_frame(CONTROLLER_ADDR, 0x94, 0x03, data=bcd_encode(7_074_000))
            )
            await virtual_clock.elapse(0.25)
            assert radio._civ_stream_ready is False

            # 3) Controller echo (from_addr == 0xE0, to_addr == 0x98).
            civ_t.inject_civ(build_civ_frame(_IC7610_ADDR, CONTROLLER_ADDR, 0x03))
            await virtual_clock.elapse(0.25)
            assert radio._civ_stream_ready is False

            # 4) Foreign destination address (to_addr == 0xE1 not in (0xE0, 0x00)).
            civ_t.inject_civ(
                build_civ_frame(0xE1, _IC7610_ADDR, 0x03, data=bcd_encode(7_074_000))
            )
            await virtual_clock.elapse(0.25)
            assert radio._civ_stream_ready is False

            # 5) Stale-generation frame routed directly.
            stale_frame = parse_civ_frame(
                build_civ_frame(
                    CONTROLLER_ADDR, _IC7610_ADDR, 0x03, data=bcd_encode(7_074_000)
                )
            )
            await radio._civ_runtime._route_civ_frame(
                stale_frame, generation=radio._civ_epoch - 1
            )
            assert radio._civ_stream_ready is False

            # 6) soft_reconnect fast noop path does not fake ready or re-stamp.
            stamp_before = radio._last_civ_data_received
            await virtual_clock.elapse(1.0)
            await _drive(virtual_clock, radio.soft_reconnect())
            assert radio._civ_stream_ready is False
            assert radio._last_civ_data_received == stamp_before

            # 7) Qualifying current-generation frame from the configured radio -> ready!
            civ_t.inject_civ(
                build_civ_frame(
                    CONTROLLER_ADDR, _IC7610_ADDR, 0x03, data=bcd_encode(14_074_000)
                )
            )
            await virtual_clock.elapse(0.1)
            assert radio._civ_stream_ready is True
            assert radio._civ_recovering is False
            assert radio.radio_ready is True
        finally:
            try:
                await _drive(virtual_clock, radio.disconnect())
            finally:
                await rig.stop_all()


@pytest.mark.timeout(30)
async def test_c6_leftover_recovering_flag_cleared_and_next_notice_accepted(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C6: ``_watchdog_recover`` clears ``_civ_recovering`` even when exiting
    non-CONNECTED or cancelled without replacement, so the next notice runs.

    RED on main: main's ``finally`` clears the flag only when CONNECTED.
    """
    _install_virtual_time(virtual_clock, monkeypatch)
    rig = _MockLanRig(virtual_clock)
    with _patched_lan_stack(rig):
        radio = _build_lan_radio(rig)
        try:
            await _connect_lan(virtual_clock, radio)

            async def _noop_cleanup() -> None:
                radio._conn_state = RadioConnectionState.RECONNECTING
                radio._civ_recovering = True

            async def _failing_reconnect() -> None:
                raise RuntimeError("unexpected non-CONNECTED exit")

            with (
                patch.object(radio, "_force_cleanup_civ", _noop_cleanup),
                patch.object(radio, "soft_reconnect", _failing_reconnect),
                patch.object(radio._civ_runtime, "start_data_watchdog", lambda: None),
            ):
                await radio._civ_runtime._watchdog_recover()

            # No recovery is running now -> _civ_recovering must be cleared.
            assert radio._civ_recovering is False

            # Once CONNECTED again, the next session-free notice is accepted!
            radio._conn_state = RadioConnectionState.CONNECTED
            spawned: list[str | None] = []

            def _record_spawn(
                *,
                full_reconnect_reason: str | None = None,
                preempt: asyncio.Task[None] | None = None,
            ) -> asyncio.Task[None]:
                _ = preempt
                spawned.append(full_reconnect_reason)
                return asyncio.create_task(asyncio.sleep(0))

            with patch.object(
                radio._civ_runtime, "_spawn_recovery_task", side_effect=_record_spawn
            ):
                accepted = radio._civ_runtime.request_recovery_now(
                    "radio reported the LAN session free (conninfo busy=0)"
                )
            await virtual_clock.elapse(0.01)
            assert accepted is True
            assert len(spawned) == 1
        finally:
            try:
                await _drive(virtual_clock, radio.disconnect())
            finally:
                await rig.stop_all()
