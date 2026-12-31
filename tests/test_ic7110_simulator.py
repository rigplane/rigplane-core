"""The synthetic IC-7110 USB CI-V fake for receive (MOR-7004).

No IC-7110 has ever been on the bench: everything here is synthetic and
says so. The USB CI-V fake plays an IC-7110 with MAIN/SUB receivers and a
front-panel selection, so the real Core connection path reads MAIN
frequency, mode, filter and S-meter from it.

Every expected wire byte below is a hand-written literal (controller E0,
radio BA), never computed from ``rigs/ic7110.toml`` or built with the
product's own encoder. No test here waits on a wall clock: every async
test runs on the repository's virtual clock.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Coroutine, Iterator
from pathlib import Path
from typing import Any

import pytest

from rigplane import RadioConnectionState
from rigplane.backends import _icom_serial_base
from rigplane.backends.config import SerialBackendConfig
from rigplane.backends.factory import create_radio
from rigplane.backends.ic9700.serial import Ic9700SerialRadio
from rigplane.backends.icom7610.drivers import serial_civ_link
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.commands import parse_civ_frame
from rigplane.core import civ as civ_module
from rigplane.core.exceptions import CommandRejectedError, TimeoutError
from rigplane.core.radio_protocol import RadioIdentityStatus
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.runtime import _civ_rx
from rigplane.runtime.tx_interlock import TxInterlockRefusal
from rigplane.testing.timing import VirtualClock, virtual_clock
from rigplane_testkit.serial import CivSerialFake, civ_serial
from rigplane_testkit.sim.identity import UNVERIFIED_IDENTITY_TOKEN

REPO_ROOT = Path(__file__).resolve().parents[1]
IC7110_PROFILE = REPO_ROOT / "rigplane_testkit" / "sim" / "profiles" / "ic7110.toml"

_ADDR = 0xBA
_FROM_CONTROLLER = 0xE0
_DEVICE = "civ-serial-fake"  # synthetic node name; no real path is opened

_FREQ_MAIN = 14_074_000
_FREQ_2M = 145_500_000
_FREQ_SUB = 7_074_000
_FREQ_FOREIGN = 7_074_000  # what the injected foreign answers carry


def _literal(hex: str) -> bytes:
    """One complete hand-written CI-V frame (controller E0, radio BA)."""
    return bytes.fromhex(hex)


async def _roundtrip(
    fake: CivSerialFake, request: bytes, *, replies: int
) -> list[bytes]:
    """Write one frame through a fresh pair and read *replies* frames back."""
    reader, writer = await fake.open_serial_connection()
    try:
        writer.write(request)
        await writer.drain()
        return [bytes(await reader.readuntil(b"\xfd")) for _ in range(replies)]
    finally:
        writer.close()


async def _ask(fake: CivSerialFake, request_hex: str) -> bytes:
    """One request against the profile fake (echo off): the single reply."""
    (reply,) = await _roundtrip(fake, _literal(request_hex), replies=1)
    return reply


def _profile_fake(**kw) -> CivSerialFake:
    """The fake built from the tier-C simulation profile."""
    return CivSerialFake.from_profile(REPO_ROOT, IC7110_PROFILE, **kw)


def test_sim_profile_loads_without_identity_or_recordings() -> None:
    """Tier C needs neither: the loader accepts both absent, and the fake
    answers 19 00 with the shared unverified placeholder (never 0xBA)."""
    fake = _profile_fake()
    assert fake.model == "IC-7110"
    assert fake.civ_addr == _ADDR
    assert fake.model_id == UNVERIFIED_IDENTITY_TOKEN == b"\x00"
    assert fake.echo is False
    assert fake.sim_profile is not None
    assert fake.sim_profile.sim.fidelity == "C"
    assert fake.frequency_hz == _FREQ_MAIN
    assert fake.mode == 0x01 and fake.filter_width == 1
    assert fake.selected_receiver == 0 and fake.dualwatch is False


@pytest.mark.parametrize(
    ("model", "addr", "reads"),
    [
        ("IC-9700", "A2", ("2501", "2601", "1501", "1659")),
        ("IC-7610", "98", ("2501", "2601", "1501")),
    ],
)
async def test_main_sub_answers_stay_off_for_other_fakes(
    model: str, addr: str, reads: tuple[str, ...]
) -> None:
    """The synthesized MAIN/SUB answers belong to a profile without a
    recording; a fake built directly refuses these reads as before."""
    fake = CivSerialFake(model=model, model_id=bytes.fromhex(addr), echo=False)
    for read in reads:
        reply = await _ask(fake, f"FEFE{addr}E0{read}FD")
        assert reply == _literal(f"FEFEE0{addr}FAFD"), read


def test_factory_routes_ic7110_to_the_dual_receiver_serial_class() -> None:
    """The normal model dispatch (MOR-7003): IC-7110 rides Ic9700SerialRadio."""
    radio = create_radio(SerialBackendConfig(device=_DEVICE, model="IC-7110"))
    assert isinstance(radio, Ic9700SerialRadio)
    assert radio.model == "IC-7110"
    assert radio._profile.receiver_count == 2


# ---------------------------------------------------------------------------
# (a) hand-written vectors, direct against the fake
# ---------------------------------------------------------------------------


@virtual_clock
async def test_frequency_vectors_follow_the_main_dial(clock: VirtualClock) -> None:
    """25 00 reads MAIN's selected VFO whatever the panel has selected;
    25 01 reads MAIN's other VFO, never SUB; 03 reads the selected band."""
    fake = _profile_fake()
    assert await _ask(fake, "FEFEBAE02500FD") == _literal("FEFEE0BA25000040071400FD")
    fake.frequency_hz = _FREQ_2M
    assert await _ask(fake, "FEFEBAE02500FD") == _literal("FEFEE0BA25000000504501FD")
    # The dial moved MAIN's selected VFO only: 25 01 still answers 14.074.
    assert await _ask(fake, "FEFEBAE02501FD") == _literal("FEFEE0BA25010040071400FD")
    assert await _ask(fake, "FEFEBAE003FD") == _literal("FEFEE0BA030000504501FD")
    # The panel-selected band is MAIN: SUB's own dial does not move 03.
    fake.sub_frequency_hz = _FREQ_SUB
    assert await _ask(fake, "FEFEBAE003FD") == _literal("FEFEE0BA030000504501FD")
    fake.select_sub()
    assert await _ask(fake, "FEFEBAE003FD") == _literal("FEFEE0BA030040070700FD")
    # SUB's 7.074 MHz in BCD, little-endian on the wire.
    fake.select_main()


