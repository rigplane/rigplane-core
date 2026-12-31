"""Exercise CAT reconnect holds through the real TCP listener and handler."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import cast

import pytest

from rigplane.core.radio_protocol import Radio
from rigplane.core.radio_state import RadioState
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import StateStore
from rigplane.rigctld import handler
from rigplane.rigctld.contract import RigctldConfig
from rigplane.rigctld.server import RigctldServer
from rigplane.testing.timing import await_until

pytestmark = pytest.mark.realtime(
    reason="real TCP listener; the hold budget and the command timeout are wall-clock",
)

_FREQ = FieldPath.active("main", "freq_mode", "freq_hz")
_PTT = FieldPath.global_("tx_state", "ptt")
_SLOT = FieldPath.active_slot("main")
_OLD_FREQ = 14_070_000
_NEW_FREQ = 14_074_000
_ERROR = b"RPRT -5\n"
_OK = b"RPRT 0\n"


class _Radio:
    def __init__(self) -> None:
        self.connected = True
        self.radio_ready = True
        self.last_valid_frame_monotonic: float | None = time.monotonic()
        self.liveness_stale_after_ms = 2000
        self._intentional_disconnect = False
        self.state_store = StateStore()
        self.radio_state = RadioState()
        self.radio_state.main.freq = _OLD_FREQ
        self.freq = _NEW_FREQ
        self.pending_failure: str | None = None
        self.drop_set_reply = False
        self.frequencies: list[int] = []
        self.mode = "USB"
        self.modes: list[object] = []
        self.ptt: list[bool] = []

    def restore_link(self) -> None:
        self.connected = True
        self.last_valid_frame_monotonic = time.monotonic()

    def observe(self, path: FieldPath, value: object) -> None:
        self.state_store.apply_current(
            Observation(
                path=path,
                value=value,
                source=SourceMetadata(source="poll_response", provider="test"),
                timestamp_monotonic=time.monotonic(),
                max_age=5.0,
            )
        )

    async def get_freq(self, receiver: int = 0) -> int:
        failure, self.pending_failure = self.pending_failure, None
        if failure is not None:
            self.connected = failure == "silent"
            if failure == "io":
                raise ConnectionResetError
            await asyncio.Future()
        return self.freq

    async def get_key_speed(self) -> int:
        return 24

    async def set_freq(self, freq: int, receiver: int = 0) -> None:
        assert self.connected
        self.frequencies.append(freq)
        if self.drop_set_reply:
            self.connected = False
            raise ConnectionResetError

    async def get_mode(self, receiver: int = 0) -> tuple[str, int]:
        return self.mode, self.radio_state.main.filter or 1

    async def get_data_mode(self) -> bool:
        return False

    async def set_mode(self, mode: object, *args: object, **kwargs: object) -> None:
        self.modes.append(mode)

    async def set_ptt(self, on: bool) -> None:
        self.ptt.append(on)


@pytest.fixture
def radio(monkeypatch: pytest.MonkeyPatch) -> _Radio:
    monkeypatch.setattr(handler, "LINK_GAP_BUDGET_S", 2.0)
    monkeypatch.setattr(handler, "_LINK_GAP_RECHECK_S", 0.01)
    return _Radio()


@asynccontextmanager
async def _serve(radio: _Radio) -> AsyncIterator[RigctldServer]:
    config = RigctldConfig(host="127.0.0.1", port=0, command_timeout=0.05)
    async with RigctldServer(
        cast(Radio, radio), config, allow_not_ready=True
    ) as server:
        yield server


@asynccontextmanager
async def _client(
    server: RigctldServer,
) -> AsyncIterator[tuple[asyncio.StreamReader, asyncio.StreamWriter]]:
    assert server._server is not None
    host, port = server._server.sockets[0].getsockname()[:2]
    reader, writer = await asyncio.open_connection(host, port)
    try:
        yield reader, writer
    finally:
        writer.close()
        await writer.wait_closed()


async def _reply(reader: asyncio.StreamReader) -> bytes:
    return await asyncio.wait_for(reader.readline(), timeout=0.75)


async def _holding(caplog: pytest.LogCaptureFixture) -> None:
    await await_until(
        lambda: "link gap: holding CAT commands" in caplog.text,
        timeout=0.75,
        description="the CAT command to enter the reconnect hold",
    )


async def test_held_read_outlives_command_timeout_and_uses_new_radio_value(
    radio: _Radio,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=handler.__name__)
    radio.observe(_FREQ, _OLD_FREQ)
    async with _serve(radio) as server, _client(server) as (reader, writer):
        radio.connected = False
        writer.write(b"f\n")
        await _holding(caplog)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(reader.readline(), timeout=0.08)
        radio.restore_link()
        assert await _reply(reader) == b"14074000\n"
        assert caplog.text.count("link gap: holding CAT commands") == 1
        assert caplog.text.count("link gap: radio answered") == 1


@pytest.mark.parametrize("failure", ["io", "timeout"])
async def test_read_that_fails_in_flight_can_recover(
    radio: _Radio,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    caplog.set_level("INFO", logger=handler.__name__)
    radio.radio_state.main.freq = 0  # Force the first request onto the live path.
    radio.pending_failure = failure
    async with _serve(radio) as server, _client(server) as (reader, writer):
        writer.write(b"f\n")
        await _holding(caplog)
        radio.restore_link()
        assert await _reply(reader) == b"14074000\n"


@pytest.mark.parametrize(
    ("command", "path", "before", "after", "reply"),
    [(b"t\n", _PTT, False, True, b"1\n"), (b"v\n", _SLOT, "A", "B", b"VFOB\n")],
)
async def test_cache_only_read_waits_for_its_own_new_observation(
    radio: _Radio,
    caplog: pytest.LogCaptureFixture,
    command: bytes,
    path: FieldPath,
    before: object,
    after: object,
    reply: bytes,
) -> None:
    caplog.set_level("INFO", logger=handler.__name__)
    radio.observe(path, before)
    async with _serve(radio) as server, _client(server) as (reader, writer):
        radio.connected = False
        writer.write(command)
        await _holding(caplog)
        radio.restore_link()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(reader.readline(), timeout=0.06)
        radio.observe(path, after)
        assert await _reply(reader) == reply


async def test_stale_link_uses_live_level_after_reconnect(
    radio: _Radio,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=handler.__name__)
    radio.liveness_stale_after_ms = 300
    radio.last_valid_frame_monotonic = time.monotonic() - 0.4
    radio.observe(FieldPath.receiver("main", "operator_controls", "key_speed"), 18)
    async with _serve(radio) as server, _client(server) as (reader, writer):
        writer.write(b"l KEYSPD\n")
        await _holding(caplog)
        radio.restore_link()
        assert await _reply(reader) == b"24\n"


async def test_clients_share_one_gap_budget(
    radio: _Radio,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=handler.__name__)
    monkeypatch.setattr(handler, "LINK_GAP_BUDGET_S", 0.3)
    async with _serve(radio) as server, _client(server) as (reader, writer):
        radio.connected = False
        writer.write(b"f\n")
        await _holding(caplog)
        async with _client(server) as (other_reader, other_writer):
            other_writer.write(b"t\n")
            assert await _reply(reader) == _ERROR
            assert await _reply(other_reader) == _ERROR
            other_writer.write(b"f\n")
            assert await _reply(other_reader) == _ERROR
        assert caplog.text.count("link gap: holding CAT commands") == 1
        assert caplog.text.count("link gap: gave up") == 1


async def test_ptt_commands_do_not_wait_behind_a_hold(
    radio: _Radio,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=handler.__name__)
    async with _serve(radio) as server, _client(server) as (reader, writer):
        radio.connected = False
        writer.write(b"f\n")
        await _holding(caplog)
        async with _client(server) as (other_reader, other_writer):
            other_writer.write(b"T 1\nT 0\n")
            assert await _reply(other_reader) == _ERROR
            assert await _reply(other_reader) == _OK
        writer.write(b"T 0\n")
        assert await _reply(reader) == _ERROR
        assert await _reply(reader) == _OK
        assert radio.ptt == [False, False]


@pytest.mark.parametrize("disconnect", [False, True])
async def test_held_set_runs_once_only_for_a_live_client(
    radio: _Radio,
    caplog: pytest.LogCaptureFixture,
    disconnect: bool,
) -> None:
    caplog.set_level("INFO", logger=handler.__name__)
    async with _serve(radio) as server:
        async with _client(server) as (reader, writer):
            radio.connected = False
            writer.write(b"F 14074000\n")
            await _holding(caplog)
            assert radio.frequencies == []
            if not disconnect:
                radio.freq = _OLD_FREQ  # Nothing moved it during the gap.
                radio.restore_link()
                radio.observe(_PTT, False)
                assert await _reply(reader) == _OK
                assert radio.frequencies == [_NEW_FREQ]
                return
        await await_until(lambda: not server._client_tasks, timeout=0.75)
        radio.restore_link()
        radio.observe(_PTT, False)
        async with _client(server) as (reader, writer):
            writer.write(b"f\n")
            assert await _reply(reader) == b"14070000\n"
        assert radio.frequencies == []


async def test_set_with_a_lost_reply_is_not_replayed(radio: _Radio) -> None:
    radio.drop_set_reply = True
    radio.observe(_PTT, False)
    async with _serve(radio) as server, _client(server) as (reader, writer):
        writer.write(b"F 14074000\n")
        assert await _reply(reader) == b"RPRT -6\n"
        radio.restore_link()
        writer.write(b"f\n")
        assert await _reply(reader) == b"14070000\n"
        assert radio.frequencies == [_NEW_FREQ]


@pytest.mark.parametrize("intentional_disconnect", [False, True])
async def test_offline_radio_fails_without_holding(
    radio: _Radio,
    intentional_disconnect: bool,
) -> None:
    radio.connected = False
    radio._intentional_disconnect = intentional_disconnect
    if not intentional_disconnect:
        radio.last_valid_frame_monotonic = None
    async with _serve(radio) as server, _client(server) as (reader, writer):
        writer.write(b"f\n")
        assert await _reply(reader) == _ERROR


async def test_read_failing_in_early_silence_is_held_before_the_link_is_stale(
    radio: _Radio,
) -> None:
    # Silent for 1.2 s of a 2 s stale window: the gate still reports no gap, but
    # the radio is not ready for mirror reads, so ``t`` would fail.
    radio.last_valid_frame_monotonic = time.monotonic() - 1.2
    radio.radio_ready = False
    async with _serve(radio) as server, _client(server) as (reader, writer):
        writer.write(b"t\n")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(reader.readline(), timeout=0.08)
        radio.restore_link()
        radio.radio_ready = True
        radio.observe(_PTT, False)
        assert await _reply(reader) == b"0\n"


async def test_read_failing_on_a_talking_radio_is_not_held(radio: _Radio) -> None:
    radio.radio_ready = False
    async with _serve(radio) as server, _client(server) as (reader, writer):
        writer.write(b"t\n")
        assert await _reply(reader) == _ERROR


async def test_read_cut_by_the_command_timeout_in_early_silence_is_held(
    radio: _Radio,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=handler.__name__)
    radio.radio_state.main.freq = 0  # Force the request onto the live path.
    radio.pending_failure = "silent"  # Never answers; the link stays "connected".
    radio.last_valid_frame_monotonic = time.monotonic() - 1.2
    async with _serve(radio) as server, _client(server) as (reader, writer):
        writer.write(b"f\n")
        await _holding(caplog)
        radio.restore_link()
        assert await _reply(reader) == b"14074000\n"


async def test_locally_missing_value_in_early_silence_opens_no_gap(
    radio: _Radio,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def missing(
        _handler: handler.RigctldHandler, _cmd: object
    ) -> handler.RigctldResponse:
        return handler._err(handler.HamlibError.ETIMEOUT)

    caplog.set_level("INFO", logger=handler.__name__)
    monkeypatch.setitem(handler.RigctldHandler._DISPATCH, "get_ptt", missing)
    radio.last_valid_frame_monotonic = time.monotonic() - 1.2
    async with _serve(radio) as server, _client(server) as (reader, writer):
        writer.write(b"t\n")
        assert await _reply(reader) == _ERROR
    assert "link gap" not in caplog.text


@pytest.mark.parametrize(
    ("moved_to", "reply", "written"),
    [(_OLD_FREQ, _OK, [14_076_000]), (_NEW_FREQ, b"RPRT -9\n", [])],
    ids=["untouched", "operator-moved-the-dial"],
)
async def test_held_frequency_set_yields_to_a_change_made_meanwhile(
    radio: _Radio,
    caplog: pytest.LogCaptureFixture,
    moved_to: int,
    reply: bytes,
    written: list[int],
) -> None:
    caplog.set_level("INFO", logger=handler.__name__)
    async with _serve(radio) as server, _client(server) as (reader, writer):
        radio.connected = False
        writer.write(b"F 14076000\n")
        await _holding(caplog)
        radio.freq = moved_to  # What the radio answers once it is back.
        radio.restore_link()
        assert await _reply(reader) == reply
    assert radio.frequencies == written


@pytest.mark.parametrize(
    ("moved_to", "reply", "writes"),
    [("USB", _OK, 1), ("LSB", b"RPRT -9\n", 0)],
    ids=["untouched", "operator-changed-the-mode"],
)
async def test_held_mode_set_yields_to_a_change_made_meanwhile(
    radio: _Radio,
    caplog: pytest.LogCaptureFixture,
    moved_to: str,
    reply: bytes,
    writes: int,
) -> None:
    caplog.set_level("INFO", logger=handler.__name__)
    radio.radio_state.main.filter = 1  # A connected radio's mirror has it.
    async with _serve(radio) as server, _client(server) as (reader, writer):
        radio.connected = False
        writer.write(b"M CW 500\n")
        await _holding(caplog)
        radio.mode = moved_to  # What the radio answers once it is back.
        radio.restore_link()
        assert await _reply(reader) == reply
    assert len(radio.modes) == writes
