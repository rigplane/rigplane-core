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
import dataclasses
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
from rigplane.backends.icom7610.serial import Icom7610SerialRadio
from rigplane.commands import CONTROLLER_ADDR
from rigplane.core import civ as civ_module
from rigplane.core.acquisition_scheduler import (
    AcquisitionPolicy,
    AcquisitionPriority,
    AcquisitionRequest,
    civ_acquisition_executor_for_provider,
    civ_route_for_query,
)
from rigplane.core.exceptions import (
    CommandRejectedError,
    RadioNotReadyError,
    ReceiverNotSelectedError,
    TimeoutError,
)
from rigplane.core.radio_protocol import RadioIdentityStatus
from rigplane.core.radio_transport import control_transport_of
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.types import Mode
from rigplane.profiles import RadioProfile, ReceiveOnlySpec
from rigplane.profiles.rig_loader import discover_rigs
from rigplane.rigctld.server import RigctldServer
from rigplane.runtime import _civ_rx
from rigplane.runtime._state_queries import (
    acquisition_query_resolver_for_profile,
    wire_parts_for_query,
)
from rigplane.runtime.callable_support import is_main_addressed, main_has_own_read
from rigplane.runtime.tx_interlock import TxInterlockRefusal, check_receive_only_frame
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
# capability profile's [receive_only] list admits, as whole command bodies.
_ALLOWED_READS = {
    bytes.fromhex(body)
    for body in (
        "1900",
        "03",
        "04",
        "2500",
        "2501",
        "2600",
        "2601",
        "07D2",
        "1659",
        "1501",
        "1502",
        "1C00",
    )
}
assert len(_ALLOWED_READS) == 12  # the profile's whole admitted read set


def _assert_only_reads(fake: CivSerialFake) -> None:
    """Every frame Core put on the wire is one of the 12 reads above, the
    frames a silent radio never heard included. Whole bodies are compared, so
    a wrapped read or a frame to any other address would show too."""
    sent = set()
    for raw in fake.wire_frames:
        assert raw[:4] == bytes([0xFE, 0xFE, _ADDR, _FROM_CONTROLLER]), raw.hex()
        assert raw[-1:] == b"\xfd", raw.hex()
        sent.add(raw[4:-1])
    assert sent, "the radio was never asked anything"
    assert sent <= _ALLOWED_READS, [body.hex() for body in sent - _ALLOWED_READS]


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
            fake.lose_next_answer(0x25)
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
            fake.refuse_next(0x25)
            with pytest.raises(CommandRejectedError):
                await _read(clock, radio.get_freq(bypass_cache=True))
            assert await _read(clock, radio.get_freq(bypass_cache=True)) == _FREQ_MAIN

            _assert_only_reads(fake)
            await _assert_ptt_refused(radio, fake)
        finally:
            await radio.disconnect()


# ---------------------------------------------------------------------------
# MOR-7005: MAIN-addressed reads and filing (the IC-7110 rule)
# ---------------------------------------------------------------------------


