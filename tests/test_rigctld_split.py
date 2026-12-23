"""Split command errors and live relative reads through real rigctld TCP."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from rigplane.commands import parse_civ_frame
from rigplane.commands.command_map import CommandMap
from rigplane.commands.commander import IcomCommander
from rigplane.core.exceptions import CommandError
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import FreshnessClock
from rigplane.profiles import get_radio_profile
import rigplane.rigctld.handler as rigctld_handler_module
import rigplane.runtime._civ_rx as civ_rx_module
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.types import Mode
from test_controller_authority import Safety
from test_rigctld_wsjtx_split_mk2 import (
    MODELS,
    _assert_no_relative_overlays,
    _client,
    _exchange,
    _peer,
    _rf_state,
)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize(
    ("command", "expected", "remaining"),
    [
        (b"s\n", b"0\n", b"VFOA\n"),
        (b"i\n", b"7076000\n", b""),
        (b"x\n", b"PKTLSB\n", b"1800\n"),
    ],
)
async def test_stale_live_split_reads(
    monkeypatch, virtual_clock: VirtualClock, model, command, expected, remaining
):
    virtual_clock.scope_to(monkeypatch, rigctld_handler_module)
    virtual_clock.scope_to(monkeypatch, civ_rx_module)
    monkeypatch.setattr(FreshnessClock, "now", lambda self: virtual_clock.now)
    async with _peer(model) as (radio, peer, _server, reader, writer):
        stale_stamp = virtual_clock.now - 30
        radio.last_valid_frame_monotonic = stale_stamp
        assert await _exchange(writer, reader, command) == expected
        if remaining:
            assert await asyncio.wait_for(reader.readline(), 2) == remaining
        assert peer.requests
        assert radio.last_valid_frame_monotonic == virtual_clock.now


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    ("command", "expected"),
    [(b"s\n", b"0\n"), (b"i\n", b"RPRT -4\n"), (b"x\n", b"RPRT -4\n")],
)
async def test_stale_split_reads_keep_dual_receiver_capability_errors(
    monkeypatch, virtual_clock: VirtualClock, command, expected
):
    virtual_clock.scope_to(monkeypatch, rigctld_handler_module)
    virtual_clock.scope_to(monkeypatch, civ_rx_module)
    monkeypatch.setattr(FreshnessClock, "now", lambda self: virtual_clock.now)
    profile = replace(get_radio_profile("IC-7610"), split_tx_target="none")
    async with _peer("IC-7610", profile=profile) as (
        radio,
        _peer_transport,
        _server,
        reader,
        writer,
    ):
        radio.last_valid_frame_monotonic = virtual_clock.now - 30
        assert await _exchange(writer, reader, command) == expected
        if command == b"s\n":
            assert await asyncio.wait_for(reader.readline(), 2) == b"VFOA\n"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", MODELS)
async def test_stale_cached_read_refuses_then_live_split_read_recovers(
    monkeypatch, virtual_clock: VirtualClock, model
):
    virtual_clock.scope_to(monkeypatch, rigctld_handler_module)
    virtual_clock.scope_to(monkeypatch, civ_rx_module)
    monkeypatch.setattr(FreshnessClock, "now", lambda self: virtual_clock.now)
    async with _peer(model) as (radio, peer, _server, reader, writer):
        radio.last_valid_frame_monotonic = virtual_clock.now - 30
        assert await _exchange(writer, reader, b"f\n") == b"RPRT -5\n"
        assert not peer.requests
        assert await _exchange(writer, reader, b"i\n") == b"7076000\n"
        assert await _exchange(writer, reader, b"f\n") == b"14074000\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("command", [b"s\n", b"i\n", b"x\n", b"f\n", b"F 14074000\n"])
async def test_link_down_refuses_split_reads_cached_reads_and_ordinary_writes(
    model, command
):
    async with _peer(model) as (radio, peer, _server, reader, writer):
        radio._connected = False
        assert await _exchange(writer, reader, command) == b"RPRT -5\n"
        assert not peer.requests
        assert not peer.ptt_writes


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
async def test_link_down_unkey_is_attempted_and_answers_the_radio_result(model):
    """MOR-1814: the link-loss gate no longer answers ``T 0`` itself.

    The release takes the normal path and the radio reports its own outcome:
    here the backend is disconnected, so it refuses the write before the wire
    and the client sees that (``EIO``), not the gate's ``ETIMEOUT``.
    """
    async with _peer(model) as (radio, peer, _server, reader, writer):
        radio._connected = False
        assert await _exchange(writer, reader, b"T 0\n") == b"RPRT -6\n"
        assert not peer.requests
        assert not peer.ptt_writes


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", MODELS)
async def test_stale_unkey_reaches_radio(
    monkeypatch, virtual_clock: VirtualClock, model
):
    virtual_clock.scope_to(monkeypatch, rigctld_handler_module)
    virtual_clock.scope_to(monkeypatch, civ_rx_module)
    monkeypatch.setattr(FreshnessClock, "now", lambda self: virtual_clock.now)
    async with _peer(model) as (radio, peer, _server, reader, writer):
        radio.last_valid_frame_monotonic = virtual_clock.now - 30
        assert await _exchange(writer, reader, b"T 0\n") == b"RPRT 0\n"
        assert peer.ptt_writes == [False]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("observed", [None, 0, 1, "0"])
async def test_invalid_live_split_status_never_falls_back_to_cache(
    monkeypatch, virtual_clock: VirtualClock, model, stale, observed
):
    virtual_clock.scope_to(monkeypatch, rigctld_handler_module)
    virtual_clock.scope_to(monkeypatch, civ_rx_module)
    monkeypatch.setattr(FreshnessClock, "now", lambda self: virtual_clock.now)
    async with _peer(model) as (radio, peer, server, reader, writer):

        async def read_split():
            return observed

        server._state_store.apply_current(
            Observation(
                path=FieldPath.global_("tx_state", "split"),
                value=True,
                source=SourceMetadata(source="test", provider="tests"),
                timestamp_monotonic=virtual_clock.now,
                max_age=60,
            )
        )
        monkeypatch.setattr(radio, "read_split", read_split)
        radio.last_valid_frame_monotonic = virtual_clock.now - (30 if stale else 0)
        assert await _exchange(writer, reader, b"s\n") == b"RPRT -11\n"
        assert not peer.requests


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("stale", [False, True])
async def test_split_status_without_live_reader_keeps_cache_gate(
    monkeypatch, virtual_clock: VirtualClock, model, stale
):
    virtual_clock.scope_to(monkeypatch, rigctld_handler_module)
    virtual_clock.scope_to(monkeypatch, civ_rx_module)
    monkeypatch.setattr(FreshnessClock, "now", lambda self: virtual_clock.now)
    async with _peer(model) as (radio, peer, server, reader, writer):
        server._state_store.apply_current(
            Observation(
                path=FieldPath.global_("tx_state", "split"),
                value=True,
                source=SourceMetadata(source="test", provider="tests"),
                timestamp_monotonic=virtual_clock.now,
                max_age=60,
            )
        )
        monkeypatch.setattr(radio, "read_split", None)
        radio.last_valid_frame_monotonic = virtual_clock.now - (30 if stale else 0)
        expected = b"RPRT -5\n" if stale else b"1\n"
        assert await _exchange(writer, reader, b"s\n") == expected
        if not stale:
            assert await asyncio.wait_for(reader.readline(), 2) == b"VFOA\n"
        assert not peer.requests


@asynccontextmanager
async def _hold_commander_before_set(monkeypatch, radio, peer):
    commander = radio._commander = IcomCommander(radio._execute_civ_raw)
    commander.start()
    release = peer.relative_mode_read_gate = asyncio.Event()
    queued = asyncio.Event()
    blocker = asyncio.create_task(radio.send_civ(0x26, data=b"\x00"))
    send = commander.send

    async def observe_send(payload, **kwargs):
        frame = parse_civ_frame(payload)
        if frame.command in (0x25, 0x26) and len(frame.data) > 1:
            queued.set()
        return await send(payload, **kwargs)

    monkeypatch.setattr(commander, "send", observe_send)
    try:
        await await_until(
            peer.relative_mode_read.is_set,
            description="the held write reaching its preservation read",
        )
        yield queued, release
    finally:
        release.set()
        await asyncio.gather(blocker, return_exceptions=True)
        await commander.stop()
        radio._commander = None
        peer.relative_mode_read_gate = None


def _pause_mode_preservation(monkeypatch, radio):
    read_done, release = asyncio.Event(), asyncio.Event()
    read_relative_vfo = radio.read_relative_vfo

    async def paused_read(*, selected):
        observed = await read_relative_vfo(selected=selected)
        if not read_done.is_set():
            read_done.set()
            await release.wait()
        return observed

    monkeypatch.setattr(radio, "read_relative_vfo", paused_read)
    return read_done, release


def _pause_relative_read(monkeypatch, radio, *, call):
    """Pause the ``call``-th ``read_relative_vfo`` after it returns.

    Unlike ``_pause_mode_preservation`` (first call only) this gates one
    exact read, so a test can park the owner after its SET (the readback)
    or between attempts while the commander worker stays free for other
    clients.
    """
    read_done, release = asyncio.Event(), asyncio.Event()
    seen = 0
    read_relative_vfo = radio.read_relative_vfo

    async def paused_read(*, selected):
        nonlocal seen
        observed = await read_relative_vfo(selected=selected)
        seen += 1
        if seen == call:
            read_done.set()
            await release.wait()
        return observed

    monkeypatch.setattr(radio, "read_relative_vfo", paused_read)
    return read_done, release


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("command", [b"X USB\n", b"X USB 0\n"])
async def test_split_selection_change_after_preservation_never_sets(
    monkeypatch, virtual_clock: VirtualClock, model, command
):
    async with _peer(model) as (radio, peer, server, reader, writer):
        before = dict(peer.slots)
        read_done, release = _pause_mode_preservation(monkeypatch, radio)
        reply = asyncio.create_task(_exchange(writer, reader, command))
        try:
            await await_until(
                read_done.is_set, description="the preservation read returning"
            )
            async with _client(server) as (other_reader, other_writer):
                assert (
                    await _exchange(other_writer, other_reader, b"V VFOB\n")
                    == b"RPRT 0\n"
                )
            assert peer.selected == "B"
            release.set()
            assert await reply == b"RPRT -9\n"
            assert not any(
                cmd == 0x26 and len(data) > 1 for cmd, _sub, data in peer.requests
            )
            assert peer.slots == before
            _assert_no_relative_overlays(server)
        finally:
            release.set()
            if not reply.done():
                reply.cancel()
            await asyncio.gather(reply, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", MODELS)
async def test_split_competing_client_write_is_rechecked_not_overwritten(
    model, monkeypatch, virtual_clock: VirtualClock
):
    """A preserved split write survives a concurrent client's raw write.

    Client A's preservation read pauses at the CI-V peer while client B
    submits a raw ``w`` mode write for the same VFO. B's frame dispatches
    first (queue order) and marks A's scope, so A's stale SET is refused
    before the wire and A's retry composes from B's values: both replies
    succeed and B's filter survives A's write (MOR-3743).
    """
    async with _peer(model) as (radio, peer, server, reader, writer):
        commander = radio._commander = IcomCommander(radio._execute_civ_raw)
        commander.start()
        gate = peer.relative_mode_read_gate = asyncio.Event()
        addr = radio.profile.civ_addr
        # Unselected VFO mode write: FM, DATA on, filter 1.
        raw = bytes.fromhex(f"FE FE {addr:02X} E0 26 01 05 01 01 FD")
        raw_queued = asyncio.Event()
        send = commander.send

        async def observe_send(payload, **kwargs):
            if payload == raw:
                raw_queued.set()
            return await send(payload, **kwargs)

        monkeypatch.setattr(commander, "send", observe_send)
        reply_a = None
        reply_b = None
        try:
            reply_a = asyncio.create_task(_exchange(writer, reader, b"X USB 0\n"))
            await await_until(
                peer.relative_mode_read.is_set,
                description="client A's preservation read reaching the peer",
            )
            # Later relative mode reads (A's retry) pass ungated.
            peer.relative_mode_read_gate = None
            async with _client(server) as (b_reader, b_writer):
                reply_b = asyncio.create_task(
                    _exchange(
                        b_writer,
                        b_reader,
                        b"w FE FE "
                        + f"{addr:02X} E0 26 01 05 01 01 FD".encode()
                        + b"\n",
                    )
                )
                await await_until(
                    raw_queued.is_set,
                    description="the competing raw write reaching the wire",
                )
                gate.set()
                await await_until(
                    lambda: reply_a.done() and reply_b.done(),
                    description="both clients' writes answering",
                )
                assert await reply_a == b"RPRT 0\n"
                assert await reply_b == (f"FE FE E0 {addr:02X} FB FD\n".encode())
            assert peer.slots["B"] == (7_076_000, Mode.USB, 1, 0)
            sets = [
                data
                for cmd, _sub, data in peer.requests
                if cmd == 0x26 and len(data) > 1
            ]
            assert sets == [
                bytes([0x01, 0x05, 0x01, 0x01]),
                bytes([0x01, Mode.USB.value, 0x00, 0x01]),
            ]
            _assert_no_relative_overlays(server)
        finally:
            gate.set()
            radio._commander = None
            await commander.stop()
            peer.relative_mode_read_gate = None
            for task in (reply_a, reply_b):
                if task is not None and not task.done():
                    task.cancel()
            if reply_a is not None or reply_b is not None:
                await asyncio.gather(
                    *(task for task in (reply_a, reply_b) if task is not None),
                    return_exceptions=True,
                )


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", MODELS)
async def test_split_direct_raw_transaction_marks_interference_scope(
    model, monkeypatch, virtual_clock: VirtualClock
):
    """A direct raw CI-V transaction counts as interference (MOR-3743).

    ``POST /api/v1/civ/transaction`` reaches the wire through
    ``radio.send_civ_transaction`` without ever entering the commander
    queue, so the worker's scope marking never saw it. While client A's
    ``X`` is paused at its preservation read, a raw ``0x26`` write from
    that entry lands: it must mark A's scope like any queued frame — the
    stale SET is refused before the wire, the retry re-reads and the
    newer fields survive.
    """
    async with _peer(model) as (radio, peer, server, reader, writer):
        commander = radio._commander = IcomCommander(radio._execute_civ_raw)
        commander.start()
        read_done, release = _pause_relative_read(monkeypatch, radio, call=1)
        reply = None
        foreign = None
        try:
            reply = asyncio.create_task(_exchange(writer, reader, b"X USB\n"))
            await await_until(
                read_done.is_set,
                description="the X write's first preservation read returning",
            )
            foreign = asyncio.create_task(
                radio.send_civ_transaction(
                    0x26, data=b"\x01\x05\x01\x01", expect="ack", timeout=1.0
                )
            )
            await await_until(foreign.done, description="the raw transaction answering")
            result = await foreign
            assert result.status == "ack"
            release.set()
            await await_until(reply.done, description="client A's write answering")
            assert await reply == b"RPRT 0\n"
        finally:
            release.set()
            radio._commander = None
            await commander.stop()
            for task in (reply, foreign):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(task for task in (reply, foreign) if task is not None),
                return_exceptions=True,
            )
        assert peer.slots["B"] == (7_076_000, Mode.USB, 1, 0)
        sets = [
            data for cmd, _sub, data in peer.requests if cmd == 0x26 and len(data) > 1
        ]
        assert sets == [
            bytes([0x01, 0x05, 0x01, 0x01]),
            bytes([0x01, Mode.USB.value, 0x00, 0x01]),
        ]
        _assert_no_relative_overlays(server)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", MODELS)
async def test_split_vfo_switch_during_readback_sends_exactly_one_set(
    model, monkeypatch, virtual_clock: VirtualClock
):
    """A selection change during the readback fails the write, one SET.

    ``X FM 0`` on B: the SET reaches the wire, then another client
    completes ``V VFOB`` while the write is parked at its readback. One
    request must not change both physical VFOs: the SET is already out,
    so no retry happens — but the readback can no longer be reported as
    success for the topology the caller pinned, so the write fails with
    ``RPRT -11`` (the client must re-read), exactly one SET reached the
    wire and A is untouched (MOR-3743).
    """
    async with _peer(model) as (radio, peer, server, reader, writer):
        commander = radio._commander = IcomCommander(radio._execute_civ_raw)
        commander.start()
        read_done, release = _pause_relative_read(monkeypatch, radio, call=2)
        before = dict(peer.slots)
        reply = None
        try:
            reply = asyncio.create_task(_exchange(writer, reader, b"X FM 0\n"))
            await await_until(
                read_done.is_set, description="the write parking at its readback"
            )
            async with _client(server) as (other_reader, other_writer):
                assert (
                    await _exchange(other_writer, other_reader, b"V VFOB\n")
                    == b"RPRT 0\n"
                )
            assert peer.selected == "B"
            release.set()
            await await_until(reply.done, description="the write failing")
            assert await reply == b"RPRT -11\n"
        finally:
            release.set()
            radio._commander = None
            await commander.stop()
            if reply is not None and not reply.done():
                reply.cancel()
            if reply is not None:
                await asyncio.gather(reply, return_exceptions=True)
        sets = [
            data for cmd, _sub, data in peer.requests if cmd == 0x26 and len(data) > 1
        ]
        assert sets == [bytes([0x01, Mode.FM.value, 0x01, 0x03])]
        assert peer.slots["B"] == (7_076_000, Mode.FM, 3, 1)
        assert peer.slots["A"] == before["A"]
        _assert_no_relative_overlays(server)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", MODELS)
async def test_split_vfo_switch_between_attempts_fails_the_write(
    model, monkeypatch, virtual_clock: VirtualClock
):
    """A selection change between attempts fails the write (MOR-3743).

    A competing raw ``w`` write refuses A's first SET, and while the
    retry is held at its start another client completes ``V VFOB``. The
    retry must not adopt the new topology and write the newly unselected
    VFO: the pinned selection epoch raises, the reply is ``RPRT -9`` and
    no SET follows the foreign write.
    """
    async with _peer(model) as (radio, peer, server, reader, writer):
        commander = radio._commander = IcomCommander(radio._execute_civ_raw)
        commander.start()
        addr = radio.profile.civ_addr
        read_done, release = _pause_relative_read(monkeypatch, radio, call=1)
        real_scope = commander.interference_scope
        attempt2_started = asyncio.Event()
        attempt2_release = asyncio.Event()
        entries: list[object] = []

        @asynccontextmanager
        async def gated_scope():
            if entries:
                # Second attempt: hold it before its preservation read.
                attempt2_started.set()
                await attempt2_release.wait()
            async with real_scope() as scope:
                entries.append(scope)
                yield scope

        monkeypatch.setattr(commander, "interference_scope", gated_scope)
        before = dict(peer.slots)
        reply = None
        try:
            reply = asyncio.create_task(_exchange(writer, reader, b"X USB\n"))
            await await_until(
                read_done.is_set,
                description="the first attempt's preservation read returning",
            )
            async with _client(server) as (b_reader, b_writer):
                assert (
                    await _exchange(
                        b_writer,
                        b_reader,
                        b"w FE FE "
                        + f"{addr:02X} E0 26 01 05 01 01 FD".encode()
                        + b"\n",
                    )
                    == f"FE FE E0 {addr:02X} FB FD\n".encode()
                )
            release.set()
            await await_until(
                attempt2_started.is_set,
                description="the retry reaching its preservation read",
            )
            async with _client(server) as (other_reader, other_writer):
                assert (
                    await _exchange(other_writer, other_reader, b"V VFOB\n")
                    == b"RPRT 0\n"
                )
            assert peer.selected == "B"
            attempt2_release.set()
            await await_until(reply.done, description="the write failing")
            assert await reply == b"RPRT -9\n"
        finally:
            release.set()
            attempt2_release.set()
            radio._commander = None
            await commander.stop()
            if reply is not None and not reply.done():
                reply.cancel()
            if reply is not None:
                await asyncio.gather(reply, return_exceptions=True)
        sets = [
            data for cmd, _sub, data in peer.requests if cmd == 0x26 and len(data) > 1
        ]
        assert sets == [bytes([0x01, 0x05, 0x01, 0x01])]
        assert peer.slots == before | {"B": (7_076_000, Mode.FM, 1, 1)}
        _assert_no_relative_overlays(server)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize(
    ("command", "rejected"),
    [(b"I 14080100\n", "reject_frequency"), (b"X RTTY 1800\n", "reject_mode")],
)
async def test_split_wire_nak_returns_rejected_without_mutation(
    model, command, rejected
):
    async with _peer(model) as (_radio, peer, server, reader, writer):
        setattr(peer, rejected, True)
        before = dict(peer.slots)
        assert await _exchange(writer, reader, command) == b"RPRT -9\n"
        assert peer.slots == before
        assert peer.selected == "A"
        assert not any(cmd == 0x07 for cmd, _, _ in peer.requests)
        _assert_no_relative_overlays(server)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
async def test_split_missing_mode_command_is_enavail_with_real_profile(model):
    profile = get_radio_profile(model)
    commands = profile.command_map
    assert commands is not None
    profile = replace(
        profile,
        command_map=CommandMap(
            {
                name: commands.get(name)
                for name in commands
                if name != "set_unselected_mode"
            }
        ),
    )
    async with _peer(model, profile=profile) as (_radio, peer, _server, reader, writer):
        before = dict(peer.slots)
        assert await _exchange(writer, reader, b"X USB 2400\n") == b"RPRT -11\n"
        assert peer.slots == before
        assert not peer.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("field", ["freq", "mode"])
@pytest.mark.parametrize("selected", [False, True])
async def test_relative_read_missing_role_command_is_unavailable(
    model, field, selected
):
    profile = get_radio_profile(model)
    commands = profile.command_map
    assert commands is not None
    role = "selected" if selected else "unselected"
    missing = f"get_{role}_{field}"
    profile = replace(
        profile,
        command_map=CommandMap(
            {name: commands.get(name) for name in commands if name != missing}
        ),
    )
    async with _peer(model, profile=profile) as (
        radio,
        peer,
        _server,
        _reader,
        _writer,
    ):
        with pytest.raises(CommandError, match="unavailable"):
            await radio.read_relative_vfo(selected=selected)
        assert not peer.requests
        observed = await radio.read_relative_vfo(selected=not selected)
        other = peer.slots["B" if selected else "A"]
        assert (
            observed.freq_hz,
            observed.mode,
            observed.filter_num,
            observed.data_mode,
        ) == (
            other[0],
            other[1].name,
            other[2],
            other[3],
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("missing", ["get_unselected_freq", "get_unselected_mode"])
@pytest.mark.parametrize("command", [b"i\n", b"x\n"])
async def test_split_missing_read_command_is_enavail(model, missing, command):
    profile = get_radio_profile(model)
    commands = profile.command_map
    assert commands is not None
    profile = replace(
        profile,
        command_map=CommandMap(
            {name: commands.get(name) for name in commands if name != missing}
        ),
    )
    async with _peer(model, profile=profile) as (_radio, peer, _server, reader, writer):
        before = dict(peer.slots)
        assert await _exchange(writer, reader, command) == b"RPRT -11\n"
        assert not peer.requests
        assert peer.slots == before


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [b"I 14080100\n", b"X RTTY 1800\n", b"i\n", b"x\n"])
async def test_split_dual_receiver_returns_enimpl_without_target(command):
    """Undeclared dual-RX targets remain ENIMPL without wire writes."""
    profile = replace(get_radio_profile("IC-7610"), split_tx_target="none")
    async with _peer("IC-7610", profile=profile) as (
        _radio,
        peer,
        _server,
        reader,
        writer,
    ):
        assert await _exchange(writer, reader, command) == b"RPRT -4\n"
        assert not peer.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize(
    ("write", "read", "expected"),
    [
        (b"I 14080100\n", b"i\n", b"14074000\n"),
        (b"X RTTY 1800\n", b"x\n", b"USB\n3000\n"),
    ],
)
async def test_split_live_read_follows_selection_after_write(
    model, write, read, expected
):
    async with _peer(model) as (_radio, peer, server, reader, writer):
        server._config.cache_ttl = 60
        for name, value in (
            ("freq_hz", 7_076_000),
            ("mode", "LSB"),
            ("filter_num", 3),
            ("data_mode", 1),
        ):
            server._state_store.apply_current(
                Observation(
                    path=FieldPath.unselected("main", "freq_mode", name),
                    value=value,
                    source=SourceMetadata(source="test", provider="tests"),
                    timestamp_monotonic=asyncio.get_running_loop().time(),
                    max_age=60,
                )
            )
        assert await _exchange(writer, reader, write) == b"RPRT 0\n"
        immediate = b"14080100\n" if read == b"i\n" else b"PKTRTTY\n1800\n"
        lines = 1 if read == b"i\n" else 2
        assert await _exchange(writer, reader, read, lines=lines) == immediate
        assert await _exchange(writer, reader, b"V VFOB\n") == b"RPRT 0\n"
        assert peer.selected == "B"
        assert await _exchange(writer, reader, read, lines=lines) == expected
        assert peer.slots["A"] == (14_074_000, Mode.USB, 1, 0)
        _assert_no_relative_overlays(server)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("command", [b"I 14080100\n", b"X RTTY 1800\n"])
async def test_split_relative_write_is_tx_safe_but_topology_is_deferred(model, command):
    async with _peer(model) as (_radio, peer, server, reader, writer):
        _rf_state(server, True)
        assert await _exchange(writer, reader, command) == b"RPRT 0\n"
        if command.startswith(b"I"):
            assert peer.slots["B"][0] == 14_080_100
        else:
            assert peer.slots["B"][1:] == (Mode.RTTY, 3, 1)
        before = list(peer.requests)
        assert await _exchange(writer, reader, b"S 1 VFOB\n") == b"RPRT 0\n"
        assert not peer.split
        assert peer.requests == before


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("context", ["memory", "vfo"])
async def test_split_live_getters_preserve_memory_context(model, context):
    async with _peer(model, selected="B") as (_radio, peer, _server, reader, writer):
        peer.context = context
        before = dict(peer.slots)
        assert await _exchange(writer, reader, b"i\n") == b"14074000\n"
        assert await _exchange(writer, reader, b"x\n", lines=2) == b"USB\n3000\n"
        assert peer.context == context
        assert peer.slots == before
        assert peer.selected == "B"
        assert not any(cmd == 0x07 for cmd, _, _ in peer.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize(
    "command",
    [
        b"I inf\n",
        b"I -inf\n",
        b"I 1e999\n",
        b"I\n",
        b"\\set_split_freq\n",
        b"I VFOB\n",
        b"I 14080100 extra\n",
    ],
)
async def test_split_invalid_frequency_never_reaches_wire(model, command):
    async with _peer(model) as (_radio, peer, _server, reader, writer):
        assert await _exchange(writer, reader, command) == b"RPRT -1\n"
        assert not peer.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
async def test_parser_distinguishes_bad_arity_from_unknown_command(model):
    async with _peer(model) as (_radio, peer, _server, reader, writer):
        for command in (b"F\n", b"f extra\n", b"X\n", b"X USB 2400 extra\n"):
            assert await _exchange(writer, reader, command) == b"RPRT -1\n"
        assert await _exchange(writer, reader, b"\\get_bogus\n") == b"RPRT -4\n"
        assert not peer.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("name,mode", [("CWR", Mode.CW_R), ("RTTYR", Mode.RTTY_R)])
@pytest.mark.parametrize("getter", [b"x\n", b"m\n"])
async def test_split_reverse_mode_round_trip_keeps_selected_mode(
    model, name, mode, getter
):
    async with _peer(model) as (_radio, peer, _server, reader, writer):
        before = peer.slots["A"]
        assert (
            await _exchange(writer, reader, f"X {name} 1800\n".encode()) == b"RPRT 0\n"
        )
        assert peer.slots["B"] == (7_076_000, mode, 3, 1)
        expected = f"{name}\n1800\n".encode() if getter == b"x\n" else b"USB\n3000\n"
        assert await _exchange(writer, reader, getter, lines=2) == expected
        assert peer.slots["A"] == before
        assert peer.selected == "A"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    ("model", "command"),
    [(model, command) for model in MODELS for command in (b"X USB\n", b"X USB 0\n")]
    + [("X6200", b"M PKTUSB 0\n")],
)
async def test_split_mode_authority_change_during_preservation_never_sets(
    model, command, virtual_clock: VirtualClock
):
    controller = Safety().authority()

    def configure(radio):
        radio._controller_authority = controller
        return {}

    async with _peer(model, configure=configure) as (
        _radio,
        peer,
        _server,
        reader,
        writer,
    ):
        before = dict(peer.slots)
        gate = peer.relative_mode_read_gate = asyncio.Event()
        reply = asyncio.create_task(_exchange(writer, reader, command))
        try:
            await await_until(
                peer.relative_mode_read.is_set,
                description="the preservation read reaching the peer",
            )
            await controller.set_mode("remote")
            gate.set()
            assert await reply == b"RPRT -22\n"
            assert not any(
                cmd == 0x26 and len(data) > 1 for cmd, _sub, data in peer.requests
            )
            assert peer.slots == before
            assert peer.selected == "A"
        finally:
            gate.set()
            if not reply.done():
                reply.cancel()
            await asyncio.gather(reply, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "backend_id", "available"),
    [
        ("G7250", "rigplane", False),
        ("G7250", "icom_serial", True),
        ("X6200", "icom_serial", True),
    ],
)
async def test_selected_relative_mode_obeys_transport_with_vfo_b_selected(
    monkeypatch, model, backend_id, available
):
    async with _peer(model, selected="B") as (radio, peer, _server, _reader, _writer):
        monkeypatch.setattr(
            type(radio), "backend_id", property(lambda self: backend_id)
        )
        before = dict(peer.slots)
        if not available:
            with pytest.raises(CommandError, match="unavailable"):
                await radio.read_relative_vfo(selected=True)
            with pytest.raises(CommandError, match="unavailable"):
                await radio.write_relative_vfo_mode(Mode.USB, selected=True)
            assert not peer.requests
            assert peer.slots == before
        else:
            observed = await radio.read_relative_vfo(selected=True)
            assert observed.freq_hz == before["B"][0]
            await radio.write_relative_vfo_mode(
                Mode.USB, selected=True, data=True, filter_width=2
            )
            assert peer.slots["B"] == (before["B"][0], Mode.USB, 2, 1)
            assert peer.slots["A"] == before["A"]
        assert peer.selected == "B"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("command", [b"I 14080100\n", b"X PKTUSB 2400\n"])
async def test_split_authority_change_while_commander_queued_never_sets(
    monkeypatch, virtual_clock: VirtualClock, model, command
):
    controller = Safety().authority()

    def configure(radio):
        radio._controller_authority = controller
        return {}

    async with _peer(model, configure=configure) as (
        radio,
        peer,
        server,
        reader,
        writer,
    ):
        before = dict(peer.slots)
        async with _hold_commander_before_set(monkeypatch, radio, peer) as (
            queued,
            release,
        ):
            reply = asyncio.create_task(_exchange(writer, reader, command))
            try:
                await await_until(
                    queued.is_set,
                    description="the competing frame queueing behind the held write",
                )
                assert radio._commander._queue.qsize() == 1
                await controller.set_mode("remote")
                release.set()
                assert await reply == b"RPRT -22\n"
                assert not any(
                    cmd in (0x25, 0x26) and len(data) > 1
                    for cmd, _sub, data in peer.requests
                )
                assert peer.slots == before
                assert peer.selected == "A"
                _assert_no_relative_overlays(server)
            finally:
                release.set()
                if not reply.done():
                    reply.cancel()
                await asyncio.gather(reply, return_exceptions=True)
