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
from collections.abc import Collection, Coroutine, Iterator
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
    ConnectionError,
    ReceiverNotSelectedError,
    TimeoutError,
)
from rigplane.core.radio_protocol import RadioIdentityStatus
from rigplane.core.radio_transport import control_transport_of
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.profiles import ReceiveOnlySpec
from rigplane.profiles.rig_loader import discover_rigs
from rigplane.rigctld.contract import RigctldCommand, RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.rigctld.server import RigctldServer
from rigplane.runtime import _civ_rx
from rigplane.runtime._state_queries import (
    acquisition_query_resolver_for_profile,
    wire_parts_for_query,
)
from rigplane.runtime.callable_support import main_has_own_read
from rigplane.runtime.tx_interlock import check_receive_only_frame
from rigplane.testing.timing import VirtualClock, virtual_clock
from rigplane.web.radio_poller import CommandQueue, RadioPoller, SelectVfo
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
    recording; a fake built directly refuses these reads as before. The
    dual-band writes stay off too: 25 00 / 26 00 with data, 07 D0/D1/B0,
    16 59 with data and 27 12 with data are NAKed, and the panel state is
    untouched."""
    fake = CivSerialFake(model=model, model_id=bytes.fromhex(addr), echo=False)
    for read in reads:
        reply = await _ask(fake, f"FEFE{addr}E0{read}FD")
        assert reply == _literal(f"FEFEE0{addr}FAFD"), read
    for write in (
        "25000000101400",  # 25 00 + 14.100 MHz
        "2600050002",  # 26 00 + FM, DATA off, FIL2
        "07D0",
        "07D1",
        "07B0",
        "165901",
        "271201",
    ):
        reply = await _ask(fake, f"FEFE{addr}E0{write}FD")
        assert reply == _literal(f"FEFEE0{addr}FAFD"), write
    assert fake.frequency_hz == _FREQ_MAIN
    assert (fake.mode, fake.filter_width) == (0x01, 1)
    assert fake.selected_receiver == 0 and fake.dualwatch is False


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
async def test_identity_status_and_key_release(clock: VirtualClock) -> None:
    """19 00 answers the placeholder; 1C 00 reads the key state; 1C 00 01
    keys and 1C 00 00 unkeys, ptt following both, as on a radio. An
    selector the guide does not list (07 C2, p.5) gets a NAK (FA). Every frame
    is recorded."""
    fake = _profile_fake()
    assert await _ask(fake, "FEFEBAE01900FD") == _literal("FEFEE0BA190000FD")
    assert await _ask(fake, "FEFEBAE01C00FD") == _literal("FEFEE0BA1C0000FD")
    assert fake.ptt is False
    assert await _ask(fake, "FEFEBAE01C0001FD") == _literal("FEFEE0BAFBFD")
    assert fake.ptt is True
    assert await _ask(fake, "FEFEBAE01C00FD") == _literal("FEFEE0BA1C0001FD")
    assert await _ask(fake, "FEFEBAE01C0000FD") == _literal("FEFEE0BAFBFD")
    assert fake.ptt is False
    assert await _ask(fake, "FEFEBAE01C00FD") == _literal("FEFEE0BA1C0000FD")
    assert await _ask(fake, "FEFEBAE007C2FD") == _literal("FEFEE0BAFAFD")
    assert await _ask(fake, "FEFEBAE01C01FD") == _literal("FEFEE0BAFAFD")
    bodies = [(frame.command, frame.sub, bytes(frame.data)) for frame in fake.commands]
    assert bodies == [
        (0x19, 0x00, b""),
        (0x1C, 0x00, b""),
        (0x1C, 0x00, b"\x01"),
        (0x1C, 0x00, b""),
        (0x1C, 0x00, b"\x00"),
        (0x1C, 0x00, b""),
        (0x07, None, b"\xc2"),
        (0x1C, 0x01, b""),
    ]


@virtual_clock
async def test_wire_select_swap_and_dualwatch(clock: VirtualClock) -> None:
    """07 D0/D1 select MAIN/SUB over the wire (guide p.5), 07 B0 exchanges
    the two banks, 07 D2 reads the selection, and 16 59 with data switches
    dualwatch (guide: 00 off, 01 on). Anything else on these subcommands is
    NAKed and moves nothing."""
    fake = _profile_fake()
    fake.sub_frequency_hz, fake.sub_mode = _FREQ_SUB, 0x03
    fake.sub_filter_width = 2
    assert await _ask(fake, "FEFEBAE007D2FD") == _literal("FEFEE0BA07D200FD")
    assert await _ask(fake, "FEFEBAE007D1FD") == _literal("FEFEE0BAFBFD")
    assert fake.selected_receiver == 1
    assert await _ask(fake, "FEFEBAE007D2FD") == _literal("FEFEE0BA07D201FD")
    fake.frequency_hz = 14_100_000
    fake.mode = 0x05
    fake.filter_width = 2
    assert await _ask(fake, "FEFEBAE007B0FD") == _literal("FEFEE0BAFBFD")
    assert fake.selected_receiver == 1
    assert fake.frequency_hz == _FREQ_SUB
    assert (fake.mode, fake.filter_width) == (0x03, 2)
    assert fake.sub_frequency_hz == 14_100_000
    assert (fake.sub_mode, fake.sub_filter_width) == (0x05, 2)
    assert await _ask(fake, "FEFEBAE007D0FD") == _literal("FEFEE0BAFBFD")
    assert fake.selected_receiver == 0
    assert await _ask(fake, "FEFEBAE0165901FD") == _literal("FEFEE0BAFBFD")
    assert fake.dualwatch is True
    assert await _ask(fake, "FEFEBAE01659FD") == _literal("FEFEE0BA165901FD")
    assert await _ask(fake, "FEFEBAE0165900FD") == _literal("FEFEE0BAFBFD")
    assert fake.dualwatch is False
    assert await _ask(fake, "FEFEBAE0165902FD") == _literal("FEFEE0BAFAFD")
    assert fake.dualwatch is False
    assert await _ask(fake, "FEFEBAE007D000FD") == _literal("FEFEE0BAFAFD")
    assert fake.selected_receiver == 0


@virtual_clock
async def test_relative_vfo_writes_hit_main_only(clock: VirtualClock) -> None:
    """25 00 with data writes MAIN's selected VFO, 25 01 / 26 01 MAIN's other
    VFO, never SUB; the reads then return what was written."""
    fake = _profile_fake()
    fake.sub_frequency_hz, fake.sub_mode = _FREQ_SUB, 0x03
    fake.sub_filter_width = 2
    # 25 00 + 14.100 MHz in BCD, little-endian on the wire.
    assert await _ask(fake, "FEFEBAE025000000101400FD") == _literal("FEFEE0BAFBFD")
    assert fake.frequency_hz == 14_100_000
    assert fake.sub_frequency_hz == _FREQ_SUB
    assert await _ask(fake, "FEFEBAE02500FD") == _literal("FEFEE0BA25000000101400FD")
    # 25 01 + 7.050 MHz: MAIN's other VFO moves, SUB never does.
    assert await _ask(fake, "FEFEBAE025010000050700FD") == _literal("FEFEE0BAFBFD")
    assert fake._unselected_frequency_hz == 7_050_000
    assert await _ask(fake, "FEFEBAE02501FD") == _literal("FEFEE0BA25010000050700FD")
    assert fake.sub_frequency_hz == _FREQ_SUB
    # 26 01 + FM/DATA0/FIL3 for the other VFO. The profile does not send the
    # 26 00 write, so the fake refuses it.
    assert await _ask(fake, "FEFEBAE02600030102FD") == _literal("FEFEE0BAFAFD")
    assert (fake.mode, fake._data_mode, fake.filter_width) == (0x01, 0, 1)
    assert await _ask(fake, "FEFEBAE02601050003FD") == _literal("FEFEE0BAFBFD")
    assert (fake._unselected_mode, fake._unselected_data_mode) == (0x05, 0)
    assert fake._unselected_filter_width == 3
    assert await _ask(fake, "FEFEBAE02601FD") == _literal("FEFEE0BA2601050003FD")
    assert (fake.sub_mode, fake.sub_filter_width) == (0x03, 2)


@virtual_clock
async def test_data_mode_routing_follows_the_panel(clock: VirtualClock) -> None:
    """1A 06 reads and writes the shown receiver's DATA flag and filter:
    the MAIN write keeps MAIN's filter, the SUB write keeps SUB's, and
    neither receiver sees the other's."""
    fake = _profile_fake()
    assert await _ask(fake, "FEFEBAE01A06FD") == _literal("FEFEE0BA1A060000FD")
    assert await _ask(fake, "FEFEBAE01A060102FD") == _literal("FEFEE0BAFBFD")
    assert await _ask(fake, "FEFEBAE01A06FD") == _literal("FEFEE0BA1A060102FD")
    assert await _ask(fake, "FEFEBAE007D1FD") == _literal("FEFEE0BAFBFD")
    assert await _ask(fake, "FEFEBAE01A06FD") == _literal("FEFEE0BA1A060000FD")
    assert await _ask(fake, "FEFEBAE01A060103FD") == _literal("FEFEE0BAFBFD")
    assert await _ask(fake, "FEFEBAE01A06FD") == _literal("FEFEE0BA1A060103FD")
    assert await _ask(fake, "FEFEBAE007D0FD") == _literal("FEFEE0BAFBFD")
    assert await _ask(fake, "FEFEBAE01A06FD") == _literal("FEFEE0BA1A060102FD")


