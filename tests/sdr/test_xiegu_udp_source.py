"""Loopback UDP tests for the radio-LAN IQ source (MOR-4398)."""

from __future__ import annotations

import asyncio
import socket
import struct
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest

from rigplane.sdr import IqBlock, IqScopeSink, IqSource, UdpIqSourceSpec
from rigplane.sdr.controller import SdrScopeController, TX_HOLD_S
from rigplane.sdr.types import IqDisplayConfig
from rigplane.sdr.scope_source import IqFftSource
from unittest.mock import Mock
from rigplane.sdr.xiegu_udp_source import XieguUdpIqSource, encode_tune
from rigplane.testing.timing import ManualClock, wait_until

_FIXTURE = Path(__file__).parents[1] / "fixtures/sdr/xiegu_udp_g7250_20_datagrams.bin"


def _fixture_datagrams() -> list[bytes]:
    raw = _FIXTURE.read_bytes()
    datagrams = []
    offset = 0
    while offset < len(raw):
        size = struct.unpack_from("<H", raw, offset)[0]
        offset += 2
        datagrams.append(raw[offset : offset + size])
        offset += size
    assert len(datagrams) == 20
    assert all(len(datagram) == 768 for datagram in datagrams)
    return datagrams


def _spec(radio_port: int, receive_port: int = 0, host="127.0.0.1") -> UdpIqSourceSpec:
    return UdpIqSourceSpec(
        host=host,
        radio_port=radio_port,
        receive_port=receive_port,
        sample_rate_hz=48_000,
        samples_per_datagram=192,
        center_offset_hz=8000,
        usable_bandwidth_hz=40_000,
        tune_min_hz=100_000,
        tune_max_hz=54_000_000,
    )


@dataclass
class _Harness:
    source: XieguUdpIqSource
    radio: socket.socket
    clock: ManualClock
    blocks: list[IqBlock]

    @property
    def receive_port(self) -> int:
        port = self.source.bound_receive_port
        assert port is not None, "source must be open to know the bound port"
        return port

    def send(self, payload: bytes, *, count: int = 1) -> None:
        for _ in range(count):
            self.radio.sendto(payload, ("127.0.0.1", self.receive_port))

    def command(self, timeout: float = 0.15) -> bytes | None:
        self.radio.settimeout(timeout)
        try:
            return self.radio.recvfrom(64)[0]
        except TimeoutError:
            return None

    def wait_for(self, count: int) -> list[IqBlock]:
        wait_until(lambda: len(self.blocks) >= count)
        return list(self.blocks)


@contextmanager
def _source(
    *,
    center_hz: int | None = None,
    opened: bool = True,
    start_grace_s: float = 0.1,
    start_settle_s: float = 0.1,
    stall_s: float = 1.0,
    host: str = "127.0.0.1",
    resolver: Callable[[str], str] = socket.gethostbyname,
    clock: ManualClock | None = None,
) -> Iterator[_Harness]:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as radio:
        radio.bind(("127.0.0.1", 0))
        clock = clock if clock is not None else ManualClock()
        source = XieguUdpIqSource(
            _spec(int(radio.getsockname()[1]), host=host),
            clock=clock,
            start_grace_s=start_grace_s,
            start_settle_s=start_settle_s,
            stall_s=stall_s,
            resolver=resolver,
        )
        blocks: list[IqBlock] = []
        source.on_block(blocks.append)
        if center_hz is not None:
            source.set_center_freq(center_hz)
        if opened:
            source.open()
        try:
            yield _Harness(source, radio, clock, blocks)
        finally:
            source.close()


def test_encode_tune_matches_the_measured_wire_bytes() -> None:
    assert encode_tune(7_175_000) == bytes.fromhex("aa5555aa000100000000006d7b58")


