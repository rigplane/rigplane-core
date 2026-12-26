"""``FakeCatRadio`` — a Yaesu CAT TCP fake reachable over pyserial ``socket://``.

Three layers, mirroring the testkit's Icom serial fake split:

* unit tests against the fake's own state machine through a raw TCP client;
* the scripted faults, each on the wire;
* the real ``YaesuCatRadio`` backend (the class ``backends/factory.py``
  resolves for the FTX-1 serial model) driving the fake through the
  production ``open_serial_port`` open with ``device="socket://127.0.0.1:<port>"``
  — no seam, no mock.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from rigplane.backends.yaesu_cat.parser import CatCommandParser
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.backends.yaesu_cat.transport import (
    CatGarbledFrameError,
    CatTimeoutError,
    CatTransportError,
)
from rigplane.core.radio_protocol import RadioIdentityStatus
from rigplane.exceptions import CommandError, CommandRejectedError
from rigplane.rig_loader import load_rig
from rigplane.runtime._poller_types import (
    CommandQueue,
    PttOn,
    validate_command_queue_entry_currency,
)
from rigplane.testing.timing import VirtualClock, await_until

from rigplane_testkit.fixture_rows import CatPairRow
from rigplane_testkit.yaesu import FakeCatRadio
from rigplane_testkit.yaesu.replay import RecordedCatAnswerTable
import rigplane_testkit.yaesu.cat_fake as cat_fake_module

_RIGS_DIR = Path(__file__).parents[2] / "rigs"


@pytest.fixture()
async def fake() -> FakeCatRadio:
    radio = FakeCatRadio()
    await radio.start()
    yield radio
    await radio.stop()


class _CatClient:
    """A raw TCP test client speaking ``;``-terminated CAT lines."""

    def __init__(self) -> None:
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None

    async def connect(self, fake: FakeCatRadio) -> None:
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", fake.port)

    async def send(self, line: str) -> None:
        assert self.writer is not None
        self.writer.write(line.encode("ascii"))
        await self.writer.drain()

    async def read_line(self, timeout: float = 1.0) -> str:
        assert self.reader is not None
        data = await asyncio.wait_for(self.reader.readuntil(b";"), timeout=timeout)
        return data.decode("ascii")[:-1]

    async def ask(self, line: str) -> str:
        """Send one line, return the reply without its ';'."""
        await self.send(line)
        return await self.read_line()

    async def assert_silent(self, timeout: float = 0.2) -> None:
        """No bytes arrive for *timeout* seconds."""
        assert self.reader is not None
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(self.reader.read(64), timeout=timeout)

    async def read_raw(self, timeout: float = 1.0) -> bytes:
        assert self.reader is not None
        return await asyncio.wait_for(self.reader.readuntil(b";"), timeout=timeout)

    def close(self) -> None:
        if self.writer is not None:
            self.writer.close()


@pytest.fixture()
async def client(fake: FakeCatRadio) -> _CatClient:
    cat = _CatClient()
    await cat.connect(fake)
    yield cat
    cat.close()


def _config():
    return load_rig(_RIGS_DIR / "ftx1.toml")


# ---------------------------------------------------------------------------
# Unit: identity and the read state machine
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_identity_reply_is_profile_derived(client: _CatClient) -> None:
    expected = f"ID{_config().expected_identity_ids[0]}"
    assert await client.ask("ID;") == expected


@pytest.mark.asyncio
async def test_frequency_state_machine_write_is_silent(
    client: _CatClient, fake: FakeCatRadio
) -> None:
    assert await client.ask("FA;") == "FA014074000"
    await client.send("FA007135000;")  # a SET answers with silence
    await client.assert_silent()
    assert fake.frequency_hz == 7_135_000
    assert fake.commands[-1] == "FA007135000;"
    assert await client.ask("FA;") == "FA007135000"


@pytest.mark.asyncio
async def test_mode_state_machine_unknown_code_rejected(
    client: _CatClient, fake: FakeCatRadio
) -> None:
    assert await client.ask("MD0;") == "MD02"  # USB, ftx1 profile code
    await client.send("MD01;")
    await client.assert_silent()
    assert fake.mode_code == "1"
    assert await client.ask("MD0;") == "MD01"
    assert await client.ask("MD0Z;") == "?"  # not a profile mode code
    assert fake.mode_code == "1"


@pytest.mark.asyncio
async def test_ptt_state_machine_unsettable_token_rejected(
    client: _CatClient, fake: FakeCatRadio
) -> None:
    assert await client.ask("TX;") == "TX0"
    await client.send("TX1;")
    await client.assert_silent()
    assert fake.ptt is True
    assert await client.ask("TX;") == "TX1"
    assert await client.ask("TX2;") == "?"  # read-only self-keyed token
    assert fake.ptt is True


@pytest.mark.asyncio
async def test_power_and_auto_info_state(
    client: _CatClient, fake: FakeCatRadio
) -> None:
    assert await client.ask("PS;") == "PS1"
    await client.send("PS0;")
    await client.assert_silent()
    assert fake.power_on is False
    assert await client.ask("PS;") == "PS0"
    assert await client.ask("AI;") == "AI0"
    await client.send("AI1;")
    await client.assert_silent()
    assert fake.auto_info is True
    assert await client.ask("AI;") == "AI1"


@pytest.mark.asyncio
async def test_if_reply_parses_with_the_production_template(
    client: _CatClient,
) -> None:
    spec = _config().commands["get_if_status"]
    assert spec.parse is not None
    reply = await client.ask("IF;")
    parsed = CatCommandParser(spec.parse).parse(reply + ";")
    assert parsed["freq"] == 14_074_000
    assert parsed["mode"] == "2"
    assert parsed["sign"] == "+"
    assert parsed["vfo"] == "0"


@pytest.mark.asyncio
async def test_unknown_command_is_rejected(client: _CatClient) -> None:
    assert await client.ask("ZZ;") == "?"


# ---------------------------------------------------------------------------
# Unit: scripted faults
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_garble_fault_puts_a_non_printable_byte_on_the_wire(
    client: _CatClient, fake: FakeCatRadio
) -> None:
    fake.garble_next_reply("FA")
    await client.send("FA;")
    data = await client.read_raw()
    assert any(byte < 0x20 or byte > 0x7E for byte in data)
    # One-shot: the next read is clean again.
    assert await client.ask("FA;") == "FA014074000"


@pytest.mark.asyncio
async def test_reject_fault_answers_question_mark(
    client: _CatClient, fake: FakeCatRadio
) -> None:
    fake.reject("FA")
    assert await client.ask("FA;") == "?"
    assert await client.ask("PS;") == "PS1"  # other commands unaffected


@pytest.mark.timeout(30)
@pytest.mark.asyncio
async def test_silence_fault_then_recovery(
    client: _CatClient,
    fake: FakeCatRadio,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The fake's mute window reads time.monotonic(): scope it to the virtual
    # clock so the window and the test's advances share one clock.
    virtual_clock.scope_to(monkeypatch, cat_fake_module)
    fake.silence(0.4)
    await client.send("FA;")
    # Swallowed: recorded but never answered — nothing reaches the wire
    # within 0.3 virtual seconds of the 0.4 s mute window. The delivery wait
    # is a real socket event; the quiet window is virtual time.
    await await_until(
        lambda: fake.commands == ("FA;",),
        description="fake records the swallowed line",
    )
    await virtual_clock.elapse(0.3)
    reader = client.reader
    assert reader is not None
    assert not reader._buffer
    assert fake.commands == ("FA;",)
    assert fake.frequency_hz == 14_074_000
    await virtual_clock.elapse(0.25)
    assert await client.ask("FA;") == "FA014074000"
    # Ordered barrier: a stale FA reply from a broken mute would shift every
    # later line, so the distinct PS; answer cannot be a masquerading FA echo.
    assert await client.ask("PS;") == "PS1"


@pytest.mark.asyncio
async def test_echo_fault_echoes_the_request_before_the_answer(
    client: _CatClient, fake: FakeCatRadio
) -> None:
    fake.echo_replies()
    await client.send("FA;")
    assert await client.read_raw() == b"FA;"  # the echo, first
    assert await client.read_raw() == b"FA014074000;"  # then that request's answer


@pytest.mark.asyncio
async def test_auto_info_burst_pushes_an_unsolicited_line(
    client: _CatClient, fake: FakeCatRadio
) -> None:
    # A burst reaches the clients the fake has accepted. The connect
    # returning does not mean the fake has run its accept yet (it may not
    # have on WSL2 mirrored loopback), so a round trip proves it has.
    assert await client.ask("FA;") == "FA014074000"
    fake.auto_info_burst("FA")
    assert await client.read_raw() == b"FA014074000;"
    await client.assert_silent()  # the line ends in one ';', nothing follows


@pytest.mark.asyncio
@pytest.mark.realtime(
    reason="real TCP sockets: a refused connect, then the same port listening again"
)
async def test_vanish_refuses_new_opens_and_reappear_listens_on_same_port(
    fake: FakeCatRadio,
) -> None:
    port = fake.port
    live = _CatClient()
    await live.connect(fake)
    assert await live.ask("FA;") == "FA014074000"

    fake.usb_vanish()

    # The live client drops, and nothing accepts on the port while the
    # radio is gone: a new open fails the way a missing port does.
    assert live.reader is not None
    assert await asyncio.wait_for(live.reader.read(), timeout=1.0) == b""
    live.close()
    assert fake.port == port
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)

    fake.usb_reappear()

    assert fake.port == port
    back = _CatClient()
    deadline = asyncio.get_running_loop().time() + 5.0
    while True:
        try:
            await back.connect(fake)
            break
        except OSError:
            if asyncio.get_running_loop().time() >= deadline:
                raise
            await asyncio.sleep(0.01)
    try:
        expected = f"ID{_config().expected_identity_ids[0]}"
        assert await back.ask("ID;") == expected
    finally:
        back.close()


@pytest.mark.asyncio
async def test_auto_info_mode_pushes_state_changes(
    client: _CatClient, fake: FakeCatRadio
) -> None:
    await client.send("AI1;")
    await client.assert_silent()
    await client.send("FA007135000;")
    assert await client.read_raw() == b"FA007135000;"  # the AI push, wire-exact
    await client.assert_silent()  # one push per state change, nothing follows
    assert fake.frequency_hz == 7_135_000


# ---------------------------------------------------------------------------
# The real backend through the production socket:// open
# ---------------------------------------------------------------------------


def _radio_for(fake: FakeCatRadio) -> YaesuCatRadio:
    return YaesuCatRadio(device=fake.device_url, profile="ftx1")


@pytest.mark.asyncio
async def test_real_backend_connects_and_round_trips_frequency() -> None:
    # Started at 3_570_000: backend RadioState ships freq 0, so a seeded
    # reading right after connect() can only come from the IF; seed.
    fake = FakeCatRadio(frequency_hz=3_570_000)
    await fake.start()
    try:
        radio = _radio_for(fake)
        await radio.connect()
        try:
            assert radio.connection_identity is not None
            assert radio.connection_identity.status is RadioIdentityStatus.VERIFIED
            assert radio.connected
            assert fake.commands[0] == "ID;"  # the identity gate probes first
            assert "IF;" in fake.commands  # then the connect-time IF seed
            assert radio.radio_state.main.freq == 3_570_000  # the seed landed
            assert await radio.get_freq() == 3_570_000
            await radio.set_freq(7_135_000)
            assert fake.frequency_hz == 7_135_000
            assert await radio.get_freq() == 7_135_000
        finally:
            await radio.disconnect()
        assert not radio.connected
    finally:
        await fake.stop()


@pytest.mark.asyncio
async def test_real_backend_skips_pushes_between_request_and_reply(
    fake: FakeCatRadio,
) -> None:
    radio = _radio_for(fake)
    await radio.connect()
    try:
        # MD02;TX0; land between the FA; request and its reply.
        fake.auto_info_burst_on_next_request("MD", "TX")
        assert await radio.get_freq() == 14_074_000
        # Frames pair: the connect probes plus exactly one FA; — no retry.
        assert fake.commands == ("ID;", "IF;", "FA;")
    finally:
        await radio.disconnect()


@pytest.mark.asyncio
async def test_real_backend_set_and_get_with_auto_info_on(
    fake: FakeCatRadio,
) -> None:
    radio = _radio_for(fake)
    await radio.connect()
    panel = _CatClient()  # a second client playing the front panel
    await panel.connect(fake)
    try:
        await panel.send("AI1;")  # auto-information on, as a panel would
        await panel.assert_silent()
        await radio.set_freq(7_135_000)  # the FA push lands post-write
        assert await panel.read_line() == "FA007135000"  # the push went out
        assert await radio.get_freq() == 7_135_000
    finally:
        panel.close()
        await radio.disconnect()


@pytest.mark.asyncio
async def test_reject_fault_surfaces_as_the_backends_typed_rejection(
    fake: FakeCatRadio,
) -> None:
    radio = _radio_for(fake)
    await radio.connect()
    try:
        fake.reject("FA")
        with pytest.raises(CommandRejectedError):
            await radio.set_freq(7_135_000)
        assert fake.frequency_hz == 14_074_000  # refused, not applied
    finally:
        await radio.disconnect()


@pytest.mark.timeout(30)
@pytest.mark.asyncio
async def test_silence_fault_drives_the_backend_timeout_path(
    fake: FakeCatRadio,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The fake's mute window reads time.monotonic(): scope it to the virtual
    # clock so the window and the backend's read timeout share one clock.
    virtual_clock.scope_to(monkeypatch, cat_fake_module)
    radio = _radio_for(fake)
    await radio.connect()
    try:
        fake.silence(1.2)
        # The backend's single read attempt times out on the virtual clock;
        # no retry loop hides behind it (transport raises first attempt).
        pending = asyncio.ensure_future(radio.get_freq())
        # The request must reach the fake while time is frozen: otherwise the
        # timeout could fire before the request is processed, instead of
        # because the silence fault swallowed it (elapse() settles loop
        # callbacks, not kernel delivery).
        request_count = len(fake.commands)
        await await_until(
            lambda: len(fake.commands) > request_count,
            description="fake receives the frequency request",
        )
        await virtual_clock.elapse(1.0)
        with pytest.raises(CatTimeoutError):
            await pending
        await virtual_clock.elapse(0.3)  # let the silence window lapse
        assert await radio.get_freq() == 14_074_000
    finally:
        await radio.disconnect()


@pytest.mark.asyncio
async def test_garbled_fault_surfaces_as_garbled_frame_error(
    fake: FakeCatRadio,
) -> None:
    radio = _radio_for(fake)
    await radio.connect()
    try:
        fake.garble_next_reply("FA")
        with pytest.raises(CatGarbledFrameError):
            await radio.get_freq()
        assert await radio.get_freq() == 14_074_000  # one-shot, then clean
    finally:
        await radio.disconnect()


# ---------------------------------------------------------------------------
# No-replay pins: a key queued or in flight before a link drop is never
# delivered after the reconnect.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stalled_key_before_kill_is_never_replayed_on_replacement_fake() -> None:
    """A key stalled before a link kill is never delivered after the reconnect.

    Pins the teardown contract at the wire level: the in-flight ``set_ptt ON``
    fails when its link dies instead of parking for later, so the reconnected
    radio sends nothing until fresh intent arrives — the replacement fake
    records no ``TX1;`` and stays unkeyed.
    """
    old = FakeCatRadio()
    await old.start()
    radio = _radio_for(old)
    await radio.connect()
    try:
        # Hold the transport's single exchange slot from the test side, so the
        # key parks before a single byte reaches the wire — deterministically
        # stalled, with no timing window to hit.
        gate = radio._transport._exchange_gate  # noqa: SLF001
        async with gate.exchange():
            keyed = asyncio.create_task(radio.set_ptt(True))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not keyed.done(), "key slipped past the held exchange slot"
            assert "TX1;" not in old.commands
            await old.stop()  # kill the link mid-write
        with pytest.raises(CatTransportError):
            await asyncio.wait_for(keyed, timeout=5)
        assert "TX1;" not in old.commands
        assert old.ptt is False

        await radio.disconnect()
        new = FakeCatRadio()
        await new.start()
        try:
            # Repoint the transport at the replacement fake (the radio object
            # owns no other functional device handle; ``radio._device`` only
            # names ports in diagnostics).
            radio._device = new.device_url  # noqa: SLF001
            radio._transport._device = new.device_url  # noqa: SLF001
            await radio.connect()
            assert radio.connected
            assert "TX1;" not in new.commands, "pre-drop key replayed after reconnect"
            assert new.ptt is False
            assert await radio.get_ptt() is False
        finally:
            await radio.disconnect()
            await new.stop()
    finally:
        await radio.disconnect()
        await old.stop()


@pytest.mark.asyncio
async def test_queued_ptt_before_transport_reconnect_fails_currency_without_writing() -> (
    None
):
    """A queued PTT key is failed, not replayed, when the transport reconnects.

    Pins the generation fence at the queue level: ``transport.reconnect()``
    bumps ``stats.reconnects``, so the pre-drop generation stamped on the
    queued entry no longer validates at drain time — the entry fails currency
    and the fake records no ``TX1;``.
    """
    fake = FakeCatRadio()
    await fake.start()
    try:
        radio = _radio_for(fake)
        await radio.connect()
        try:
            queue = CommandQueue()
            poller = radio.create_observation_poller(
                callback=lambda observations: None, command_queue=queue
            )
            reply = asyncio.get_running_loop().create_future()
            entry = queue.put_ordered(
                PttOn(),
                future=reply,
                command_id="pin-reconnect",
                provider_generation=poller._captured_provider_generation(),  # noqa: SLF001
                connection_generation=poller._current_tx_target_generation(),  # noqa: SLF001
            )
            await radio._transport.reconnect()  # noqa: SLF001
            drained = queue.take_entry()
            assert drained is entry
            with pytest.raises(CommandError, match="connection generation changed"):
                validate_command_queue_entry_currency(
                    drained,
                    now=asyncio.get_running_loop().time(),
                    provider_generation=poller._captured_provider_generation(),  # noqa: SLF001
                    connection_generation=poller._current_tx_target_generation(),  # noqa: SLF001
                    session_is_live=queue.session_is_live,
                )
            reply.set_exception(CommandError("fixture: entry failed currency"))
            with pytest.raises(CommandError):
                await reply
            assert "TX1;" not in fake.commands
            assert fake.ptt is False
        finally:
            await radio.disconnect()
    finally:
        await fake.stop()


# ---------------------------------------------------------------------------
# capture_replay: a mounted recording answers before the native handlers
# ---------------------------------------------------------------------------


def _recorded(*pairs: tuple[str, str]) -> RecordedCatAnswerTable:
    return RecordedCatAnswerTable.from_cat_pairs(
        [CatPairRow("w", "usb", 0.0, d, line) for d, line in pairs]  # type: ignore[arg-type]
    )


async def _client_of(radio: FakeCatRadio) -> _CatClient:
    await radio.start()
    cat = _CatClient()
    await cat.connect(radio)
    return cat


async def _ask_recorded(
    table: RecordedCatAnswerTable, line: str, *, capture_replay: bool
) -> str:
    radio = FakeCatRadio(recorded_answers=table, capture_replay=capture_replay)
    cat = await _client_of(radio)
    try:
        return await cat.ask(line)
    finally:
        cat.close()
        await radio.stop()


@pytest.mark.asyncio
async def test_capture_replay_reproduces_a_recorded_data_line() -> None:
    table = _recorded(("c2r", "FA;"), ("r2c", "FA014211000;"))
    assert await _ask_recorded(table, "FA;", capture_replay=True) == "FA014211000"
    assert await _ask_recorded(table, "FA;", capture_replay=False) == "FA014074000"


@pytest.mark.asyncio
async def test_capture_replay_reproduces_a_recorded_refusal() -> None:
    table = _recorded(("c2r", "FA;"), ("r2c", "?;"))
    assert await _ask_recorded(table, "FA;", capture_replay=True) == "?"
    assert await _ask_recorded(table, "FA;", capture_replay=False) == "FA014074000"


@pytest.mark.realtime(reason="asserts that nothing arrives on the real clock")
@pytest.mark.asyncio
async def test_capture_replay_reproduces_recorded_silence() -> None:
    table = _recorded(("c2r", "MD0;"))
    radio = FakeCatRadio(recorded_answers=table, capture_replay=True)
    cat = await _client_of(radio)
    try:
        await cat.send("MD0;")
        await cat.assert_silent()
    finally:
        cat.close()
        await radio.stop()
    # Without capture_replay the native mode read still answers.
    assert (await _ask_recorded(table, "MD0;", capture_replay=False)).startswith("MD0")


@pytest.mark.asyncio
async def test_capture_replay_answers_an_unrecorded_read_natively() -> None:
    table = _recorded(("c2r", "KS;"), ("r2c", "?;"))
    assert await _ask_recorded(table, "FA;", capture_replay=True) == "FA014074000"