@virtual_clock
async def test_mode_vectors_cover_usb_and_fm(clock: VirtualClock) -> None:
    """26 00 reads MAIN's mode, data flag and filter; 26 01 its other VFO;
    04 reads the selected band."""
    fake = _profile_fake()
    assert await _ask(fake, "FEFEBAE02600FD") == _literal("FEFEE0BA2600010001FD")
    assert await _ask(fake, "FEFEBAE02601FD") == _literal("FEFEE0BA2601010001FD")
    assert await _ask(fake, "FEFEBAE004FD") == _literal("FEFEE0BA040101FD")
    fake.mode = 0x05
    assert await _ask(fake, "FEFEBAE02600FD") == _literal("FEFEE0BA2600050001FD")
    fake.sub_mode = 0x03
    fake.sub_filter_width = 2
    fake.select_sub()
    assert await _ask(fake, "FEFEBAE004FD") == _literal("FEFEE0BA040302FD")
    fake.select_main()


@virtual_clock
async def test_selection_dualwatch_and_meters(clock: VirtualClock) -> None:
    """07 D2 reads the panel (00 MAIN, 01 SUB); 16 59 reads dualwatch;
    15 01 squelch and 15 02 S-meter read the selected receiver."""
    fake = _profile_fake()
    assert await _ask(fake, "FEFEBAE007D2FD") == _literal("FEFEE0BA07D200FD")
    assert await _ask(fake, "FEFEBAE01659FD") == _literal("FEFEE0BA165900FD")
    assert await _ask(fake, "FEFEBAE01501FD") == _literal("FEFEE0BA150101FD")
    fake.s_meter = 0
    assert await _ask(fake, "FEFEBAE01502FD") == _literal("FEFEE0BA15020000FD")
    fake.dualwatch = True
    assert await _ask(fake, "FEFEBAE01659FD") == _literal("FEFEE0BA165901FD")
    fake.s_meter = 120
    assert await _ask(fake, "FEFEBAE01502FD") == _literal("FEFEE0BA15020120FD")
    fake.s_meter = 241
    assert await _ask(fake, "FEFEBAE01502FD") == _literal("FEFEE0BA15020241FD")
    fake.sub_s_meter = 241
    fake.sub_squelch_open = False
    fake.select_sub()
    assert await _ask(fake, "FEFEBAE007D2FD") == _literal("FEFEE0BA07D201FD")
    assert await _ask(fake, "FEFEBAE01501FD") == _literal("FEFEE0BA150100FD")
    assert await _ask(fake, "FEFEBAE01502FD") == _literal("FEFEE0BA15020241FD")
    fake.select_main()


