"""MOR-6728: a frequency write that puts back a previous value must wait.

Bench 2026-12-26 (Xiegu G7250 over LAN, USB read-back as witness): a
write that puts back the value the VFO held before the previous write,
sent shortly after it, is acknowledged (FB) and not applied — the radio
stays on the first value. 0-300 ms pause: lost 10/10; 500 ms: 1/10;
1000 ms: 0/10. The LAN read-back (03, 25 00) usually answers the
REQUESTED value while the radio is still on the first one, so rigctld
answers RPRT 0 and the app shows a frequency the radio does not have.

The fix is one shared mechanism in the CI-V frequency write path (not a
G7250 branch): before writing a value this VFO held and moved away from
less than the profile's put-back settle time ago, wait until the time has
passed. The fact lives in the profile per transport (only the G7250
declares it, LAN only, 1.2 s); every other profile and link waits
nowhere. While held, the write holds no lock and parks no queue entry:
PTT release and every other command proceed, a newer frequency replaces
the held one at once, and nothing is published as reached before the
radio has taken it. A write superseded while held, or a put-back due
while our own transmission is keyed (its hold would park the release),
is dropped instead — reported explicitly, never published as current.
"""

from __future__ import annotations

import asyncio
import textwrap
from collections.abc import Coroutine
from pathlib import Path
from typing import Any, TypeVar

import pytest

from rigplane.commands import CONTROLLER_ADDR, parse_civ_frame
from rigplane.core.radio_transport import RadioTransport
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.types import CivFrame, bcd_decode, bcd_encode
from rigplane.profiles import get_radio_profile
from rigplane.profiles.rig_loader import RigLoadError, discover_rigs, load_rig
from rigplane.rigctld.contract import HamlibError, RigctldCommand, RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.runtime._poller_types import CommandQueue, PttOff, SetFreq
from rigplane.runtime.frequency_readback import (
    FrequencyPutbackGuard,
    FrequencyWriteDroppedError,
)
from rigplane.runtime.radio import CoreRadio
from rigplane.testing.timing import VirtualClock, virtual_clock
from rigplane.web.radio_poller import RadioPoller
from rigplane_testkit.leaked_radio_guard import fake_connected

from rigplane.backends.config import LanBackendConfig
from rigplane.backends.factory import create_radio
from rigplane.radio import IcomRadio
from rigplane.testing.timing import _real_poll_delay
from rigplane_testkit.icom import MockIcomRadio

_RIGS = Path(__file__).resolve().parents[1] / "rigs"
_INITIAL_A = 14_000_000
_INITIAL_B = 7_100_000

T = TypeVar("T")


# ── Reported-vs-real link fake (the bench shape) ──────────────────────


class _PutbackLossLink:
    """Reported-vs-real frequency fake of the MOR-6728 bench shape.

    Writes report at once (reads answer the last written value) but move
    the real register only after ``apply_delay_s``; a write equal to the
    real register schedules nothing, so an earlier pending apply still
    lands and a quick put-back is dropped — exactly the G7250-LAN bench.
    With ``apply_delay_s=0`` the apply lands on the next clock touch, so
    the fake behaves like a link that takes every write at once.
    """

    def __init__(self, clock: VirtualClock, apply_delay_s: float) -> None:
        self.clock = clock
        self.apply_delay_s = apply_delay_s
        self.selected = 0
        self.reported = [_INITIAL_A, _INITIAL_B]
        self.real = [_INITIAL_A, _INITIAL_B]
        self.writes: list[tuple[int, int]] = []
        self.reads: list[tuple[int, int]] = []
        self.pending: list[tuple[float, int, int]] = []
        self.ptt_frames: list[bytes] = []

    def _settle(self) -> None:
        now = self.clock.now
        landed = [item for item in self.pending if item[0] <= now]
        self.pending = [item for item in self.pending if item[0] > now]
        for _, slot, hz in sorted(landed):
            self.real[slot] = hz

    def write(self, slot: int, hz: int) -> None:
        self.writes.append((slot, hz))
        self.reported[slot] = hz
        self._settle()
        if hz != self.real[slot]:
            self.pending.append((self.clock.now + self.apply_delay_s, slot, hz))

    def read(self, slot: int) -> int:
        self._settle()
        observed = self.reported[slot]
        self.reads.append((slot, observed))
        return observed


def _exchange_for(
    fake: _PutbackLossLink,
) -> Any:
    async def exchange(frame: bytes, **_: object) -> CivFrame:
        sent = parse_civ_frame(frame)
        addr = sent.to_addr
        match sent.command:
            case 0x03:
                return CivFrame(
                    CONTROLLER_ADDR,
                    addr,
                    0x03,
                    data=bcd_encode(fake.read(fake.selected)),
                )
            case 0x05:
                fake.write(fake.selected, bcd_decode(sent.data))
            case 0x07:
                fake.selected = sent.data[0]
            case 0x1C:
                fake.ptt_frames.append(bytes(sent.data))
            case 0x25:
                slot = sent.data[0]
                if len(sent.data) == 1:
                    return CivFrame(
                        CONTROLLER_ADDR,
                        addr,
                        0x25,
                        data=bytes([slot]) + bcd_encode(fake.read(slot)),
                    )
                fake.write(slot, bcd_decode(sent.data[1:]))
            case _:
                raise AssertionError(f"unexpected CI-V command {sent}")
        return CivFrame(CONTROLLER_ADDR, addr, 0xFB)

    return exchange