async def test_stop_revokes_udp_start_before_executor_and_cannot_miss_tx(
    virtual_clock, monkeypatch
):
    from rigplane.sdr import scope_source as source_module
    from rigplane.sdr import stream_hub as hub_module

    virtual_clock.scope_to(monkeypatch, source_module)
    original_to_thread = asyncio.to_thread
    executor_entered = asyncio.Event()
    release_executor = asyncio.Event()

    async def delayed_teardown(function):
        executor_entered.set()
        await release_executor.wait()
        return await original_to_thread(function)

    # The stream hub closes the provider, so its executor hop is the one to hold.
    monkeypatch.setattr(hub_module.asyncio, "to_thread", delayed_teardown)
    provider = XieguUdpIqSource(_spec(12345), clock=virtual_clock)
    sock = Mock(spec_set=socket.socket)

    def opened():
        provider._is_open = True
        provider._socket = sock
        provider._peer_host = "127.0.0.1"
        provider._opened_at_s = virtual_clock() - 10

    monkeypatch.setattr(provider, "open", opened)
    close = Mock()
    monkeypatch.setattr(provider, "close", close)
    source = IqFftSource(provider, start_worker=False)
    await source.start()
    # The reader is this thread: open() itself runs on an executor thread.
    provider._thread = threading.current_thread()
    provider.set_center_freq(7_183_000)
    provider.set_start_allowed_until(virtual_clock() + 100)
    await virtual_clock.elapse(2)
    provider._maybe_start(virtual_clock())
    sock.sendto.assert_called_once_with(encode_tune(7_175_000), ("127.0.0.1", 12345))
    sock.sendto.reset_mock()
    await virtual_clock.elapse(2)
    stopped = asyncio.create_task(source.stop())
    try:
        await executor_entered.wait()
        assert not stopped.done()
        close.assert_not_called()
        assert provider._start_allowed_until is None
        source.on_radio_state(7_175_000, True)
        provider._maybe_start(virtual_clock())
        sock.sendto.assert_not_called()
    finally:
        release_executor.set()
        await stopped
    close.assert_called_once_with()


def test_facts_and_protocol_are_slaved_without_opening() -> None:
    with _source(opened=False) as harness:
        source = harness.source
        assert isinstance(source, IqSource)
        assert source.facts.tuning == "slaved"
        assert source.facts.center_offset_hz == 8000
        assert source.facts.usable_bandwidth_hz == 40_000
        assert source.sample_rate_hz == 48_000
        assert source.frequency_range_hz() == (100_000, 54_000_000)
        assert source.center_freq_hz == 0
        assert source.bound_receive_port is None


def test_fixture_replay_emits_scaled_complex64_blocks_at_recorded_centre() -> None:
    datagrams = _fixture_datagrams()
    with _source(center_hz=7_183_000) as harness:
        harness.source.open()  # idempotent
        for datagram in datagrams:
            harness.send(datagram)
        blocks = harness.wait_for(2)

    samples = np.concatenate([block.samples for block in blocks])
    assert len(samples) == 20 * 192
    assert all(block.center_freq_hz == 7_183_000 for block in blocks)
    assert all(block.sample_rate_hz == 48_000 for block in blocks)
    assert all(block.samples.dtype == np.complex64 for block in blocks)
    first_i, first_q = struct.unpack_from("<hh", datagrams[0])
    assert samples[0] == np.complex64((first_i + 1j * first_q) / 32768)


def test_no_block_is_emitted_before_a_centre_is_recorded() -> None:
    with _source() as harness:
        harness.send(bytes(768), count=10)
        harness.send(bytes(767))  # ordered behind the valid datagrams
        wait_until(lambda: harness.source.dropped_datagrams == 1)
        assert harness.blocks == []


def test_bad_length_and_other_sender_are_dropped_without_samples() -> None:
    with _source(center_hz=7_183_000) as harness:
        harness.send(bytes(767))
        wait_until(lambda: harness.source.dropped_datagrams == 1)
        assert harness.blocks == []
    with _source(center_hz=7_183_000, host="127.0.0.2") as harness:
        harness.send(bytes(768))
        wait_until(lambda: harness.source.dropped_datagrams == 1)
        assert harness.blocks == []