@virtual_clock
async def test_identity_status_and_refusals(clock: VirtualClock) -> None:
    """19 00 answers the placeholder; 1C 00 reads receiving; an undeclared
    write gets a NAK (FA). A key-down frame keys the fake, as it would key a
    radio: that is how a test sees one. Every frame is recorded."""
    fake = _profile_fake()
    assert await _ask(fake, "FEFEBAE01900FD") == _literal("FEFEE0BA190000FD")
    assert await _ask(fake, "FEFEBAE01C00FD") == _literal("FEFEE0BA1C0000FD")
    assert fake.ptt is False
    assert await _ask(fake, "FEFEBAE01C0001FD") == _literal("FEFEE0BAFBFD")
    assert fake.ptt is True
    assert await _ask(fake, "FEFEBAE00700FD") == _literal("FEFEE0BAFAFD")
    assert await _ask(fake, "FEFEBAE01C01FD") == _literal("FEFEE0BAFAFD")
    bodies = {(frame.command, frame.sub, bytes(frame.data)) for frame in fake.commands}
    assert bodies == {
        (0x19, 0x00, b""),
        (0x1C, 0x00, b""),
        (0x1C, 0x00, b"\x01"),
        (0x07, None, b"\x00"),
        (0x1C, 0x01, b""),
    }


# ---------------------------------------------------------------------------
# end to end: the real serial path against the fake
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _virtual_backend_time(
    monkeypatch: pytest.MonkeyPatch, clock: VirtualClock
) -> Iterator[None]:
    """Run the serial connect path on ``clock`` instead of the wall clock."""
    with monkeypatch.context() as scoped:
        for module in (
            _icom_serial_base,
            serial_civ_link,
            _civ_rx,
            civ_module,
            civ_serial,
        ):
            clock.scope_to(scoped, module)
            scoped.setattr(module, "asyncio", asyncio)
        yield


def _radio_for(fake: CivSerialFake) -> Ic9700SerialRadio:
    """The CLI's serial construction with the fake behind the opener seam."""
    link = SerialCivLink(
        device=_DEVICE, open_serial_connection=fake.open_serial_connection
    )
    radio = Ic9700SerialRadio(
        device=_DEVICE,
        model="IC-7110",
        civ_link=link,
        _enumerate_serial_ports_fn=lambda: [],  # no real OS port enumeration
    )
    radio._civ_get_timeout = 0.2
    return radio


# Every read the end-to-end tests below may send, by hand: the 12 reads the
# capability profile's [receive_only] list admits (command, sub, data).
_ALLOWED_READS = {
    (0x19, 0x00, b""),
    (0x03, None, b""),
    (0x04, None, b""),
    (0x25, None, b"\x00"),
    (0x25, None, b"\x01"),
    (0x26, None, b"\x00"),
    (0x26, None, b"\x01"),
    (0x07, None, b"\xd2"),
    (0x16, 0x59, b""),
    (0x15, 0x01, b""),
    (0x15, 0x02, b""),
    (0x1C, 0x00, b""),
}
assert len(_ALLOWED_READS) == 12  # the profile's whole admitted read set


def _assert_only_reads(fake: CivSerialFake) -> None:
    """Every frame Core put on the wire is one of the 12 reads above, the
    frames a silent radio never heard included. The session's own bytes are
    parsed here, so a frame to any other address would show too."""
    sent = set()
    for raw in fake.wire_frames:
        frame = parse_civ_frame(raw)
        assert (frame.to_addr, frame.from_addr) == (_ADDR, _FROM_CONTROLLER), raw.hex()
        sent.add((frame.command, frame.sub, bytes(frame.data)))
    assert sent, "the radio was never asked anything"
    assert sent <= _ALLOWED_READS, sent - _ALLOWED_READS