def _civ_radio(
    rig: str, fake: _PutbackLossLink, monkeypatch: pytest.MonkeyPatch
) -> CoreRadio:
    profile = load_rig(_RIGS / f"{rig}.toml").to_profile()
    radio = CoreRadio("127.0.0.1", profile=profile)
    monkeypatch.setattr(radio, "_check_connected", lambda: None)
    monkeypatch.setattr(radio, "_send_civ_raw", _exchange_for(fake))
    return radio


class _SerialCoreRadio(CoreRadio):
    """CoreRadio reporting a serial control transport (test only)."""

    @property
    def backend_id(self) -> str:  # type: ignore[override]
        return "icom_serial"


def _serial_civ_radio(
    rig: str, fake: _PutbackLossLink, monkeypatch: pytest.MonkeyPatch
) -> CoreRadio:
    profile = load_rig(_RIGS / f"{rig}.toml").to_profile()
    radio = _SerialCoreRadio("127.0.0.1", profile=profile)
    monkeypatch.setattr(radio, "_check_connected", lambda: None)
    monkeypatch.setattr(radio, "_send_civ_raw", _exchange_for(fake))
    return radio


async def _g7250_with_vfo_a(
    fake: _PutbackLossLink, monkeypatch: pytest.MonkeyPatch
) -> CoreRadio:
    radio = _civ_radio("g7250", fake, monkeypatch)
    await radio.set_vfo_slot("A")
    return radio


def _slot_a_leaf() -> FieldPath:
    return FieldPath.vfo_slot("0", "A", "freq_mode", "freq_hz")


def _store_freq_hz(radio: CoreRadio, path: FieldPath) -> int | None:
    try:
        value = radio._state_store.snapshot().field(path).value  # noqa: SLF001
    except KeyError:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _set_freq_cmd(freq_hz: int) -> RigctldCommand:
    return RigctldCommand(
        short_cmd="F",
        long_cmd="set_freq",
        args=(str(freq_hz),),
        is_set=True,
        vfo_arg=None,
    )


def _set_ptt_cmd(on: bool) -> RigctldCommand:
    return RigctldCommand(
        short_cmd="T",
        long_cmd="set_ptt",
        args=("1" if on else "0",),
        is_set=True,
        vfo_arg=None,
    )


# ── Profile data ──────────────────────────────────────────────────────


class TestPutbackSettleProfileData:
    def test_g7250_declares_lan_only_1_2_s(self) -> None:
        profile = get_radio_profile("G7250")
        assert (
            profile.vfo_putback_settle_for_transport(RadioTransport.LAN) == 1.2
        )
        assert profile.vfo_putback_settle_for_transport(RadioTransport.SERIAL) is None
        assert profile.vfo_putback_settle_for_transport(RadioTransport.REMOTE) is None
        assert profile.vfo_putback_settle_for_transport(RadioTransport.UNKNOWN) is None

    def test_only_the_g7250_declares_a_settle_time(self) -> None:
        for model, rig in sorted(discover_rigs(_RIGS).items()):
            fact = rig.vfo_putback_settle_by_transport
            if model == "G7250":
                assert fact.lan == 1.2
                assert fact.serial is None
            else:
                assert fact.serial is None, model
                assert fact.lan is None, model

    def test_ic705_and_ic7300_links_never_wait(self) -> None:
        for model in ("IC-705", "IC-7300"):
            profile = get_radio_profile(model)
            for transport in RadioTransport:
                assert (
                    profile.vfo_putback_settle_for_transport(transport) is None
                ), (model, transport)


# ── Loader validation ─────────────────────────────────────────────────

_MINIMAL_TOML = """\
[radio]
id = "icom_ic7300"
model = "IC-7300"
civ_addr = 0x94
receiver_count = 1
has_lan = true
has_wifi = false

[spectrum]
seq_max = 11
amp_max = 160
data_len_max = 475

[capabilities]
features = ["audio", "scope", "meters", "tx"]

[modes]
list = ["USB", "LSB", "CW"]

[filters]
list = ["FIL1", "FIL2"]

[vfo]
scheme = "ab"

[[freq_ranges.ranges]]
label = "HF"
start_hz = 30000
end_hz = 60000000

[commands]
get_freq = [0x03]
set_freq = [0x05]

[commands.overrides]
"""