def test_receive_port_is_exclusive_while_open_and_released_on_close() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as radio:
        radio.bind(("127.0.0.1", 0))
        radio_port = int(radio.getsockname()[1])
        first = XieguUdpIqSource(_spec(radio_port), start_grace_s=100.0)
        blocks: list[IqBlock] = []
        first.on_block(blocks.append)
        first.set_center_freq(7_183_000)
        first.open()
        sock = first._socket
        try:
            port = first.bound_receive_port
            assert port is not None
            # Race-free: FIRST holds ``port``, so a second source asking for
            # that very number is refused by the live collision.
            second = XieguUdpIqSource(_spec(radio_port, port), start_grace_s=100.0)
            try:
                with pytest.raises(OSError, match=str(port)):
                    second.open()
                assert second.is_open is False
            finally:
                second.close()

            for _ in range(10):
                radio.sendto(bytes(768), ("127.0.0.1", port))
            wait_until(lambda: len(blocks) >= 1)
            assert first.is_open is True
        finally:
            first.close()
        # Closed: the socket itself is closed, not merely reported so.
        assert sock is not None and sock.fileno() == -1
        assert first.is_open is False
        assert first.bound_receive_port is None

        # MOR-4475: a new source opens afterwards on an OS-picked port
        # (``receive_port=0``). Rebinding the number FIRST released would
        # race any other process that takes it in between on a busy host.
        reopened = XieguUdpIqSource(_spec(radio_port), start_grace_s=100.0)
        try:
            reopened.open()
            assert reopened.is_open is True
            assert reopened.bound_receive_port is not None
        finally:
            reopened.close()


def test_already_flowing_stream_never_causes_a_tune_command() -> None:
    with _source(center_hz=7_183_000, stall_s=10.0) as harness:
        harness.send(bytes(768), count=10)
        harness.wait_for(1)
        harness.clock.advance(1.0)
        harness.send(bytes(768), count=10)
        harness.wait_for(2)
        assert harness.command() is None


def test_standalone_settled_centre_starts_iq_once_per_stall_interval() -> None:
    with _source(center_hz=7_183_000) as harness:
        harness.clock.advance(0.2)
        assert harness.command(timeout=2.0) == encode_tune(7_175_000)
        harness.clock.advance(0.5)
        assert harness.command() is None


def test_controller_display_offset_does_not_change_the_startup_vfo_write() -> None:
    with _source(opened=False) as harness:
        controller = SdrScopeController(
            harness.source,
            Mock(spec=IqScopeSink),
            IqDisplayConfig(freq_offset_hz=1000),
            clock=harness.clock,
        )
        controller.on_radio_state(7_100_000, False, harness.clock() + 1.0)
        harness.source.open()
        harness.clock.advance(0.2)
        assert harness.command(timeout=2.0) == encode_tune(7_100_000)


def test_changing_centre_defers_the_vfo_write() -> None:
    with _source(start_grace_s=0.0, start_settle_s=0.25, stall_s=1.0) as harness:
        for index in range(6):
            harness.clock.advance(0.1)
            harness.source.set_center_freq(7_183_000 + index * 1000)
        assert harness.command() is None


def test_no_recorded_centre_means_no_vfo_write() -> None:
    with _source(start_grace_s=0.0, start_settle_s=0.0) as harness:
        harness.clock.advance(10.0)
        assert harness.command() is None


@pytest.mark.parametrize("center_hz", [99_999, 54_008_001])
def test_out_of_range_vfo_means_no_tune_command(center_hz: int) -> None:
    with _source(center_hz=center_hz, start_grace_s=0.0, start_settle_s=0.0) as harness:
        harness.clock.advance(10.0)
        assert harness.command() is None


def test_stalled_follows_datagram_gaps_and_recovery() -> None:
    with _source() as harness:
        assert harness.source.stalled is False
        harness.clock.advance(2.1)
        wait_until(lambda: harness.source.stalled)
        harness.send(bytes(768))
        harness.send(bytes(767))
        wait_until(lambda: harness.source.dropped_datagrams == 1)
        assert harness.source.stalled is False