async def _assert_ptt_refused(radio: Ic9700SerialRadio, fake: CivSerialFake) -> None:
    """A deliberate key-down is refused before a byte leaves: the fake never
    records a 1C 00 01 frame."""
    before = len(fake.commands)
    with pytest.raises(TxInterlockRefusal):
        await radio.set_ptt(True)
    assert len(fake.commands) == before
    assert fake.ptt is False
    assert not any(
        (frame.command, frame.sub, bytes(frame.data)) == (0x1C, 0x00, b"\x01")
        for frame in fake.commands
    )


async def _connect(clock: VirtualClock, radio: Ic9700SerialRadio) -> None:
    """Connect on virtual time; the identity latches UNVERIFIED, never VERIFIED."""
    task = asyncio.create_task(radio.connect())
    await clock.elapse_until(task.done, limit=10.0, description="connect")
    await task
    assert radio.connected
    assert radio.conn_state is RadioConnectionState.CONNECTED
    identity = radio.connection_identity
    assert identity is not None
    assert identity.status is RadioIdentityStatus.UNVERIFIED
    assert identity.answered_id == "00"
    assert identity.answered_model is None


async def _read(clock: VirtualClock, read: Coroutine[Any, Any, Any]) -> Any:
    """Run one radio read while virtual time passes (Core paces its frames)."""
    task = asyncio.create_task(read)
    await clock.elapse_until(task.done, limit=10.0, description="radio read")
    return await task


async def _assert_main_state(
    clock: VirtualClock, radio: Ic9700SerialRadio, frequency_hz: int
) -> None:
    """MAIN frequency, mode, filter and S-meter through the public reads."""
    assert await _read(clock, radio.get_freq()) == frequency_hz
    assert await _read(clock, radio.get_mode()) == ("USB", 1)
    assert await _read(clock, radio.get_filter()) == 1
    assert await _read(clock, radio.get_s_meter()) == 120
    selected = await _read(clock, radio.read_relative_vfo(selected=True))
    assert (selected.freq_hz, selected.mode, selected.filter_num) == (
        frequency_hz,
        "USB",
        1,
    )
    assert selected.data_mode == 0
    assert await _read(clock, radio.get_dual_watch()) is False
    assert await _read(clock, radio.get_s_meter_sql_status()) is True
    status = await _read(clock, radio.send_civ(0x1C, sub=0x00, wait_response=True))
    assert status is not None and bytes(status.data) == b"\x00"