def _write_rig(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "test.toml"
    path.write_text(textwrap.dedent(content))
    return path


def _with_settle_override(toml_text: str, line: str) -> str:
    return toml_text.replace('[vfo]\nscheme = "ab"', f'[vfo]\nscheme = "ab"\n{line}')


class TestPutbackSettleLoader:
    def test_lan_override_parses(self, tmp_path: Path) -> None:
        rig = load_rig(
            _write_rig(
                tmp_path,
                _with_settle_override(
                    _MINIMAL_TOML,
                    "putback_settle_seconds_by_transport = { lan = 1.2 }",
                ),
            )
        )
        profile = rig.to_profile()
        assert (
            profile.vfo_putback_settle_for_transport(RadioTransport.LAN) == 1.2
        )
        assert (
            profile.vfo_putback_settle_for_transport(RadioTransport.SERIAL)
            is None
        )

    def test_absent_table_means_no_waiting(self, tmp_path: Path) -> None:
        profile = load_rig(_write_rig(tmp_path, _MINIMAL_TOML)).to_profile()
        for transport in RadioTransport:
            assert profile.vfo_putback_settle_for_transport(transport) is None

    def test_unknown_transport_key_is_a_load_error(self, tmp_path: Path) -> None:
        with pytest.raises(RigLoadError, match="putback_settle_seconds_by_transport"):
            load_rig(
                _write_rig(
                    tmp_path,
                    _with_settle_override(
                        _MINIMAL_TOML,
                        "putback_settle_seconds_by_transport = { wifi = 1.2 }",
                    ),
                )
            )

    def test_non_table_is_a_load_error(self, tmp_path: Path) -> None:
        with pytest.raises(RigLoadError, match="putback_settle_seconds_by_transport"):
            load_rig(
                _write_rig(
                    tmp_path,
                    _with_settle_override(
                        _MINIMAL_TOML,
                        "putback_settle_seconds_by_transport = 1.2",
                    ),
                )
            )

    def test_non_positive_value_is_a_load_error(self, tmp_path: Path) -> None:
        for bad in ("0", "-1.2", '"soon"'):
            with pytest.raises(
                RigLoadError, match="putback_settle_seconds_by_transport"
            ):
                load_rig(
                    _write_rig(
                        tmp_path,
                        _with_settle_override(
                            _MINIMAL_TOML,
                            f"putback_settle_seconds_by_transport = {{ lan = {bad} }}",
                        ),
                    )
                )

    def test_lan_override_requires_has_lan(self, tmp_path: Path) -> None:
        with pytest.raises(RigLoadError, match="has_lan"):
            load_rig(
                _write_rig(
                    tmp_path,
                    _with_settle_override(
                        _MINIMAL_TOML.replace("has_lan = true", "has_lan = false"),
                        "putback_settle_seconds_by_transport = { lan = 1.2 }",
                    ),
                )
            )


# ── Guard unit tests ──────────────────────────────────────────────────

# The guard has two phases: the hold judges (and waits) without changing
# history, and note_sent records the departure stamped with send time. A
# request-time stamp would judge the chain case against when a write was
# ASKED, not when it went out (MOR-6728 item 1).


@virtual_clock
async def test_guard_holds_a_putback_until_the_deadline(
    clock: VirtualClock,
) -> None:
    guard = FrequencyPutbackGuard()
    assert await guard.hold_for_putback("v", 155, delay_s=1.2, observed_hz=100)
    guard.note_sent("v", 155)
    assert guard.would_hold("v", 100, observed_hz=None)
    held = asyncio.create_task(
        guard.hold_for_putback("v", 100, delay_s=1.2, observed_hz=None)
    )
    await clock.elapse(0)
    assert not held.done()
    await clock.elapse(1.2)
    assert await held is True
    assert clock.now == pytest.approx(1.2)


@virtual_clock
async def test_guard_one_way_tuning_never_waits(
    clock: VirtualClock,
) -> None:
    guard = FrequencyPutbackGuard()
    for hz in (100, 200, 300, 400):
        assert await guard.hold_for_putback(
            "v", hz, delay_s=1.2, observed_hz=100 if hz == 100 else None
        )
        guard.note_sent("v", hz)
    assert clock.now == pytest.approx(0.0)


@virtual_clock
async def test_guard_same_value_rewrite_never_waits(
    clock: VirtualClock,
) -> None:
    guard = FrequencyPutbackGuard()
    assert await guard.hold_for_putback("v", 100, delay_s=1.2, observed_hz=100)
    guard.note_sent("v", 100)
    assert not guard.would_hold("v", 100, observed_hz=None)
    assert await guard.hold_for_putback("v", 100, delay_s=1.2, observed_hz=None)
    assert clock.now == pytest.approx(0.0)


@virtual_clock
async def test_guard_chain_case_puts_back_the_first_value(
    clock: VirtualClock,
) -> None:
    guard = FrequencyPutbackGuard()
    assert await guard.hold_for_putback("v", 200, delay_s=1.2, observed_hz=100)
    guard.note_sent("v", 200)
    assert await guard.hold_for_putback("v", 300, delay_s=1.2, observed_hz=None)
    guard.note_sent("v", 300)
    held = asyncio.create_task(
        guard.hold_for_putback("v", 100, delay_s=1.2, observed_hz=None)
    )
    await clock.elapse(0)
    assert not held.done()
    await clock.elapse(1.2)
    assert await held is True


@virtual_clock
async def test_guard_newer_frequency_replaces_the_held_one(
    clock: VirtualClock,
) -> None:
    guard = FrequencyPutbackGuard()
    assert await guard.hold_for_putback("v", 200, delay_s=1.2, observed_hz=100)
    guard.note_sent("v", 200)
    held = asyncio.create_task(
        guard.hold_for_putback("v", 100, delay_s=1.2, observed_hz=None)
    )
    await clock.elapse(0)
    assert not held.done()
    assert await guard.hold_for_putback("v", 300, delay_s=1.2, observed_hz=None)
    await clock.elapse(1.2)
    assert await held is False


@virtual_clock
async def test_guard_no_fact_means_no_tracking(
    clock: VirtualClock,
) -> None:
    guard = FrequencyPutbackGuard()
    assert await guard.hold_for_putback("v", 200, delay_s=None, observed_hz=100)
    # A later put-back still goes out at once: nothing was remembered.
    assert not guard.would_hold("v", 100, observed_hz=None)
    assert await guard.hold_for_putback("v", 100, delay_s=None, observed_hz=None)
    assert clock.now == pytest.approx(0.0)


@virtual_clock
async def test_guard_first_write_uses_the_observed_value(
    clock: VirtualClock,
) -> None:
    guard = FrequencyPutbackGuard()
    guard.note_observed("v", 100)
    assert await guard.hold_for_putback("v", 155, delay_s=1.2, observed_hz=None)
    guard.note_sent("v", 155)
    held = asyncio.create_task(
        guard.hold_for_putback("v", 100, delay_s=1.2, observed_hz=None)
    )
    await clock.elapse(0)
    assert not held.done()
    await clock.elapse(1.2)
    assert await held is True


@virtual_clock
async def test_guard_departure_stamped_when_sent_not_when_asked(
    clock: VirtualClock,
) -> None:
    """Item 1 at guard level: the hold judges against send time.

    The put-back is requested at t=0 but only sent at t=1.0; the return
    must wait until t=2.2, not t=1.2. A request-time stamp would release
    the write a full second early — onto a radio still settling.
    """
    guard = FrequencyPutbackGuard()
    assert await guard.hold_for_putback("v", 200, delay_s=1.2, observed_hz=100)
    await clock.elapse(1.0)
    guard.note_sent("v", 200)
    held = asyncio.create_task(
        guard.hold_for_putback("v", 100, delay_s=1.2, observed_hz=None)
    )
    await clock.elapse(0)
    assert not held.done()
    await clock.elapse(0.9)
    assert not held.done()
    await clock.elapse(0.3)
    assert await held is True
    assert clock.now == pytest.approx(2.2)


@virtual_clock
async def test_guard_dropped_write_changes_nothing(
    clock: VirtualClock,
) -> None:
    """A superseded hold leaves no fresh departure behind.

    B goes out at t=0; the held put-back to A is replaced by a newer B
    at t=0.5 and reports dropped. Judging A again afterwards still sees
    the original t=0 departure (long past), not a fresh stamp from the
    request or the drop.
    """
    guard = FrequencyPutbackGuard()
    assert await guard.hold_for_putback("v", 200, delay_s=1.2, observed_hz=100)
    guard.note_sent("v", 200)
    held = asyncio.create_task(
        guard.hold_for_putback("v", 100, delay_s=1.2, observed_hz=None)
    )
    await clock.elapse(0)
    assert not held.done()
    await clock.elapse(0.5)
    assert await guard.hold_for_putback("v", 200, delay_s=1.2, observed_hz=None)
    guard.note_sent("v", 200)
    await clock.elapse(1.2)
    assert await held is False
    # The dropped A stamped nothing: its deadline (t=1.2) is long past.
    assert not guard.would_hold("v", 100, observed_hz=None)
    assert await guard.hold_for_putback("v", 100, delay_s=1.2, observed_hz=None)
    assert clock.now == pytest.approx(1.7)


# ── Radio-level behavior on the real CI-V write path ─────────────────


@virtual_clock
async def test_putback_is_held_then_applied_on_g7250_lan(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RED test: F f+55 then F f must end on f, not on f+55.

    Without the fix the put-back goes out at once, the radio (still on
    f) drops it as a no-op, the pending f+55 still applies, and the
    simulator's REAL frequency stays f+55 while reads answer f.
    """
    fake = _PutbackLossLink(clock, apply_delay_s=0.4)
    radio = await _g7250_with_vfo_a(fake, monkeypatch)
    f = _INITIAL_A

    await radio.set_freq(f + 55)
    assert fake.reported[0] == f + 55
    await clock.elapse(0.5)
    assert fake.real[0] == f + 55

    put_back = asyncio.create_task(radio.set_freq(f))
    await clock.elapse(0)
    # Held: nothing new on the wire yet.
    assert not put_back.done()
    assert fake.writes == [(0, f + 55)]
    # Nothing answers the held value before the radio takes it: the wire
    # read still names the first value, and so does the state store.
    assert fake.read(0) == f + 55
    assert await radio.get_freq() == f + 55
    assert fake.real[0] == f + 55
    # And the web state still names the old value.
    assert _store_freq_hz(radio, _slot_a_leaf()) == f + 55

    await clock.elapse(1.2)
    await put_back
    assert fake.writes == [(0, f + 55), (0, f)]
    await clock.elapse(0.5)
    assert fake.real[0] == f


@virtual_clock
async def test_one_way_burst_on_g7250_lan_never_waits(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _PutbackLossLink(clock, apply_delay_s=0.4)
    radio = await _g7250_with_vfo_a(fake, monkeypatch)
    targets = (_INITIAL_A + 100, _INITIAL_A + 200, _INITIAL_A + 300)
    await asyncio.gather(*(radio.set_freq(hz) for hz in targets))
    assert fake.writes == [(0, hz) for hz in targets]
    assert clock.now == pytest.approx(0.0)
    await clock.elapse(0.5)
    assert fake.real[0] == targets[-1]


@virtual_clock
async def test_unkey_and_read_are_not_delayed_while_held(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _PutbackLossLink(clock, apply_delay_s=0.4)
    radio = await _g7250_with_vfo_a(fake, monkeypatch)
    f = _INITIAL_A

    await radio.set_freq(f + 55)
    put_back = asyncio.create_task(radio.set_freq(f))
    await clock.elapse(0)
    assert not put_back.done()

    unkey = asyncio.create_task(radio.set_ptt(False))
    read = asyncio.create_task(radio.get_freq())
    await clock.elapse(0)
    # Neither waited behind the held write: the unkey is on the wire and
    # the read answered while the put-back is still held.
    assert unkey.done()
    assert read.done()
    await unkey
    assert await read == f + 55
    # Exactly one unkey frame reached the wire while held.
    assert len(fake.ptt_frames) == 1
    assert not put_back.done()

    await clock.elapse(1.2)
    await put_back


@virtual_clock
async def test_newer_frequency_replaces_the_held_write_at_once(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _PutbackLossLink(clock, apply_delay_s=0.4)
    radio = await _g7250_with_vfo_a(fake, monkeypatch)
    f = _INITIAL_A

    await radio.set_freq(f + 55)
    put_back = asyncio.create_task(radio.set_freq(f))
    await clock.elapse(0)
    assert not put_back.done()

    # A newer, one-way frequency goes out immediately, judged by the same
    # rule; the held put-back reports its drop explicitly (MOR-6728 item 3)
    # and never reaches the wire.
    await radio.set_freq(f + 200)
    assert fake.writes == [(0, f + 55), (0, f + 200)]
    await clock.elapse(1.5)
    with pytest.raises(FrequencyWriteDroppedError, match="superseded"):
        await put_back
    assert fake.writes == [(0, f + 55), (0, f + 200)]
    await clock.elapse(0.5)
    assert fake.real[0] == f + 200


@virtual_clock
async def test_app_select_forgets_the_putback_history(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 2: a select from the app re-homes the selected VFO.

    B then C go out on slot A, so a put-back to B would hold — proven by
    the held task below. Selecting slot B forgets the history: the held
    write reports its drop instead of writing stale, and the same
    put-back afterwards goes out at once.
    """
    fake = _PutbackLossLink(clock, apply_delay_s=0.4)
    radio = await _g7250_with_vfo_a(fake, monkeypatch)
    f = _INITIAL_A

    await radio.set_freq(f + 55)
    await radio.set_freq(f + 200)
    put_back = asyncio.create_task(radio.set_freq(f + 55))
    await clock.elapse(0)
    assert not put_back.done()

    await radio.set_vfo_slot("B")
    await clock.elapse(1.2)
    with pytest.raises(FrequencyWriteDroppedError, match="superseded"):
        await put_back

    # The history is forgotten, not just the hold released: the same
    # value is no longer judged a put-back.
    before = list(fake.writes)
    await radio.set_freq(f + 55)
    assert clock.now == pytest.approx(1.2)
    assert fake.writes == before + [(1, f + 55)]


@virtual_clock
async def test_keyed_putback_write_drops_and_unkey_is_immediate(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 4 at radio level: keyed, put-back write, unkey.

    The put-back due while our own transmission is keyed is dropped
    instead of held (its hold would park the unkey behind it), and the
    unkey reaches the wire without the clock moving.
    """
    fake = _PutbackLossLink(clock, apply_delay_s=0.4)
    radio = await _g7250_with_vfo_a(fake, monkeypatch)
    f = _INITIAL_A

    await radio.set_freq(f + 55)
    await radio.set_ptt(True)
    with pytest.raises(FrequencyWriteDroppedError) as exc_info:
        await radio.set_freq(f)
    assert exc_info.value.reason == "transmitting"
    assert clock.now == pytest.approx(0.0)
    assert fake.writes == [(0, f + 55)]

    unkey = asyncio.create_task(radio.set_ptt(False))
    await clock.elapse(0)
    assert unkey.done()
    await unkey
    assert len(fake.ptt_frames) == 2
    assert clock.now == pytest.approx(0.0)

    # The lane is free and the history is intact: the tune goes out
    # after its settle time and the radio takes it.
    await clock.elapse(1.2)
    await radio.set_freq(f)
    assert fake.writes == [(0, f + 55), (0, f)]
    await clock.elapse(0.5)
    assert fake.real[0] == f


@virtual_clock
async def test_rigctld_f_answer_time_stays_under_the_wsjtx_budget(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 5: waiting inside F keeps the whole answer clearly under 2 s.

    WSJT-X gives up after about 2 s on some calls, and the rigctld command
    timeout is 2.0 s — so the held put-back (1.2 s) plus the write must
    stay well under that on a normal link. ``_cmd_set_freq`` is what the
    ``F`` command executes (handler.py); its overhead past ``set_freq``
    is parsing and lifecycle bookkeeping, milliseconds on a LAN link.
    """
    fake = _PutbackLossLink(clock, apply_delay_s=0.05)
    radio = await _g7250_with_vfo_a(fake, monkeypatch)
    fake_connected(radio)
    handler = RigctldHandler(radio, RigctldConfig())
    f = _INITIAL_A

    response = await handler.execute(_set_freq_cmd(f + 55))
    assert response.error == HamlibError.OK

    started = clock.now
    response = await handler.execute(_set_freq_cmd(f))
    elapsed = clock.now - started
    assert response.error == HamlibError.OK
    assert elapsed >= 1.0
    assert elapsed < 2.0
    await clock.elapse(0.5)
    assert fake.real[0] == f


# ── Links without the fact never wait ───────────────────────────────


@virtual_clock
async def test_g7250_serial_putback_goes_out_at_once(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G7250 over USB serial declares no settle time: no waiting.

    Over serial the same 0x25 selectors address the selected/unselected
    VFO, so the MAIN write takes the plain 0x05 path here.
    """
    fake = _PutbackLossLink(clock, apply_delay_s=0.0)
    radio = _serial_civ_radio("g7250", fake, monkeypatch)
    await radio.set_vfo_slot("A")
    f = _INITIAL_A

    await radio.set_freq(f + 55)
    put_back = asyncio.create_task(radio.set_freq(f))
    await clock.elapse(0)
    await put_back
    assert fake.writes == [(0, f + 55), (0, f)]
    assert clock.now == pytest.approx(0.0)
    await clock.elapse(0.1)
    assert fake.real[0] == f


@pytest.mark.parametrize("rig", ["ic705", "ic7300"])
@virtual_clock
async def test_profiles_without_the_fact_never_wait(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, rig: str
) -> None:
    fake = _PutbackLossLink(clock, apply_delay_s=0.0)
    radio = _civ_radio(rig, fake, monkeypatch)
    f = _INITIAL_A

    await radio.set_freq(f + 55)
    put_back = asyncio.create_task(radio.set_freq(f))
    await clock.elapse(0)
    await put_back
    assert fake.writes == [(0, f + 55), (0, f)]
    assert clock.now == pytest.approx(0.0)
    await clock.elapse(0.1)
    assert fake.real[0] == f


@virtual_clock
async def test_rigctld_keyed_putback_write_drops_and_unkey_is_immediate(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 4 on the rigctld seat: keyed, put-back write, unkey.

    The same connection keys (unmanaged legacy path), issues the
    put-back, and unkeys: the put-back answers RPRT 0 without reaching
    the wire, and the unkey is not delayed behind any hold.
    """
    fake = _PutbackLossLink(clock, apply_delay_s=0.4)
    radio = await _g7250_with_vfo_a(fake, monkeypatch)
    fake_connected(radio)
    handler = RigctldHandler(radio, RigctldConfig())
    f = _INITIAL_A

    response = await handler.execute(_set_freq_cmd(f + 55))
    assert response.error == HamlibError.OK
    keyed = await handler.execute(_set_ptt_cmd(True))
    assert keyed.error == HamlibError.OK
    dropped = await handler.execute(_set_freq_cmd(f))
    assert dropped.error == HamlibError.OK
    assert clock.now == pytest.approx(0.0)
    assert fake.writes == [(0, f + 55)]

    released = await handler.execute(_set_ptt_cmd(False))
    assert released.error == HamlibError.OK
    assert clock.now == pytest.approx(0.0)
    assert len(fake.ptt_frames) == 2


# ── Web set_freq path ───────────────────────────────────────────────


@virtual_clock
async def test_web_set_freq_path_holds_then_publishes(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The web poller's SetFreq rides the same radio.set_freq.

    Nothing is published to the state store before the radio has taken
    the value; the legacy mirror only moves after set_freq returns.
    """
    fake = _PutbackLossLink(clock, apply_delay_s=0.4)
    radio = await _g7250_with_vfo_a(fake, monkeypatch)
    queue: CommandQueue = CommandQueue()
    poller = RadioPoller(radio, queue)
    f = _INITIAL_A

    queue.put(SetFreq(f + 55))
    first = queue.take_entry()
    assert first is not None
    await poller._execute_queued_entry(first)
    await clock.elapse(0.5)
    assert _store_freq_hz(radio, _slot_a_leaf()) == f + 55

    queue.put(SetFreq(f))
    second = queue.take_entry()
    assert second is not None
    held = asyncio.create_task(poller._execute_queued_entry(second))
    await clock.elapse(0)
    assert not held.done()
    assert fake.writes == [(0, f + 55)]
    assert _store_freq_hz(radio, _slot_a_leaf()) == f + 55

    await clock.elapse(1.2)
    await held
    assert _store_freq_hz(radio, _slot_a_leaf()) == f
    await clock.elapse(0.5)
    assert fake.real[0] == f


@virtual_clock
async def test_web_keyed_putback_write_drops_and_unkey_is_immediate(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 4 on the web seat: keyed, put-back write, unkey.

    The queue entry for the put-back due while our own transmission is
    keyed completes with the explicit drop (the store keeps the radio's
    truth — nothing is published), and the PTT release entry after it
    executes without the clock moving.
    """
    fake = _PutbackLossLink(clock, apply_delay_s=0.4)
    radio = await _g7250_with_vfo_a(fake, monkeypatch)
    queue: CommandQueue = CommandQueue()
    poller = RadioPoller(radio, queue)
    f = _INITIAL_A

    queue.put(SetFreq(f + 55))
    first = queue.take_entry()
    assert first is not None
    await poller._execute_queued_entry(first)
    await radio.set_ptt(True)

    queue.put(SetFreq(f))
    second = queue.take_entry()
    assert second is not None
    with pytest.raises(FrequencyWriteDroppedError) as exc_info:
        await poller._execute_queued_entry(second)
    assert exc_info.value.reason == "transmitting"
    assert clock.now == pytest.approx(0.0)
    assert fake.writes == [(0, f + 55)]
    assert _store_freq_hz(radio, _slot_a_leaf()) == f + 55

    queue.put(PttOff())
    third = queue.take_entry()
    assert third is not None
    await poller._execute_queued_entry(third)
    assert clock.now == pytest.approx(0.0)
    assert len(fake.ptt_frames) == 2


# ── Red test on the LAN simulator ───────────────────────────────────


async def _bounded(
    clock: VirtualClock,
    step: str,
    coro: Coroutine[Any, Any, T],
    budget_s: float,
    granule_s: float = 0.1,
) -> T:
    """Drive ``clock`` until ``coro`` finishes or a virtual deadline passes.

    Copied from the MOR-4436 G7250 LAN journey: each clock step also
    costs its length in real time so real loopback I/O interleaves with
    timer progress. A missing reply fails fast instead of hanging on a
    frozen clock.
    """
    task = asyncio.create_task(coro)
    spent = 0.0
    try:
        while not task.done():
            if spent >= budget_s:
                break
            step_s = min(granule_s, budget_s - spent)
            await clock.elapse(step_s)
            await _real_poll_delay(step_s)
            spent += granule_s
        if task.done():
            return task.result()
    except BaseException:  # noqa: BLE001 — must free the orphaned step task
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        raise
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    raise AssertionError(f"{step} did not finish within {budget_s:g} virtual s")


async def _drive_until_done(
    clock: VirtualClock, task: asyncio.Task[Any], budget_s: float
) -> None:
    """Advance the clock with real-I/O pacing until ``task`` finishes."""
    spent = 0.0
    while not task.done():
        assert spent < budget_s, "held write never finished"
        await clock.elapse(0.1)
        await _real_poll_delay(0.1)
        spent += 0.1


@pytest.mark.timeout(120)
async def test_lan_simulator_putback_is_held_then_applied(
    virtual_clock: VirtualClock,
) -> None:
    """RED test on the LAN simulator: F f+55 then F f must end on f.

    The G7250 LAN stack (``create_radio`` + the real ``g7250.toml``
    profile, whose put-back settle time is 1.2 s) against
    ``MockIcomRadio`` with the MOR-6728 delayed-apply fault: the second
    write goes out only once the radio is past dropping it. Without the
    fix it goes out at once, the simulator (still on f) drops it as a
    no-op, the pending f+55 still applies, and the asserted REAL
    frequency stays f+55 while the read-back answers f.
    """
    clock = virtual_clock
    profile = get_radio_profile("G7250")
    assert profile.vfo_putback_settle_for_transport(RadioTransport.LAN) == 1.2
    sim = MockIcomRadio(
        radio_addr=0xA0,
        substream_discovery="ping",
        write_confirmation="echo",
        lan_civ_echo=False,
        ignored_civ_commands={(0x05, None)},
        freq_apply_delay_s=0.4,
    )
    sim.model_id = b"\xa0"  # recorded 19 00 answer (MOR-4436)
    radio: IcomRadio | None = None
    cleanup_error: BaseException | None = None
    try:
        await sim.start()
        radio = create_radio(
            LanBackendConfig(
                host="127.0.0.1",
                port=sim.control_port,
                username="testuser",
                password="testpass",
                model="G7250",
            )
        )
        assert isinstance(radio, IcomRadio)

        await _bounded(clock, "connect", radio.connect(), 60.0)
        assert radio.connected

        f = await _bounded(
            clock, "get_freq", radio.get_freq(bypass_cache=True), 30.0
        )
        await _bounded(clock, "set_freq +55", radio.set_freq(f + 55), 30.0)

        # Back-to-back, like WSJT-X (and the bench's 0-300 ms pauses):
        # the second write must go out only after the settle time, so the
        # first write is still unapplied when it is judged.
        put_back = asyncio.create_task(radio.set_freq(f))
        await clock.elapse(0.1)
        await _real_poll_delay(0.1)
        assert not put_back.done()
        read_back = await _bounded(
            clock, "get_freq during hold", radio.get_freq(bypass_cache=True), 10.0
        )
        # The held value is answered nowhere before the radio takes it.
        assert read_back != f
        assert not put_back.done()

        await _drive_until_done(clock, put_back, budget_s=5.0)
        await clock.elapse(0.5)
        await _real_poll_delay(0.1)
        # The REAL frequency — not the read-back, which answered f all
        # along — is what this asserts.
        assert sim.applied_frequency == f
        assert sim._frequency == f  # noqa: SLF001
    finally:
        if radio is not None:
            try:
                await _bounded(clock, "disconnect", radio.disconnect(), 10.0)
            except BaseException as exc:  # noqa: BLE001
                cleanup_error = exc
        await sim.stop()
    if cleanup_error is not None:
        raise cleanup_error


@pytest.mark.timeout(120)
async def test_lan_simulator_chain_putback_ends_on_the_latest(
    virtual_clock: VirtualClock,
) -> None:
    """Item-1 red test on the LAN simulator: A -> B -> A -> B ends on B.

    VFO on A=f; write B; 40 ms later write A, which must hold; the user
    writes B again. With request-time stamping the second B waits on a
    departure stamped when A was ASKED, follows A onto the wire ~20 ms
    later while the radio is still switching, and is dropped — the
    simulator's REAL frequency stays A. With send-time stamping the
    second B is judged against B's actual send, goes out at once,
    supersedes the held A (which reports its drop and never reaches the
    wire), and the real frequency ends on B.
    """
    clock = virtual_clock
    profile = get_radio_profile("G7250")
    assert profile.vfo_putback_settle_for_transport(RadioTransport.LAN) == 1.2
    sim = MockIcomRadio(
        radio_addr=0xA0,
        substream_discovery="ping",
        write_confirmation="echo",
        lan_civ_echo=False,
        ignored_civ_commands={(0x05, None)},
        freq_apply_delay_s=0.4,
    )
    sim.model_id = b"\xa0"  # recorded 19 00 answer (MOR-4436)
    radio: IcomRadio | None = None
    cleanup_error: BaseException | None = None
    try:
        await sim.start()
        radio = create_radio(
            LanBackendConfig(
                host="127.0.0.1",
                port=sim.control_port,
                username="testuser",
                password="testpass",
                model="G7250",
            )
        )
        assert isinstance(radio, IcomRadio)

        await _bounded(clock, "connect", radio.connect(), 60.0)
        assert radio.connected

        f = await _bounded(
            clock, "get_freq", radio.get_freq(bypass_cache=True), 30.0
        )
        await _bounded(clock, "set_freq +55", radio.set_freq(f + 55), 30.0)

        # VFO on A=f; write B (=f+55) is out; write A must hold.
        put_back = asyncio.create_task(radio.set_freq(f))
        await clock.elapse(0.1)
        await _real_poll_delay(0.1)
        assert not put_back.done()

        # The rebump: judged against B's actual send, not A's request —
        # it goes out at once and supersedes the held A.
        await radio.set_freq(f + 55)
        # Let the superseded hold wake past its deadline and report.
        await clock.elapse(1.5)
        await _real_poll_delay(0.1)
        with pytest.raises(FrequencyWriteDroppedError) as exc_info:
            await put_back
        assert exc_info.value.reason == "superseded"

        await clock.elapse(0.5)
        await _real_poll_delay(0.1)
        # The REAL frequency is what this asserts.
        assert sim.applied_frequency == f + 55
        assert sim._frequency == f + 55  # noqa: SLF001
    finally:
        if radio is not None:
            try:
                await _bounded(clock, "disconnect", radio.disconnect(), 10.0)
            except BaseException as exc:  # noqa: BLE001
                cleanup_error = exc
        await sim.stop()
    if cleanup_error is not None:
        raise cleanup_error