def test_fixed_rate_and_idempotent_close_send_nothing() -> None:
    with _source(center_hz=7_183_000, start_grace_s=100.0) as harness:
        with pytest.raises(ValueError, match="sample_rate"):
            harness.source.set_sample_rate(96_000)
        harness.source.set_sample_rate(48_000)
        harness.source.set_gain(None)
        harness.source.close()
        harness.source.close()
        assert harness.source.center_freq_hz == 0
        assert harness.command() is None


@pytest.mark.parametrize("field", ["start_grace_s", "start_settle_s", "stall_s"])
@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_nonfinite_timing_is_rejected(field: str, value: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        with _source(opened=False, **{field: value}):
            pass


def test_stale_resolver_isolated_across_reopen() -> None:
    started, release = threading.Event(), threading.Event()
    calls = 0

    def resolve(host: str) -> str:
        nonlocal calls
        calls += 1
        assert threading.current_thread().name == "XieguUdpIqSource-reader"
        if calls == 1:
            started.set()
            release.wait(5)
        return "127.0.0.1"

    with _source(center_hz=7_183_000, host="localhost", resolver=resolve) as harness:
        wait_until(lambda: started.is_set())
        old_thread = harness.source._thread
        harness.source.close()
        harness.source.set_center_freq(7_183_000)
        harness.source.open()
        harness.send(bytes(768), count=10)
        harness.wait_for(1)

        release.set()
        old_thread.join(timeout=2)
        assert not old_thread.is_alive()
        harness.send(bytes(768), count=10)
        harness.wait_for(2)
        assert harness.source.is_open is True
        assert harness.source.center_freq_hz == 7_183_000


def test_transient_resolution_failure_recovers_with_single_tune() -> None:
    """A failed resolve sends nothing; recovery emits the one deferred VFO write.

    While the peer is unresolvable no tune can go out (mirrors
    ``test_failed_peer_refresh_blocks_commands_until_retry``). Once the
    resolver recovers, the settled, stalled source legitimately emits the
    one deferred VFO write (as ``test_stall_refreshes_peer_before_sending``
    expects after a stall) -- the old unconditional ``command() is None``
    after recovery raced the reader's 50 ms loop and flaked (MOR-4214):
    when the reader iterated before the test's datagrams arrived, that
    legitimate tune was already in the socket buffer.
    """
    failed = threading.Event()
    attempts = 0

    def resolve(host: str) -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            failed.set()
            raise socket.gaierror("temporary resolution failure")
        return "127.0.0.1"

    with _source(
        center_hz=7_183_000,
        host="radio.invalid",
        resolver=resolve,
        start_grace_s=0.0,
        start_settle_s=0.0,
    ) as harness:
        wait_until(lambda: failed.is_set())
        harness.send(bytes(768), count=10)
        wait_until(lambda: harness.source.dropped_datagrams == 10)
        assert harness.source.is_open is True
        assert harness.blocks == []
        assert harness.command() is None

        harness.clock.advance(0.5)
        harness.send(bytes(768), count=10)
        wait_until(lambda: harness.source.dropped_datagrams == 20)
        assert attempts == 1
        assert harness.source.stalled is False
        assert harness.command() is None

        harness.clock.advance(0.5)
        assert harness.source.stalled is True
        wait_until(lambda: attempts == 2)
        # Drain the one legitimate recovery tune BEFORE streaming again:
        # with no datagrams in flight the reader's next iteration must
        # emit it, so this is deterministic, unlike asserting on whatever
        # the reader happened to do before our datagrams arrived.
        assert harness.command(timeout=2.0) == encode_tune(7_175_000)
        harness.send(bytes(768), count=10)
        blocks = harness.wait_for(1)
        assert len(blocks[0].samples) == 1920
        assert harness.source.is_open is True
        assert harness.command() is None


def test_malformed_radio_datagram_marks_next_block_overflowed() -> None:
    with _source(center_hz=7_183_000) as harness:
        harness.send(bytes(768))
        harness.send(bytes(767))
        harness.send(bytes(768), count=10)
        blocks = harness.wait_for(2)

    assert len(blocks[0].samples) == 192
    assert blocks[0].overflow is False
    assert blocks[1].overflow is True


def test_unknown_centre_discard_marks_only_next_block_overflowed() -> None:
    with _source(center_hz=7_183_000) as harness:
        harness.send(bytes(768), count=10)
        harness.wait_for(1)
        harness.source.set_center_freq(0)
        harness.clock.advance(0.1)
        harness.send(bytes(768))
        wait_until(lambda: harness.source._last_valid_s == 0.1)
        harness.source.set_center_freq(7_183_000)
        harness.send(bytes(768), count=20)
        blocks = harness.wait_for(3)
    assert [block.overflow for block in blocks] == [False, True, False]


def test_stall_refreshes_peer_before_sending(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = []
    destinations = []
    real_sendto = socket.socket.sendto

    def resolve(host: str) -> str:
        attempts.append(host)
        return "127.0.0.2" if len(attempts) == 1 else "127.0.0.1"

    def sendto(sock: socket.socket, data: bytes, address: tuple[str, int]) -> int:
        if data == encode_tune(7_175_000):
            destinations.append(address[0])
        return real_sendto(sock, data, address)

    monkeypatch.setattr(socket.socket, "sendto", sendto)
    with _source(center_hz=7_183_000, resolver=resolve, start_grace_s=10.0) as harness:
        wait_until(lambda: len(attempts) == 1)
        harness.clock.advance(1.0)
        wait_until(lambda: len(attempts) >= 2)
        harness.send(bytes(768), count=10)
        harness.wait_for(1)
        harness.clock.advance(10.0)
        assert harness.command(timeout=2.0) == encode_tune(7_175_000)
        assert destinations and all(host == "127.0.0.1" for host in destinations)


def test_failed_peer_refresh_blocks_commands_until_retry() -> None:
    attempts = []

    def resolve(host: str) -> str:
        attempts.append(host)
        if len(attempts) == 2:
            raise socket.gaierror("refresh failed")
        return "127.0.0.1"

    with _source(center_hz=7_183_000, resolver=resolve, start_grace_s=10.0) as harness:
        wait_until(lambda: len(attempts) == 1)
        harness.clock.advance(10.0)
        wait_until(lambda: len(attempts) == 2)
        assert harness.command() is None
        harness.clock.advance(1.0)
        assert harness.command(timeout=2.0) == encode_tune(7_175_000)


def test_a_resolve_slower_than_the_stall_still_sends_the_tune(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-4411: the resolve-retry deadline is scheduled from when the
    lookup completes, not from when it started.

    With a lookup slower than the stall, the old pre-computed deadline was
    already expired by the time the loop resumed, so while wrong-peer
    datagrams kept arriving (a radio that changed address) the reader
    re-resolved on every pass and the restart tune stayed suppressed: the
    stream never came back."""
    clock = ManualClock()
    attempts: list[str] = []
    tunes: list[tuple[str, int]] = []
    real_sendto = socket.socket.sendto

    def resolve(host: str) -> str:
        attempts.append(host)
        clock.advance(5.0)  # each lookup outlasts the 1 s stall
        return "127.0.0.9"  # never the host the junk below comes from

    def sendto(sock: socket.socket, data: bytes, address: tuple[str, int]) -> int:
        if data == encode_tune(7_175_000):
            tunes.append(address)
        return real_sendto(sock, data, address)

    monkeypatch.setattr(socket.socket, "sendto", sendto)
    with _source(
        center_hz=7_183_000,
        host="radio.invalid",
        resolver=resolve,
        clock=clock,
    ) as harness:
        # Wrong-peer datagrams keep the receive path busy: every one of
        # them re-reads the clock after the lookup, the exact shape a live
        # radio that moved address has.
        for batch in range(1, 4):
            harness.send(bytes(768), count=10)
            wait_until(
                lambda: harness.source.dropped_datagrams >= 10 * batch,
                description=f"junk batch {batch} observed as wrong-peer",
            )
        # The restart tune went out exactly once, to the freshly resolved
        # peer, and the peer then settled: no resolve churn and no second
        # tune while the clock stands still (the next retry is a full
        # stall away).
        wait_until(
            lambda: len(tunes) == 1,
            description="the restart tune after the slow lookup",
        )
        assert tunes == [("127.0.0.9", harness.radio.getsockname()[1])]
        assert attempts == ["radio.invalid"]
        assert harness.command() is None


def test_connection_refused_does_not_end_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_recvfrom = socket.socket.recvfrom
    refused = threading.Event()

    def recvfrom(sock: socket.socket, size: int) -> tuple[bytes, tuple[str, int]]:
        if sock.getsockname()[0] == "0.0.0.0" and not refused.is_set():
            refused.set()
            raise ConnectionRefusedError("transient radio loss")
        return real_recvfrom(sock, size)

    monkeypatch.setattr(socket.socket, "recvfrom", recvfrom)
    with _source(center_hz=7_183_000) as harness:
        wait_until(refused.is_set)
        harness.send(bytes(768), count=10)
        harness.wait_for(1)
        assert harness.source.is_open is True


def test_connection_reset_does_not_end_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    real_recvfrom = socket.socket.recvfrom
    reset, terminal = threading.Event(), threading.Event()

    def recvfrom(sock: socket.socket, size: int) -> tuple[bytes, tuple[str, int]]:
        if sock.getsockname()[0] == "0.0.0.0" and not reset.is_set():
            reset.set()
            raise ConnectionResetError("transient radio loss")
        return real_recvfrom(sock, size)

    monkeypatch.setattr(socket.socket, "recvfrom", recvfrom)
    original_start = XieguUdpIqSource._maybe_start

    def maybe_start(source: XieguUdpIqSource, now: float) -> None:
        if terminal.is_set():
            raise OSError("terminal reader failure outside recvfrom")
        original_start(source, now)

    monkeypatch.setattr(XieguUdpIqSource, "_maybe_start", maybe_start)
    with _source(center_hz=7_183_000) as harness:
        wait_until(lambda: reset.is_set())
        harness.send(bytes(768), count=10)
        harness.wait_for(1)
        assert harness.source.is_open is True

        terminal.set()
        wait_until(lambda: not harness.source.is_open)
        assert harness.source.center_freq_hz == 0
        terminal.clear()
        harness.source.open()
        harness.clock.advance(10.0)
        assert harness.command() is None
        harness.source.set_center_freq(7_183_000)
        harness.send(bytes(768), count=10)
        harness.wait_for(2)


async def test_start_and_retry_need_fresh_rx_through_transmit_hold(virtual_clock):
    with _source(
        opened=False, start_grace_s=0, start_settle_s=0, stall_s=1, clock=virtual_clock
    ) as harness:
        source = harness.source
        controller = SdrScopeController(
            source, Mock(spec=IqScopeSink), IqDisplayConfig(), clock=virtual_clock
        )
        controller.on_radio_state(7_175_000, tx_active=True)
        source.open()
        assert harness.command() is None
        controller.on_radio_state(7_175_000, tx_active=False)
        assert harness.command() is None
        controller.on_radio_state(
            7_175_000, tx_active=False, rx_until_s=virtual_clock() + 1
        )
        await virtual_clock.elapse(TX_HOLD_S - 0.01)
        controller.tick()
        assert harness.command() is None
        await virtual_clock.elapse(0.02)
        controller.tick()
        assert harness.command(timeout=1) == encode_tune(7_175_000)
        await virtual_clock.elapse(1.1)
        assert harness.command() is None
        controller.on_radio_state(
            7_175_000, tx_active=False, rx_until_s=virtual_clock() + 1
        )
        assert harness.command(timeout=1) == encode_tune(7_175_000)