@virtual_clock
@pytest.mark.timeout(60)
async def test_end_to_end_main_reads_then_panel_select(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core connects to the fake; MAIN state reads literal; the operator
    turns MAIN and the state follows; selecting SUB leaves MAIN's values in
    place and shows SUB's own meter."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            await _assert_main_state(clock, radio, _FREQ_MAIN)

            fake.frequency_hz = _FREQ_2M
            await _assert_main_state(clock, radio, _FREQ_2M)
            unselected = await _read(clock, radio.read_relative_vfo(selected=False))
            assert unselected.freq_hz == _FREQ_MAIN

            fake.sub_frequency_hz = _FREQ_SUB
            fake.sub_mode = 0x03
            fake.sub_filter_width = 2
            fake.sub_s_meter = 241
            fake.sub_squelch_open = False
            fake.select_sub()
            panel = await _read(
                clock, radio.send_civ(0x07, data=b"\xd2", wait_response=True)
            )
            assert panel is not None and bytes(panel.data) == b"\xd2\x01"
            # MAIN stays readable while SUB is selected: 25 00 / 26 00 name it.
            main = await _read(clock, radio.read_relative_vfo(selected=True))
            assert (main.freq_hz, main.mode, main.filter_num) == (_FREQ_2M, "USB", 1)
            assert await _read(clock, radio.get_freq(receiver=1)) == _FREQ_SUB
            assert await _read(clock, radio.get_mode(receiver=1)) == ("CW", 2)
            assert await _read(clock, radio.get_s_meter()) == 241
            assert await _read(clock, radio.get_s_meter_sql_status(receiver=1)) is False
            store = radio._state_store.snapshot()
            assert (
                store.field(FieldPath.receiver("0", "meters", "s_meter")).value == 120
            )
            assert (
                store.field(FieldPath.receiver("1", "meters", "s_meter")).value == 241
            )

            _assert_only_reads(fake)
            await _assert_ptt_refused(radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
@pytest.mark.parametrize("echo", [True, False], ids=["echo_on", "echo_off"])
async def test_end_to_end_with_echo_on_and_off(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, echo: bool
) -> None:
    """The same MAIN-side run with the USB echo on and off."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake(echo=echo)
        assert fake.echo is echo
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            await _assert_main_state(clock, radio, _FREQ_MAIN)
            fake.frequency_hz = _FREQ_2M
            await _assert_main_state(clock, radio, _FREQ_2M)

            _assert_only_reads(fake)
            await _assert_ptt_refused(radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_lost_answer_then_frequency_returns(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One lost 03 answer times the read out; the retry reads MAIN again."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            fake.lose_next_answer(0x03)
            task = asyncio.create_task(radio.get_freq(bypass_cache=True))
            await clock.elapse_until(task.done, limit=2.0, description="lost read")
            with pytest.raises(TimeoutError):
                await task
            assert await _read(clock, radio.get_freq(bypass_cache=True)) == _FREQ_MAIN

            _assert_only_reads(fake)
            await _assert_ptt_refused(radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_silence_then_answers_again(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The port stays open and nothing answers; when the radio answers
    again the frequency comes back with no reconnect."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            fake.silence(30.0)
            task = asyncio.create_task(radio.get_freq(bypass_cache=True))
            await clock.elapse_until(task.done, limit=2.0, description="silent read")
            with pytest.raises(TimeoutError):
                await task
            fake.silence(0.0)
            assert await _read(clock, radio.get_freq(bypass_cache=True)) == _FREQ_MAIN
            assert radio.connected

            _assert_only_reads(fake)
            await _assert_ptt_refused(radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "noise",
    [
        # Another radio (AA) answers our controller address: 7.074 MHz.
        "FEFEE0AA030040070700FD",
        # Our radio's answer to another controller (E1): 7.074 MHz.
        "FEFEE1BA030040070700FD",
        # A cut answer of our own radio: no FD, the rest is lost.
        "FEFEE0BA030040",
    ],
    ids=["another_radio", "another_controller", "cut_frame"],
)
async def test_noise_between_question_and_answer(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, noise: str
) -> None:
    """Bytes that are not the answer reach Core between the 25 00 question and
    its answer: MAIN is never shown on a wrong frequency, and the next read is
    right again."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake(reply_latency_s=0.05)
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            task = asyncio.create_task(radio.read_relative_vfo(selected=True))
            question = _literal("FEFEBAE02500FD")
            asked = fake.wire_frames.count(question)
            await clock.elapse_until(
                lambda: fake.wire_frames.count(question) > asked,
                limit=2.0,
                description="the question is out",
            )
            fake.emit(_literal(noise))
            # The noise is read before the answer (due after 50 ms) is: a
            # foreign frequency must not reach MAIN even for that moment.
            await clock.elapse(0.02)
            assert not task.done()
            assert radio.radio_state.main.freq != _FREQ_FOREIGN
            await clock.elapse_until(task.done, limit=5.0, description="noisy read")
            # The read itself may fail on a damaged line; it may not be wrong.
            if task.exception() is None:
                assert task.result().freq_hz == _FREQ_MAIN
            else:
                assert isinstance(task.exception(), TimeoutError)
            again = asyncio.create_task(radio.read_relative_vfo(selected=True))
            await clock.elapse_until(again.done, limit=5.0, description="next read")
            assert (await again).freq_hz == _FREQ_MAIN

            _assert_only_reads(fake)
            await _assert_ptt_refused(radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_nak_then_frequency_returns(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One NAK refuses the read; the retry reads MAIN again."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            fake.refuse_next(0x03)
            with pytest.raises(CommandRejectedError):
                await _read(clock, radio.get_freq(bypass_cache=True))
            assert await _read(clock, radio.get_freq(bypass_cache=True)) == _FREQ_MAIN

            _assert_only_reads(fake)
            await _assert_ptt_refused(radio, fake)
        finally:
            await radio.disconnect()