@virtual_clock
async def test_scope_view_writes_move_the_sweeps(clock: VirtualClock) -> None:
    """27 12 selects the shown receiver; 27 14, 27 15 and 27 16 with data
    set the addressed receiver's mode, half-width span and fixed edge, which
    the synthetic sweeps are built from. A fixed/scroll write without a
    panel-set window, and any other payload, is NAKed."""
    fake = _profile_fake()
    assert await _ask(fake, "FEFEBAE0271201FD") == _literal("FEFEE0BAFBFD")
    assert await _ask(fake, "FEFEBAE02712FD") == _literal("FEFEE0BA271201FD")
    assert await _ask(fake, "FEFEBAE0271401FD") == _literal("FEFEE0BA27140100FD")
    assert await _ask(fake, "FEFEBAE0271501FD") == _literal(
        "FEFEE0BA2715010025000000FD"
    )
    # SUB half-width span to 5 kHz (BCD, little-endian on the wire).
    assert await _ask(fake, "FEFEBAE02715010050000000FD") == _literal("FEFEE0BAFBFD")
    assert await _ask(fake, "FEFEBAE0271501FD") == _literal(
        "FEFEE0BA2715010050000000FD"
    )
    assert await _ask(fake, "FEFEBAE027140100FD") == _literal("FEFEE0BAFBFD")
    assert await _ask(fake, "FEFEBAE027160102FD") == _literal("FEFEE0BAFBFD")
    assert await _ask(fake, "FEFEBAE0271601FD") == _literal("FEFEE0BA27160102FD")
    # MAIN has no panel-set window: fixed mode is NAKed, centre is not.
    assert await _ask(fake, "FEFEBAE027140001FD") == _literal("FEFEE0BAFAFD")
    assert await _ask(fake, "FEFEBAE027140000FD") == _literal("FEFEE0BAFBFD")
    # Anything else on these subcommands is NAKed: a truncated span, a
    # mode outside 0-3, a receiver outside 0-1; the good state stays put.
    assert await _ask(fake, "FEFEBAE02715010050FD") == _literal("FEFEE0BAFAFD")
    assert await _ask(fake, "FEFEBAE027140009FD") == _literal("FEFEE0BAFAFD")
    assert await _ask(fake, "FEFEBAE0271202FD") == _literal("FEFEE0BAFAFD")
    assert await _ask(fake, "FEFEBAE0271501FD") == _literal(
        "FEFEE0BA2715010050000000FD"
    )
    assert await _ask(fake, "FEFEBAE0271601FD") == _literal("FEFEE0BA27160102FD")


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