@virtual_clock
@pytest.mark.timeout(60)
async def test_main_reads_direct_while_sub_selected(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(a) The panel moves to SUB after Core last saw MAIN: get_freq(0) and
    get_mode(0) still return MAIN's values over 25 00 / 26 00, and the store
    and the radio state show MAIN's values, never SUB's."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        fake.sub_frequency_hz = _FREQ_SUB
        fake.sub_mode = 0x03
        fake.sub_filter_width = 2
        fake.sub_s_meter = 241
        fake.sub_squelch_open = False
        radio = _radio_for(fake)
        try:
            assert is_main_addressed(radio._profile)
            await _connect(clock, radio)
            await _assert_main_state(clock, radio, _FREQ_MAIN)
            # The panel moves behind Core's back: Core still believes MAIN
            # is selected, the bench already listens on SUB.
            fake.select_sub()
            before = len(fake.wire_frames)
            assert await _read(clock, radio.get_freq(0)) == _FREQ_MAIN
            assert await _read(clock, radio.get_mode(0)) == ("USB", 1)
            assert await _read(clock, radio.get_filter(0)) == 1
            bodies = {raw[4:-1] for raw in fake.wire_frames[before:]}
            assert bytes.fromhex("2500") in bodies
            assert bytes.fromhex("2600") in bodies
            assert bytes.fromhex("03") not in bodies
            assert bytes.fromhex("04") not in bodies
            store = radio._state_store.snapshot()
            assert (
                store.field(FieldPath.active("0", "freq_mode", "freq_hz")).value
                == _FREQ_MAIN
            )
            assert (
                store.field(FieldPath.active("0", "freq_mode", "mode")).value == "USB"
            )
            assert (
                store.field(FieldPath.active("0", "freq_mode", "filter_num")).value == 1
            )
            assert radio.radio_state.main.freq == _FREQ_MAIN
            assert radio.radio_state.main.mode == "USB"

            _assert_only_reads(fake)
            await _assert_ptt_refused(radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_unasked_selected_frames_do_not_reach_main(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(b) Unasked 00 / 01 frames carrying SUB's values never update MAIN:
    MAIN keeps its own frequency and mode in the store and the radio state."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        fake.sub_frequency_hz = _FREQ_SUB
        fake.sub_mode = 0x03
        fake.sub_filter_width = 2
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            await _assert_main_state(clock, radio, _FREQ_MAIN)
            fake.select_sub()
            # SUB's 7.074 MHz in BCD, little-endian on the wire, then SUB's
            # CW mode with filter 2 -- both unasked, both addressed to E0.
            fake.emit(_literal("FEFEE0BA00" + "0040070700" + "FD"))
            fake.emit(_literal("FEFEE0BA01" + "0302" + "FD"))
            await clock.elapse(0.5)
            store = radio._state_store.snapshot()
            assert (
                store.field(FieldPath.active("0", "freq_mode", "freq_hz")).value
                == _FREQ_MAIN
            )
            assert (
                store.field(FieldPath.active("0", "freq_mode", "mode")).value == "USB"
            )
            assert radio.radio_state.main.freq == _FREQ_MAIN
            assert radio.radio_state.main.mode == "USB"
            # Such a frame is still a sign of life.
            heard = radio.last_valid_frame_monotonic
            await clock.elapse(1.0)
            fake.emit(_literal("FEFEE0BA00" + "0040070700" + "FD"))
            await clock.elapse(0.5)
            assert heard is not None
            assert radio.last_valid_frame_monotonic > heard
            # A damaged one is not; a whole one with an unknown mode is.
            heard = radio.last_valid_frame_monotonic
            await clock.elapse(1.0)
            fake.emit(_literal("FEFEE0BA00" + "AAAAAAAAAA" + "FD"))
            await clock.elapse(0.5)
            assert radio.last_valid_frame_monotonic == heard
            fake.emit(_literal("FEFEE0BA01" + "99" + "FD"))
            await clock.elapse(0.5)
            assert radio.last_valid_frame_monotonic > heard

            _assert_only_reads(fake)
            await _assert_ptt_refused(radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_main_read_timeout_uses_fresh_cache(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(c) A lost 25 00 answer raises with an empty cache and returns the
    cached MAIN value once one is fresh; same for a lost 26 00 answer."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            fake.lose_next_answer(0x25)
            with pytest.raises(TimeoutError):
                await _read(clock, radio.get_freq(bypass_cache=True))
            assert await _read(clock, radio.get_freq(bypass_cache=True)) == _FREQ_MAIN
            fake.lose_next_answer(0x25)
            assert await _read(clock, radio.get_freq(bypass_cache=True)) == _FREQ_MAIN
            fake.lose_next_answer(0x26)
            with pytest.raises(TimeoutError):
                await _read(clock, radio.get_mode())
            assert await _read(clock, radio.get_mode()) == ("USB", 1)
            fake.lose_next_answer(0x26)
            assert await _read(clock, radio.get_mode()) == ("USB", 1)
            # An answer to the poll fills the same value: no direct read of
            # the new frequency came before the lost one.
            fake.frequency_hz = _FREQ_2M
            await _read(clock, radio.send_civ(0x25, data=b"\x00", wait_response=True))
            fake.lose_next_answer(0x25)
            assert await _read(clock, radio.get_freq(bypass_cache=True)) == _FREQ_2M

            _assert_only_reads(fake)
            await _assert_ptt_refused(radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_sub_selected_start_stays_ready_without_main_meters(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(d) A start with SUB already on the panel becomes ready, and MAIN's
    S-meter and squelch stay unobserved: the 15 01 / 15 02 answers file
    under SUB by the last 07 D2 answer, never under MAIN."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        fake.sub_s_meter = 241
        fake.sub_squelch_open = False
        fake.select_sub()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            assert radio.connected and radio.radio_ready
            selected = await _read(
                clock, radio.send_civ(0x07, data=b"\xd2", wait_response=True)
            )
            assert bytes(selected.data) == b"\xd2\x01"
            # The rigctld server's own acquisition sender, driving the
            # scheduler-built queries for MAIN's squelch and S-meter.
            server = RigctldServer(radio)
            resolve = acquisition_query_resolver_for_profile(
                radio._profile, transport=control_transport_of(radio)
            )
            assert resolve is not None
            meter_paths = (
                FieldPath.receiver("0", "operator_toggles", "dcd"),
                FieldPath.receiver("0", "meters", "s_meter"),
            )
            for path in meter_paths:
                query = resolve(path)
                assert query is not None
                routed = civ_route_for_query(query, radio._profile.supports_cmd29)
                assert routed is not None
                await _read(clock, server._send_one_state_query(routed))
            await clock.elapse(2.0)
            assert radio.radio_ready
            store = radio._state_store.snapshot()
            for path in meter_paths:
                with pytest.raises(KeyError):
                    store.field(path)
            assert (
                store.field(FieldPath.receiver("1", "meters", "s_meter")).value == 241
            )
            assert (
                store.field(FieldPath.receiver("1", "operator_toggles", "dcd")).value
                is False
            )

            _assert_only_reads(fake)
            await _assert_ptt_refused(radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_scope_refusal_skips_only_that_read(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(e) On a receive-only profile whose allowlist names 27 16 00 but not
    27 16 01, the shared executor sends the poll group around the refused
    scope read: the refusal ends only that read."""
    with _virtual_backend_time(monkeypatch, clock):
        base = discover_rigs(REPO_ROOT / "rigs")["IC-7610"].to_profile()
        assert base.command_map is not None
        edge_body = bytes(base.command_map.get("get_scope_edge")) + b"\x00"
        edge_path = FieldPath.scope_control("display", "edge")
        meter_path = FieldPath.receiver("0", "meters", "s_meter")
        meter_body = bytes(base.command_map.get("get_s_meter"))
        assert edge_body == bytes.fromhex("271600")
        profile = dataclasses.replace(
            base,
            receive_only=ReceiveOnlySpec(
                allowed=frozenset(
                    {
                        bytes(base.command_map.get("get_freq")),
                        bytes(base.command_map.get("get_transceiver_id")),
                        meter_body,
                        edge_body,
                    }
                )
            ),
        )
        resolve = acquisition_query_resolver_for_profile(profile)
        # The resolver admits the scope read with the MAIN selector...
        assert resolve(edge_path) is not None
        assert resolve(meter_path) is not None
        sent: list[bytes] = []

        async def send_query(query, priority, acquisition_class=None):
            # ...but the seat really sends the SUB scope receiver, and the
            # receive-only check runs against that substituted body.
            command, sub, data = wire_parts_for_query(query, 1)
            body = (
                bytes((command,))
                + (bytes((sub,)) if sub is not None else b"")
                + bytes(data)
            )
            frame = (
                bytes((0xFE, 0xFE, profile.civ_addr, CONTROLLER_ADDR)) + body + b"\xfd"
            )
            check_receive_only_frame(
                profile.receive_only_bodies, profile.civ_addr, frame
            )
            sent.append(body)
            return None

        executor = civ_acquisition_executor_for_provider(
            "icom_civ",
            send_query,
            resolve_query=resolve,
            # A receive-only radio sends no 29 wrapper: MAIN's read is plain.
            supports_cmd29=lambda command, sub=None: False,
        )
        result = await executor.execute(
            AcquisitionRequest(
                id="scope-refusal",
                paths=(edge_path, meter_path),
                priority=AcquisitionPriority.BACKGROUND,
                reason="test",
                reasons=("test",),
                requested_at_monotonic=0.0,
                deadline_monotonic=0.0,
                max_age=5.0,
                timeout=None,
                provider="icom_civ",
                acquisition_method="poll",
                policy=AcquisitionPolicy(),
                capability_ids=(),
            ),
            already_sent_paths=frozenset(),
        )
        assert result.sent_paths == (meter_path,)
        assert result.failed_paths == (edge_path,)
        assert result.failure_reason == "receive_only_refused"
        assert sent == [meter_body]


def _assert_only_profile_reads(profile: RadioProfile, fake: CivSerialFake) -> None:
    """Model-appropriate `_assert_only_reads`: every frame Core put on the
    wire is a read this profile declares. Same property as the IC-7110
    helper (no stray writes, no foreign bodies), generalized from that
    profile's admitted set to the profile under test's own `get_*` set."""
    assert profile.command_map is not None
    allowed = {
        bytes(profile.command_map.get(name))
        for name in profile.command_map
        if name.startswith("get_")
    }
    sent = set()
    for raw in fake.wire_frames:
        assert raw[:4] == bytes([0xFE, 0xFE, fake.civ_addr, _FROM_CONTROLLER]), (
            raw.hex()
        )
        assert raw[-1:] == b"\xfd", raw.hex()
        sent.add(raw[4:-1])
    assert sent, "the radio was never asked anything"
    assert sent <= allowed, [body.hex() for body in sent - allowed]


async def _assert_ptt_keys_as_before(
    clock: VirtualClock,
    radio: Ic9700SerialRadio | Icom7610SerialRadio,
    fake: CivSerialFake,
) -> None:
    """Model-appropriate `_assert_ptt_refused` for profiles that may transmit.

    Refusal cannot hold where keying is legal, so this pins the counterpart
    instead: a deliberate key-down still keys byte-identically (exactly one
    1C 00 01 frame, the TX path the MAIN-addressed change must not touch)
    and unkeys cleanly. Simulator fake only; no bench radio is ever keyed.
    """
    before = len(fake.commands)
    task = asyncio.create_task(radio.set_ptt(True))
    await clock.elapse_until(task.done, limit=5.0, description="key down")
    await task
    assert fake.ptt is True
    task = asyncio.create_task(radio.set_ptt(False))
    await clock.elapse_until(task.done, limit=5.0, description="key up")
    await task
    assert fake.ptt is False
    keyed = [
        frame
        for frame in fake.commands[before:]
        if (frame.command, frame.sub, bytes(frame.data)) == (0x1C, 0x00, b"\x01")
    ]
    assert len(keyed) == 1


def _dual_band_radio_for(
    model: str, addr: int, radio_cls: Any, fake: CivSerialFake
) -> Any:
    """The CLI's serial construction for a dual-band profile, fake-backed."""
    link = SerialCivLink(
        device=_DEVICE,
        open_serial_connection=fake.open_serial_connection,
    )
    radio = radio_cls(
        device=_DEVICE,
        model=model,
        civ_link=link,
        _enumerate_serial_ports_fn=lambda: [],  # no real OS port enumeration
    )
    radio._civ_get_timeout = 0.2
    assert main_has_own_read(radio._profile)
    assert not is_main_addressed(radio._profile)
    return radio


async def _connect_serial(clock: VirtualClock, radio: Any, model: str) -> None:
    """Connect on virtual time; identity may verify against the real ID."""
    task = asyncio.create_task(radio.connect())
    await clock.elapse_until(task.done, limit=10.0, description=f"connect {model}")
    await task
    assert radio.connected


@virtual_clock
@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    ("model", "addr", "radio_cls"),
    (
        ("IC-9700", 0xA2, Ic9700SerialRadio),
        ("IC-7610", 0x98, Icom7610SerialRadio),
    ),
)
async def test_older_dual_rx_models_read_main_direct(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    """(f) IC-9700 and IC-7610 read MAIN through 25 00 / 26 00 too.

    Core saw MAIN, then the panel moves to SUB: get_freq(0) and get_mode(0)
    still return MAIN's values over the own-address reads, never SUB's; an
    unasked 00 while MAIN is selected still files under MAIN as before."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = CivSerialFake(
            model=model, model_id=bytes((addr,)), echo=False, synthesize_main_sub=True
        )
        fake.sub_frequency_hz = _FREQ_SUB
        fake.sub_mode = 0x03
        fake.sub_filter_width = 2
        radio = _dual_band_radio_for(model, addr, radio_cls, fake)
        try:
            await _connect_serial(clock, radio, model)
            assert await _read(clock, radio.get_freq(0)) == _FREQ_MAIN
            assert await _read(clock, radio.get_mode(0)) == ("USB", 1)
            # Filing as before: an unasked 00 names the selected receiver,
            # so one carrying SUB's bytes while MAIN is selected files MAIN.
            fake.emit(_literal(f"FEFEE0{addr:02X}00" + "0040070700" + "FD"))
            await clock.elapse(0.5)
            store = radio._state_store.snapshot()
            assert (
                store.field(FieldPath.active("0", "freq_mode", "freq_hz")).value
                == _FREQ_SUB
            )
            # The panel moves behind Core's back: Core still believes MAIN
            # is selected, the bench already listens on SUB.
            fake.select_sub()
            before = len(fake.wire_frames)
            assert await _read(clock, radio.get_freq(0)) == _FREQ_MAIN
            assert await _read(clock, radio.get_mode(0)) == ("USB", 1)
            assert await _read(clock, radio.get_filter(0)) == 1
            bodies = {raw[4:-1] for raw in fake.wire_frames[before:]}
            assert bytes.fromhex("2500") in bodies
            assert bytes.fromhex("2600") in bodies
            assert bytes.fromhex("03") not in bodies
            assert bytes.fromhex("04") not in bodies
            store = radio._state_store.snapshot()
            assert (
                store.field(FieldPath.active("0", "freq_mode", "freq_hz")).value
                == _FREQ_MAIN
            )
            assert (
                store.field(FieldPath.active("0", "freq_mode", "mode")).value == "USB"
            )
            assert radio.radio_state.main.freq == _FREQ_MAIN
            assert radio.radio_state.main.mode == "USB"

            # A value of MAIN written back would reach SUB now. Core still
            # remembers MAIN and the answer that says otherwise is lost: not
            # ready, no write.
            fake.lose_next_answer(0x07)
            with pytest.raises(RadioNotReadyError):
                await _read(clock, radio.set_filter(2, receiver=0))
            # A restored snapshot leaves the receiver on the panel alone.
            await _read(
                clock,
                radio.restore_state(
                    {"frequency": _FREQ_MAIN, "mode": Mode.USB, "filter": 1}
                ),
            )
            with pytest.raises(ReceiverNotSelectedError):
                await _read(clock, radio.set_filter(2, receiver=0))
            assert not any(frame.command in (0x05, 0x06) for frame in fake.commands)

            # Core knows SUB is selected and hears SUB's dial; a lost answer
            # to MAIN's read is replaced by MAIN's last value, never SUB's.
            selected = await _read(
                clock, radio.send_civ(0x07, data=b"\xd2", wait_response=True)
            )
            assert selected is not None and bytes(selected.data) == b"\xd2\x01"
            fake.emit(_literal(f"FEFEE0{addr:02X}00" + "0040070700" + "FD"))
            fake.emit(_literal(f"FEFEE0{addr:02X}01" + "0302" + "FD"))
            await clock.elapse(0.5)
            fake.lose_next_answer(0x25)
            assert await _read(clock, radio.get_freq(0)) == _FREQ_MAIN
            # SUB's IF width (1A 03) is not MAIN's filter number either.
            fake.emit(_literal(f"FEFEE0{addr:02X}1A03" + "20" + "FD"))
            await clock.elapse(0.5)
            assert radio._state_cache.filter_width not in (None, 1)
            fake.lose_next_answer(0x26)
            assert await _read(clock, radio.get_mode(0)) == ("USB", 1)
            fake.lose_next_answer(0x26)
            assert await _read(clock, radio.get_filter(0)) == 1

            _assert_only_profile_reads(radio._profile, fake)
            await _assert_ptt_keys_as_before(clock, radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(120)
async def test_ic9700_old_firmware_silent_selected_reads_fall_back_to_plain(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(g) An IC-9700 whose firmware never answers 25 00 / 26 00.

    SUB selected from the start: MAIN is unreadable and nothing is cached,
    so both reads time out instead of returning SUB's values. With MAIN
    selected and split off the reads fall back to 03 / 04 and return MAIN's
    values; back on SUB the cached MAIN value answers, never SUB's."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = CivSerialFake(
            model="IC-9700",
            model_id=bytes((0xA2,)),
            echo=False,
            synthesize_main_sub=True,
        )
        fake.mute_commands(0x25, 0x26)
        fake.sub_frequency_hz = _FREQ_SUB
        fake.sub_mode = 0x03
        fake.sub_filter_width = 2
        fake.select_sub()
        fake.hold(b"\x0f", b"\x00")  # the fake answers no split read natively
        radio = _dual_band_radio_for("IC-9700", 0xA2, Ic9700SerialRadio, fake)
        try:
            await _connect_serial(clock, radio, "IC-9700")
            selected = await _read(
                clock, radio.send_civ(0x07, data=b"\xd2", wait_response=True)
            )
            assert selected is not None and bytes(selected.data) == b"\xd2\x01"
            before = len(fake.wire_frames)
            with pytest.raises(TimeoutError) as freq_exc:
                await _read(clock, radio.get_freq(0))
            assert not isinstance(freq_exc.value, RadioNotReadyError)
            with pytest.raises(TimeoutError) as mode_exc:
                await _read(clock, radio.get_mode(0))
            assert not isinstance(mode_exc.value, RadioNotReadyError)
            bodies = {raw[4:-1] for raw in fake.wire_frames[before:]}
            assert bytes.fromhex("2500") in bodies
            assert bytes.fromhex("2600") in bodies
            assert bytes.fromhex("03") not in bodies
            assert bytes.fromhex("04") not in bodies
            # MAIN selected again and split off: the plain reads stand in,
            # though Core still remembers SUB.
            fake.select_main()
            before = len(fake.wire_frames)
            assert await _read(clock, radio.get_freq(0)) == _FREQ_MAIN
            assert await _read(clock, radio.get_mode(0)) == ("USB", 1)
            bodies = {raw[4:-1] for raw in fake.wire_frames[before:]}
            assert bytes.fromhex("2500") in bodies
            assert bytes.fromhex("03") in bodies
            assert bytes.fromhex("2600") in bodies
            assert bytes.fromhex("04") in bodies
            # Back on SUB: the cached MAIN value answers, never SUB's.
            fake.select_sub()
            selected = await _read(
                clock, radio.send_civ(0x07, data=b"\xd2", wait_response=True)
            )
            assert selected is not None and bytes(selected.data) == b"\xd2\x01"
            before = len(fake.wire_frames)
            assert await _read(clock, radio.get_freq(0)) == _FREQ_MAIN
            bodies = {raw[4:-1] for raw in fake.wire_frames[before:]}
            assert bytes.fromhex("2500") in bodies
            assert bytes.fromhex("03") not in bodies

            # The operator presses SUB and Core has not heard of it: the radio
            # is asked first, no plain read goes out, and MAIN's last value
            # answers; without one the read times out.
            fake.select_main()
            await _read(clock, radio.send_civ(0x07, data=b"\xd2", wait_response=True))
            fake.select_sub()
            before = len(fake.wire_frames)
            assert await _read(clock, radio.get_freq(0)) == _FREQ_MAIN
            assert bytes.fromhex("03") not in {
                raw[4:-1] for raw in fake.wire_frames[before:]
            }
            assert await _read(clock, radio.get_freq(0)) == _FREQ_MAIN
            fake.select_main()
            await _read(clock, radio.send_civ(0x07, data=b"\xd2", wait_response=True))
            fake.select_sub()
            radio._state_cache.invalidate_mode()
            before = len(fake.wire_frames)
            with pytest.raises(TimeoutError):
                await _read(clock, radio.get_mode(0))
            assert bytes.fromhex("04") not in {
                raw[4:-1] for raw in fake.wire_frames[before:]
            }

            _assert_only_profile_reads(radio._profile, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(120)
async def test_ic9700_old_firmware_first_read_after_connect(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(g2) An SDK caller with no poll and no earlier split read: the first
    get_freq(0) / get_mode(0) answer, the second does not wait for 25 00
    again, and an incomplete confirmation is a no."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = CivSerialFake(
            model="IC-9700",
            model_id=bytes((0xA2,)),
            echo=False,
            synthesize_main_sub=True,
        )
        fake.mute_commands(0x25, 0x26)
        fake.sub_frequency_hz = _FREQ_SUB
        fake.hold(b"\x0f", b"\x00")
        radio = _dual_band_radio_for("IC-9700", 0xA2, Ic9700SerialRadio, fake)
        try:
            await _connect_serial(clock, radio, "IC-9700")
            assert await _read(clock, radio.get_freq(0)) == _FREQ_MAIN
            assert await _read(clock, radio.get_mode(0)) == ("USB", 1)
            before = len(fake.wire_frames)
            assert await _read(clock, radio.get_freq(0)) == _FREQ_MAIN
            assert [raw[4:-1] for raw in fake.wire_frames[before:]] == [
                bytes.fromhex("07D2"),
                bytes.fromhex("0F"),
                bytes.fromhex("03"),
                bytes.fromhex("07D2"),
                bytes.fromhex("0F"),
            ]
            # A lost plain answer ends the shortcut: MAIN's own address first.
            radio._state_cache.invalidate_freq()
            fake.lose_next_answer(0x03)
            with pytest.raises(TimeoutError):
                await _read(clock, radio.get_freq(0))
            before = len(fake.wire_frames)
            assert await _read(clock, radio.get_freq(0)) == _FREQ_MAIN
            assert fake.wire_frames[before][4:-1] == bytes.fromhex("2500")
            # SUB pressed right before the plain read, and a select of MAIN
            # queued right behind it: the radio says MAIN before and after,
            # and still the value is SUB's.
            send = radio._send_civ_expect

            async def pressed_meanwhile(civ: bytes, **kwargs: Any) -> Any:
                if kwargs.get("label") != "get_freq":
                    return await send(civ, **kwargs)
                fake.select_sub()
                answer = await send(civ, **kwargs)
                with radio._vfo_selection_change():
                    fake.select_main()
                return answer

            radio._state_cache.invalidate_freq()
            with monkeypatch.context() as patched:
                patched.setattr(radio, "_send_civ_expect", pressed_meanwhile)
                with pytest.raises(TimeoutError):
                    await _read(clock, radio.get_freq(0))
            assert await _read(clock, radio.get_freq(0)) == _FREQ_MAIN
            # Split on: no plain read stands in.
            fake.hold(b"\x0f", b"\x01")
            radio._state_cache.invalidate_freq()
            with pytest.raises(TimeoutError):
                await _read(clock, radio.get_freq(0))
            fake.hold(b"\x0f", b"\x00")
            # SUB pressed, and the answer that would say so comes cut short:
            # what Core remembers (MAIN) must not vouch for SUB's value.
            fake.select_sub()
            fake.hold(b"\x07\xd2", b"")
            with pytest.raises(TimeoutError):
                await _read(clock, radio.get_freq(0))

            _assert_only_profile_reads(radio._profile, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(120)
async def test_ic9700_lost_first_answer_does_not_end_the_own_read(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(g3) A healthy radio loses its very first 25 00 answer while split is
    on, so no plain read can stand in: the next read asks 25 00 again."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = CivSerialFake(
            model="IC-9700",
            model_id=bytes((0xA2,)),
            echo=False,
            synthesize_main_sub=True,
        )
        fake.hold(b"\x0f", b"\x01")
        fake.lose_next_answer(0x25)
        radio = _dual_band_radio_for("IC-9700", 0xA2, Ic9700SerialRadio, fake)
        try:
            await _connect_serial(clock, radio, "IC-9700")
            with pytest.raises(TimeoutError):
                await _read(clock, radio.get_freq(0))
            assert await _read(clock, radio.get_freq(0)) == _FREQ_MAIN
            assert bytes.fromhex("03") not in {raw[4:-1] for raw in fake.wire_frames}

            _assert_only_profile_reads(radio._profile, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(120)
async def test_ic9700_answered_selected_read_never_falls_back(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(h) A 25 00 answered once stays answered: losing one answer returns
    the cached MAIN value, never a 03 in its place. Same for 26 00 / 04."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = CivSerialFake(
            model="IC-9700",
            model_id=bytes((0xA2,)),
            echo=False,
            synthesize_main_sub=True,
        )
        radio = _dual_band_radio_for("IC-9700", 0xA2, Ic9700SerialRadio, fake)
        try:
            await _connect_serial(clock, radio, "IC-9700")
            assert await _read(clock, radio.get_freq(0)) == _FREQ_MAIN
            fake.lose_next_answer(0x25)
            before = len(fake.wire_frames)
            assert await _read(clock, radio.get_freq(0)) == _FREQ_MAIN
            bodies = {raw[4:-1] for raw in fake.wire_frames[before:]}
            assert bytes.fromhex("2500") in bodies
            assert bytes.fromhex("03") not in bodies
            assert await _read(clock, radio.get_mode(0)) == ("USB", 1)
            fake.lose_next_answer(0x26)
            before = len(fake.wire_frames)
            assert await _read(clock, radio.get_mode(0)) == ("USB", 1)
            bodies = {raw[4:-1] for raw in fake.wire_frames[before:]}
            assert bytes.fromhex("2600") in bodies
            assert bytes.fromhex("04") not in bodies

            _assert_only_profile_reads(radio._profile, fake)
        finally:
            await radio.disconnect()