# Every read the end-to-end tests below may send, by hand, as whole command
# bodies. Key/unkey frames are checked separately in _assert_ptt_key_release,
# never in this set.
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
assert len(_ALLOWED_READS) == 12  # the whole read set the tests exercise


def _assert_only_reads(fake: CivSerialFake) -> None:
    """Every frame Core put on the wire is one of the 12 reads above, the
    frames a silent radio never heard included. Whole bodies are compared, so
    a wrapped read or a frame to any other address would show too. Call this
    before the key/release below: the two PTT frames are checked there."""
    sent = set()
    for raw in fake.wire_frames:
        assert raw[:4] == bytes([0xFE, 0xFE, _ADDR, _FROM_CONTROLLER]), raw.hex()
        assert raw[-1:] == b"\xfd", raw.hex()
        sent.add(raw[4:-1])
    assert sent, "the radio was never asked anything"
    assert sent <= _ALLOWED_READS, [body.hex() for body in sent - _ALLOWED_READS]


async def _assert_ptt_key_release(
    clock: VirtualClock, radio: Ic9700SerialRadio, fake: CivSerialFake
) -> None:
    """Key and unkey through the production class: 1C 00 01 then 1C 00 00 go
    out, ptt follows, and the fake ends unkeyed."""
    before = len(fake.commands)
    await _read(clock, radio.set_ptt(True))
    assert fake.ptt is True
    await _read(clock, radio.set_ptt(False))
    assert fake.ptt is False
    keys = [
        bytes(frame.data)
        for frame in fake.commands[before:]
        if (frame.command, frame.sub) == (0x1C, 0x00)
    ]
    assert keys == [b"\x01", b"\x00"]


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
            assert store.field(FieldPath.receiver("0", "meters", "s_meter")).value == 0
            assert store.field(FieldPath.receiver("1", "meters", "s_meter")).value == 60

            _assert_only_reads(fake)
            await _assert_ptt_key_release(clock, radio, fake)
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
            await _assert_ptt_key_release(clock, radio, fake)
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
            await _assert_ptt_key_release(clock, radio, fake)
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
            await _assert_ptt_key_release(clock, radio, fake)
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
            await _assert_ptt_key_release(clock, radio, fake)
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
            await _assert_ptt_key_release(clock, radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(120)
async def test_tune_main_and_span_over_usb(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full control over USB: set_freq tunes MAIN (05), set_mode with a
    filter modes it (06), and set_scope_span narrows the panorama
    (27 15); the exact bytes go out, the fake's state moves, and the
    read-backs return what was written."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            await _read(clock, radio.set_freq(14_100_000))
            bodies = [raw[4:-1] for raw in fake.wire_frames]
            assert bytes.fromhex("050000101400") in bodies
            assert fake.frequency_hz == 14_100_000
            assert await _read(clock, radio.get_freq()) == 14_100_000
            await _read(clock, radio.set_mode("FM", filter_width=2))
            bodies = [raw[4:-1] for raw in fake.wire_frames]
            assert bytes.fromhex("060502") in bodies
            assert (fake.mode, fake.filter_width) == (0x05, 2)
            assert await _read(clock, radio.get_mode()) == ("FM", 2)
            seen = await _enable_scope_collecting(clock, radio)
            await clock.elapse(1.0)
            assert len(seen) > 0
            await _read(clock, radio.set_scope_span(3))
            bodies = [bytes(raw[4:-1]) for raw in fake.wire_frames]
            assert bytes.fromhex("2715000050020000") in bodies
            assert await _read(clock, radio.get_scope_span()) == 3
            await clock.elapse(1.0)
            assert (seen[-1].start_freq_hz, seen[-1].end_freq_hz) == (
                14_075_000,
                14_125_000,
            )
            assert radio.scope_session().span_settled(0)
            await _disable_scope(clock, radio)
            _assert_only_scope_bodies(
                fake,
                extra={
                    bytes.fromhex("050000101400"),
                    bytes.fromhex("060502"),
                    bytes.fromhex("2715000050020000"),
                },
            )
            await _assert_ptt_key_release(clock, radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_sub_mode_and_filter_writes_leave_main_alone(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With SUB selected, a mode and a filter change for SUB reach SUB (06),
    never MAIN: 26 00 would write MAIN whichever receiver is selected."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        fake.sub_mode = 0x03
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            await _read(clock, radio.select_receiver(1))
            await _read(clock, radio.set_mode("FM", filter_width=2, receiver=1))
            assert await _read(clock, radio.get_mode(receiver=1)) == ("FM", 2)
            assert (fake.sub_mode, fake.sub_filter_width) == (0x05, 2)
            await _read(clock, radio.set_filter(3, receiver=1))
            assert await _read(clock, radio.get_mode(receiver=1)) == ("FM", 3)
            assert (fake.sub_mode, fake.sub_filter_width) == (0x05, 3)
            # DATA goes out with its filter byte (guide p. 27), to SUB too.
            await _read(clock, radio.set_data_mode(True, receiver=1))
            assert (fake._sub_data_mode, fake._data_mode) == (1, 0)
            await _read(clock, radio.set_data_mode(False, receiver=1))
            assert (fake._sub_data_mode, fake._data_mode) == (0, 0)
            bodies = [raw[4:-1] for raw in fake.wire_frames]
            writes = [body for body in bodies if body[:2] == b"\x1a\x06"]
            assert [body for body in writes if len(body) > 2] == [
                bytes.fromhex("1A060101"),
                bytes.fromhex("1A060000"),
            ]
            assert (fake.mode, fake.filter_width) == (0x01, 1)

            # A logging program over rigctld: DATA goes on with the filter of
            # the asked passband, not with FIL1.
            handler = RigctldHandler(radio, RigctldConfig())
            for passband, filter_num, data_on in (
                ("2400", 2, "FEFEBAE01A060102FD"),
                ("1800", 3, "FEFEBAE01A060103FD"),
            ):
                command = RigctldCommand(
                    short_cmd="M",
                    long_cmd="set_mode",
                    args=("PKTUSB", passband),
                    is_set=True,
                )
                assert (await _read(clock, handler.execute(command))).ok
                assert _literal(data_on) in fake.wire_frames
                assert (fake.sub_mode, fake._sub_data_mode) == (0x01, 1)
                assert fake.sub_filter_width == filter_num
            assert (fake.mode, fake._data_mode, fake.filter_width) == (0x01, 0, 1)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_vfo_choice_on_sub_keeps_subs_own_frequency(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VFO B chosen on the page while SUB is selected: 07 01 goes out and no
    25/26 answer, which is always MAIN's, is filed as SUB's. On MAIN the same
    choice shows MAIN's other VFO."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        # SUB: VFO A on 2 m, VFO B on 7 MHz; MAIN's pair is on 14 MHz.
        assert await _ask(fake, "FEFEBAE007D1FD") == _literal("FEFEE0BAFBFD")
        fake.sub_frequency_hz, fake.sub_mode = _FREQ_2M, 0x05
        assert await _ask(fake, "FEFEBAE00701FD") == _literal("FEFEE0BAFBFD")
        fake.sub_frequency_hz = _FREQ_SUB
        assert await _ask(fake, "FEFEBAE00700FD") == _literal("FEFEE0BAFBFD")
        assert await _ask(fake, "FEFEBAE007D0FD") == _literal("FEFEE0BAFBFD")
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            store = radio.state_store
            poller = RadioPoller(radio, CommandQueue(), state_store=store)
            main, sub = (FieldPath.active(rx, "freq_mode", "freq_hz") for rx in "01")
            for selected in (True, False):
                await _read(clock, radio.read_relative_vfo(selected=selected))
            main_pair = [
                role("0", "freq_mode", name)
                for role in (FieldPath.active, FieldPath.unselected)
                for name in ("freq_hz", "mode")
            ]
            before = [store.field(path).value for path in main_pair]
            await _read(clock, radio.select_receiver(1))
            assert await _read(clock, radio.get_freq(receiver=1)) == _FREQ_2M
            assert store.field(sub).value == _FREQ_2M

            await _read(clock, radio.set_freq(_FREQ_2M + 25_000, receiver=1))
            await _read(clock, poller._execute(SelectVfo("B")))  # noqa: SLF001
            assert _literal("FEFEBAE00701FD") in fake.wire_frames
            assert store.field(sub).value == fake.sub_frequency_hz == _FREQ_SUB
            # MAIN's pair is known as before.
            assert [store.field(path).value for path in main_pair] == before
            await _read(clock, poller._execute(SelectVfo("A")))  # noqa: SLF001
            assert store.field(sub).value == _FREQ_2M + 25_000
            assert fake.frequency_hz == _FREQ_MAIN

            await _read(clock, radio.select_receiver(0))
            await _read(clock, radio.set_freq(14_100_000, receiver=0))
            await _read(clock, poller._execute(SelectVfo("B")))  # noqa: SLF001
            assert store.field(main).value == fake.frequency_hz == _FREQ_MAIN
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_main_tune_while_sub_selected_is_refused(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With SUB selected on the panel, a tune for MAIN follows the shared
    rule: ReceiverNotSelectedError before a byte leaves, and SUB's
    frequency did not change. Core never switches the selection itself."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            await _read(clock, radio.select_receiver(1))
            assert fake.selected_receiver == 1
            assert bytes.fromhex("07D1") in [raw[4:-1] for raw in fake.wire_frames]
            mark = len(fake.wire_frames)
            sub_before = fake.sub_frequency_hz
            main_before = fake.frequency_hz
            with pytest.raises(ReceiverNotSelectedError):
                await _read(clock, radio.set_freq(_FREQ_2M, receiver=0))
            assert len(fake.wire_frames) == mark
            assert fake.sub_frequency_hz == sub_before
            assert fake.frequency_hz == main_before
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_key_and_unkey_over_usb(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """set_ptt keys and unkeys through the production class: 1C 00 01 then
    1C 00 00 go out over USB and the fake's ptt follows both."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            await _read(clock, radio.set_ptt(True))
            assert fake.ptt is True
            await _read(clock, radio.set_ptt(False))
            assert fake.ptt is False
            bodies = [raw[4:-1] for raw in fake.wire_frames]
            assert bytes.fromhex("1C0001") in bodies
            assert bytes.fromhex("1C0000") in bodies
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(120)
async def test_keyed_link_loss_then_release(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keyed, the USB port disappears, comes back, and the release reaches
    the returned device: the radio holds TX while gone, and the fake ends
    unkeyed after the OFF."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            await _read(clock, radio.set_ptt(True))
            assert fake.ptt is True
            mark = len(fake.wire_frames)
            fake.usb_vanish()
            await clock.elapse_until(
                lambda: not radio.connected, limit=15.0, description="link down"
            )
            with pytest.raises((ConnectionError, OSError)):
                await _read(clock, radio.get_freq(bypass_cache=True))
            assert fake.ptt is True
            fake.usb_reappear()
            await clock.elapse_until(
                lambda: radio.connected, limit=30.0, description="link back"
            )
            assert await _read(clock, radio.get_freq(bypass_cache=True)) == _FREQ_MAIN
            await _read(clock, radio.set_ptt(False))
            assert fake.ptt is False
            offs = [
                raw
                for raw in fake.wire_frames[mark:]
                if raw[4:-1] == bytes.fromhex("1C0000")
            ]
            assert offs, "the release never reached the returned device"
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
            assert main_has_own_read(radio._profile)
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
            await _assert_ptt_key_release(clock, radio, fake)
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
            # Nor do they reach the values that stand in for a MAIN answer: a
            # 26 00 answer without a filter gives no filter, not SUB's.
            assert radio.state_cache.freq != _FREQ_SUB
            assert radio.state_cache.mode != "CW"
            fake.hold(b"\x26\x00", b"\x01\x00")
            assert await _read(clock, radio.get_mode(0)) == ("USB", None)
            assert await _read(clock, radio.get_filter(0)) is None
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
            await _assert_ptt_key_release(clock, radio, fake)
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
            assert store.field(FieldPath.receiver("1", "meters", "s_meter")).value == 60
            assert (
                store.field(FieldPath.receiver("1", "operator_toggles", "dcd")).value
                is False
            )

            _assert_only_reads(fake)
            await _assert_ptt_key_release(clock, radio, fake)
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


def test_only_this_profile_reads_main_by_its_own_address() -> None:
    """The rule is profile data; the IC-7610 and the IC-9700 read as before."""
    rigs = discover_rigs(REPO_ROOT / "rigs")
    assert {
        model for model, rig in rigs.items() if main_has_own_read(rig.to_profile())
    } == {"IC-7110"}


# ---------------------------------------------------------------------------
# MOR-7005 part B: the receive-only panorama on the simulator
# ---------------------------------------------------------------------------
# The synthetic scope source (rigplane_testkit/sim/scope_synth.py) builds
# whole 11-part USB sweeps live from the panel state: 475 points, part 1
# metadata only, parts 2-10 fifty points, part 11 twenty-five. Every
# expected byte below is a hand-written literal, never computed by the
# product or the fake. The default panel state is MAIN shown, centre mode,
# 2500 Hz half-width span, edge 1, in range, no signals and a
# flat floor of 20/160 — the sim profile's gaps say so too.

_SCOPE_SPAN_DEFAULT_HZ = 2_500
_SCOPE_FLOOR = 20
_SCOPE_BINS = 475

# Every body Core may put on the wire in the scope tests below, by hand:
# the 12 receive reads, the 10 scope reads the shared panorama path sends
# (flags, shown receiver, single scope, and the MAIN/SUB mode/span/edge
# views) and the 4 flag writes. Viewport writes (mode, span, edge) go out
# only where a test applies them, and are passed in as extra there.
_ALLOWED_SCOPE_BODIES = {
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
        "2710",
        "2711",
        "2712",
        "2713",
        # Bare receiver-view selectors: listed for the loader, never sent
        # (Core always adds the 00/01 receiver byte).
        "2714",
        "2715",
        "2716",
        "271400",
        "271401",
        "271500",
        "271501",
        "271600",
        "271601",
        "271000",
        "271001",
        "271100",
        "271101",
    )
}
assert len(_ALLOWED_SCOPE_BODIES) == 29  # the whole scope set


def _assert_only_scope_bodies(
    fake: CivSerialFake, extra: Collection[bytes] = frozenset()
) -> None:
    """Every frame Core put on the wire is one of the 29 admitted bodies
    (or an applied viewport write the test passes in as extra), compared
    whole: a wrapped read, an unapplied write or a foreign body would
    show too."""
    sent = set()
    for raw in fake.wire_frames:
        assert raw[:4] == bytes([0xFE, 0xFE, _ADDR, _FROM_CONTROLLER]), raw.hex()
        assert raw[-1:] == b"\xfd", raw.hex()
        sent.add(raw[4:-1])
    assert sent, "the radio was never asked anything"
    allowed = _ALLOWED_SCOPE_BODIES | set(extra)
    assert sent <= allowed, [body.hex() for body in sent - allowed]


async def _enable_scope_collecting(clock: VirtualClock, radio: Ic9700SerialRadio):
    """Enable the panorama with VERIFY while collecting every frame."""
    seen = []
    radio.on_scope_data(seen.append)
    task = asyncio.create_task(radio.enable_scope(policy="verify", timeout=10.0))
    await clock.elapse_until(task.done, limit=15.0, description="enable scope")
    await task
    return seen


async def _disable_scope(clock: VirtualClock, radio: Ic9700SerialRadio) -> None:
    """Release the SDK demand; the radio's own flags are restored at once."""
    task = asyncio.create_task(radio.disable_scope())
    await clock.elapse_until(task.done, limit=15.0, description="disable scope")
    await task


@virtual_clock
@pytest.mark.timeout(60)
async def test_scope_enable_gives_a_whole_centre_frame(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(a) enable_scope() yields a whole frame: 475 points, the MAIN
    centre and span, and a signal on the tuned frequency at pixel 237
    (the bin centred on it) over the flat floor."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        fake.set_scope_signals(((_FREQ_MAIN, 100),))
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            seen = await _enable_scope_collecting(clock, radio)
            await clock.elapse(1.5)
            assert seen, "no scope frame arrived"
            frame = seen[0]
            assert frame.receiver == 0
            assert frame.mode == 0
            assert frame.out_of_range is False
            assert len(frame.pixels) == _SCOPE_BINS
            assert (frame.start_freq_hz, frame.end_freq_hz) == (14_071_500, 14_076_500)
            # (14 074 000 - 14 071 500) * 475 / 5 000 = 237.5: bin 237.
            assert frame.pixels[237] == 100
            assert frame.pixels[0] == _SCOPE_FLOOR
            assert frame.pixels[474] == _SCOPE_FLOOR
            assert await _read(clock, radio.get_scope_mode()) == 0

            _assert_only_scope_bodies(fake)
            await _assert_ptt_key_release(clock, radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_operator_tuning_moves_the_centre(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(b) MAIN's tuned frequency moves the sweep centre under the stream."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            seen = await _enable_scope_collecting(clock, radio)
            await clock.elapse(1.0)
            assert seen, "no scope frame arrived"
            assert seen[0].start_freq_hz == 14_071_500
            fake.frequency_hz = _FREQ_2M
            await clock.elapse(1.0)
            assert len(seen) > 1, "the stream stopped at the tuning"
            assert (seen[-1].start_freq_hz, seen[-1].end_freq_hz) == (
                145_497_500,
                145_502_500,
            )

            _assert_only_scope_bodies(fake)
            await _assert_ptt_key_release(clock, radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_panel_span_change_arrives(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(c) An operator span change on the panel arrives in the frames,
    and the 27 15 read answers the new half-width."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            seen = await _enable_scope_collecting(clock, radio)
            await clock.elapse(1.0)
            assert seen, "no scope frame arrived"
            assert seen[-1].end_freq_hz - seen[-1].start_freq_hz == 5_000
            fake.set_scope_span_hz(0, 5_000)
            await clock.elapse(1.0)
            assert seen[-1].end_freq_hz - seen[-1].start_freq_hz == 10_000
            assert (seen[-1].start_freq_hz, seen[-1].end_freq_hz) == (
                14_069_000,
                14_079_000,
            )
            assert await _read(clock, radio.get_scope_span()) == 1

            _assert_only_scope_bodies(fake)
            await _assert_ptt_key_release(clock, radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_fixed_window_does_not_follow_the_dial(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(c2) FIX on the panel: the frame carries the panel's two edges, also
    after the dial moved; a signal just below the window is not drawn."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        fake.set_scope_mode(0, 1, window_hz=(14_000_000, 14_100_000))
        fake.set_scope_signals(((13_999_999, 150), (14_050_000, 100)))
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            seen = await _enable_scope_collecting(clock, radio)
            fake.frequency_hz = _FREQ_MAIN + 1_000
            marked = len(seen)
            await clock.elapse(1.5)
            assert len(seen) > marked
            for frame in (seen[0], seen[-1]):
                assert frame.mode == 1
                assert (frame.start_freq_hz, frame.end_freq_hz) == (
                    14_000_000,
                    14_100_000,
                )
                assert frame.pixels[0] == _SCOPE_FLOOR
                assert frame.pixels[237] == 100

            _assert_only_scope_bodies(fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_sub_shown_scope_is_never_labelled_main(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(d) The radio shows SUB's scope (27 12 = 01): every frame is
    labelled SUB, none MAIN, centred on SUB's dial."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        fake.sub_frequency_hz = _FREQ_SUB
        fake.set_scope_shown_receiver(1)
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            assert await _read(clock, radio.get_scope_receiver()) == 1
            seen = await _enable_scope_collecting(clock, radio)
            await clock.elapse(1.5)
            assert seen, "no scope frame arrived"
            assert all(frame.receiver == 1 for frame in seen)
            assert not any(frame.receiver == 0 for frame in seen)
            assert (seen[-1].start_freq_hz, seen[-1].end_freq_hz) == (
                7_071_500,
                7_076_500,
            )

            _assert_only_scope_bodies(fake)
            await _assert_ptt_key_release(clock, radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_cut_middle_part_drops_only_that_sweep(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(e) A sweep cut in the middle is dropped when the next live part 1
    arrives; the following whole sweep completes. The cut sweep below is
    hand-written: centre 145.5 MHz, 2500 Hz span, pixels of 0x14."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            seen = await _enable_scope_collecting(clock, radio)
            await clock.elapse(1.0)
            assert seen, "no scope frame arrived"
            marked = len(seen)
            # Part 1 names 145.5 MHz: 00 00 50 45 01 is bcd(145500000)
            # little-endian, 00 25 00 00 00 is bcd(2500), then no OOR.
            fake.emit(_literal("FEFEE0BA2700000111000000504501002500000000FD"))
            for seq in ("02", "03", "04", "05"):
                fake.emit(_literal(f"FEFEE0BA270000{seq}11" + "14" * 50 + "FD"))
            await clock.elapse(1.5)
            fresh = seen[marked:]
            assert fresh, "no whole sweep completed after the cut one"
            assert all(frame.start_freq_hz == 14_071_500 for frame in fresh)
            assert not any(frame.start_freq_hz == 145_497_500 for frame in seen)

            _assert_only_scope_bodies(fake)
            await _assert_ptt_key_release(clock, radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_out_of_range_frame_does_no_harm(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(f) A flagged sweep carries no points and breaks nothing: reads
    go on, and the next unflagged sweep is whole again."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            seen = await _enable_scope_collecting(clock, radio)
            await clock.elapse(1.0)
            assert seen and not seen[-1].out_of_range
            fake.set_scope_out_of_range(True)
            await clock.elapse(1.0)
            assert seen[-1].out_of_range is True
            assert seen[-1].pixels == b""
            assert await _read(clock, radio.get_freq()) == _FREQ_MAIN
            fake.set_scope_out_of_range(False)
            await clock.elapse(1.0)
            assert seen[-1].out_of_range is False
            assert len(seen[-1].pixels) == _SCOPE_BINS

            _assert_only_scope_bodies(fake)
            await _assert_ptt_key_release(clock, radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_disable_restores_panel_and_output(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(g) disable_scope() restores what the radio had:
    off before stays off (written back), on before is left on."""
    with _virtual_backend_time(monkeypatch, clock):
        # Off before: the panel starts off, the wave output starts off.
        fake = _profile_fake()
        fake.set_scope_panel(False)
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            await _enable_scope_collecting(clock, radio)
            await _disable_scope(clock, radio)
            assert await _read(clock, radio.get_scope_session_state()) == (
                False,
                False,
            )
            bodies = {raw[4:-1] for raw in fake.wire_frames}
            assert bytes.fromhex("271000") in bodies
            assert bytes.fromhex("271100") in bodies
        finally:
            await radio.disconnect()
        # On before: both start on, so the restore writes nothing back.
        fake = _profile_fake()
        fake.set_scope_panel(True)
        fake.set_scope_output(True)
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            await _enable_scope_collecting(clock, radio)
            await _disable_scope(clock, radio)
            assert await _read(clock, radio.get_scope_session_state()) == (
                True,
                True,
            )
            bodies = {raw[4:-1] for raw in fake.wire_frames}
            assert bytes.fromhex("271000") not in bodies
            assert bytes.fromhex("271100") not in bodies

            _assert_only_scope_bodies(fake)
            await _assert_ptt_key_release(clock, radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_span_write_applies_and_stream_goes_on(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(h) An applied span write goes out once (27 15 with the receiver
    byte and the span), the panorama goes on narrower and the session
    settles. Preset 3 is 25 000 Hz: 00 50 02 00 00 is its
    little-endian BCD."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            seen = await _enable_scope_collecting(clock, radio)
            await clock.elapse(1.0)
            marked = len(seen)
            await _read(clock, radio.set_scope_span(3))
            # One attempt only, and the write body left: 27 15 with the
            # 00 receiver byte plus the span bytes.
            attempts = [
                raw[4:-1]
                for raw in fake.wire_frames
                if raw[4:-1].startswith(bytes.fromhex("271500")) and len(raw[4:-1]) > 3
            ]
            assert attempts == [bytes.fromhex("2715000050020000")]
            assert await _read(clock, radio.get_scope_span()) == 3
            await clock.elapse(1.0)
            assert len(seen) > marked, "the stream stopped at the write"
            assert (seen[-1].start_freq_hz, seen[-1].end_freq_hz) == (
                _FREQ_MAIN - 25_000,
                _FREQ_MAIN + 25_000,
            )
            assert radio.scope_session().span_settled(0)
            await _disable_scope(clock, radio)

            _assert_only_scope_bodies(fake, extra={bytes.fromhex("2715000050020000")})
            await _assert_ptt_key_release(clock, radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_scope_wire_stays_inside_the_allowed_list(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(i) A full panorama run — enable, reads, disable — sends only
    admitted whole bodies; key and unkey then go out as the two PTT
    frames and the fake ends unkeyed."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            seen = await _enable_scope_collecting(clock, radio)
            await clock.elapse(1.0)
            assert seen, "no scope frame arrived"
            assert await _read(clock, radio.get_freq()) == _FREQ_MAIN
            assert await _read(clock, radio.get_mode()) == ("USB", 1)
            assert await _read(clock, radio.get_s_meter()) == 120
            await _disable_scope(clock, radio)

            _assert_only_scope_bodies(fake)
            await _assert_ptt_key_release(clock, radio, fake)
        finally:
            await radio.disconnect()


@virtual_clock
@pytest.mark.timeout(60)
async def test_reads_go_on_while_the_panorama_streams(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(j) Frequency, mode and S-meter reads go on while the panorama
    streams, and the stream keeps flowing past them."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        radio = _radio_for(fake)
        try:
            await _connect(clock, radio)
            seen = await _enable_scope_collecting(clock, radio)
            await clock.elapse(1.0)
            marked = len(seen)
            assert marked > 0, "no scope frame arrived"
            assert await _read(clock, radio.get_freq()) == _FREQ_MAIN
            assert await _read(clock, radio.get_mode()) == ("USB", 1)
            assert await _read(clock, radio.get_s_meter()) == 120
            await clock.elapse(1.0)
            assert len(seen) > marked, "the stream stopped at the reads"

            _assert_only_scope_bodies(fake)
            await _assert_ptt_key_release(clock, radio, fake)
        finally:
            await radio.disconnect()
