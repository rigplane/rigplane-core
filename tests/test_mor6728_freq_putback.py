"""MOR-6728: a frequency write that puts back a just-left value must wait.

Bench 2026-12-26 (Xiegu G7250 over LAN, USB read-back as witness): a write that
returns to the value the VFO held before the previous write, sent within about
0.5 s of it, is acknowledged, read back over LAN and not applied.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Coroutine
from dataclasses import replace
from pathlib import Path
from typing import Any, TypeVar

import pytest

from rigplane.backends.config import LanBackendConfig
from rigplane.backends.factory import create_radio
from rigplane.commands import CONTROLLER_ADDR, parse_civ_frame
from rigplane.core.radio_transport import RadioTransport
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.tx_observation import OBSERVED_PTT_PATH, ObservedPtt
from rigplane.core.types import CivFrame, bcd_decode, bcd_encode
from rigplane.profiles import VfoPutbackSettleByTransport, get_radio_profile
from rigplane.profiles.rig_loader import RigLoadError, discover_rigs, load_rig
from rigplane.rigctld.contract import HamlibError, RigctldCommand, RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.runtime._poller_types import CommandQueue, PttOff, SetFreq
from rigplane.runtime.frequency_readback import FrequencyWriteSupersededError
from rigplane.runtime.radio import CoreRadio
from rigplane.testing.timing import VirtualClock, _real_poll_delay, virtual_clock
from rigplane.web.radio_poller import RadioPoller
from rigplane_testkit.icom import MockIcomRadio
from rigplane_testkit.leaked_radio_guard import fake_connected

_RIGS = Path(__file__).resolve().parents[1] / "rigs"
_A = 14_000_000
_B = 7_100_000
_APPLY_S = 0.4
_SETTLE_S = 1.2

T = TypeVar("T")


class _Link:
    """In-process radio with the bench fault: reads answer the last written value
    at once, the real register follows later, and a write equal to the real value
    changes nothing."""

    def __init__(self) -> None:
        self.selected = 0
        self.reported = [_A, _B]
        self.real = [_A, _B]
        self.writes: list[int] = []
        self.ptt: list[bytes] = []

    def write(self, slot: int, hz: int) -> None:
        self.writes.append(hz)
        self.reported[slot] = hz
        if hz != self.real[slot]:
            asyncio.get_running_loop().call_later(
                _APPLY_S, self.real.__setitem__, slot, hz
            )

    async def exchange(self, frame: bytes, **_: object) -> CivFrame:
        sent = parse_civ_frame(frame)
        reply: bytes | None = None
        match sent.command:
            case 0x03:
                reply = bcd_encode(self.reported[self.selected])
            case 0x05:
                self.write(self.selected, bcd_decode(sent.data))
            case 0x07 if sent.data in (b"\x00", b"\x01"):
                self.selected = sent.data[0]
            case 0x1C if sent.data:
                self.ptt.append(bytes(sent.data))
            case 0x25 if len(sent.data) == 1:
                reply = sent.data + bcd_encode(self.reported[sent.data[0]])
            case 0x25:
                self.write(sent.data[0], bcd_decode(sent.data[1:]))
        return CivFrame(
            CONTROLLER_ADDR,
            sent.to_addr,
            sent.command if reply is not None else 0xFB,
            data=reply or b"",
        )


class _SerialCoreRadio(CoreRadio):
    @property
    def backend_id(self) -> str:
        return "icom_serial"


def _radio(
    monkeypatch: pytest.MonkeyPatch,
    link: _Link,
    rig: str = "g7250",
    *,
    cls: type[CoreRadio] = CoreRadio,
    settle_s: float | None = None,
) -> CoreRadio:
    profile = load_rig(_RIGS / f"{rig}.toml").to_profile()
    if settle_s is not None:
        profile = replace(
            profile,
            vfo_putback_settle_by_transport=VfoPutbackSettleByTransport(
                serial=settle_s, lan=settle_s
            ),
        )
    radio = cls("127.0.0.1", profile=profile)
    monkeypatch.setattr(radio, "_check_connected", lambda: None)
    monkeypatch.setattr(radio, "_send_civ_raw", link.exchange)
    return radio


def _rigctld(monkeypatch: pytest.MonkeyPatch, radio: CoreRadio) -> RigctldHandler:
    fake_connected(radio)
    monkeypatch.setattr(radio, "_civ_transport", object())  # ``radio.connected``
    return RigctldHandler(radio, RigctldConfig())


def _observe(radio: CoreRadio, path: FieldPath, value: object) -> None:
    frame = CivFrame(CONTROLLER_ADDR, 0xA0, 0xFB)
    radio._state_store.apply(
        replace(
            radio._civ_runtime._observation(path, value, frame=frame),
            provider_generation=radio._state_store.provider_generation,
        )
    )


async def _held(clock: VirtualClock, coro: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
    task = asyncio.create_task(coro)
    await clock.elapse(0)
    assert not task.done()
    return task


def _rigctld_f(hz: int) -> RigctldCommand:
    return RigctldCommand(
        short_cmd="F",
        long_cmd="set_freq",
        args=(str(hz),),
        is_set=True,
        vfo_arg=None,
    )


# ── Profile data ──────────────────────────────────────────────────────


def test_only_the_g7250_lan_link_declares_a_settle_time() -> None:
    declared = {
        (model, transport)
        for model, rig in discover_rigs(_RIGS).items()
        for transport in RadioTransport
        if rig.to_profile().vfo_putback_settle_for_transport(transport) is not None
    }
    assert declared == {("G7250", RadioTransport.LAN)}
    profile = get_radio_profile("G7250")
    assert profile.vfo_putback_settle_for_transport(RadioTransport.LAN) == _SETTLE_S


@pytest.mark.parametrize(
    "table", ["1.2", "{ wifi = 1.2 }", "{ lan = 0 }", '{ lan = "soon" }']
)
def test_a_bad_settle_table_is_a_load_error(tmp_path: Path, table: str) -> None:
    text = (_RIGS / "g7250.toml").read_text(encoding="utf-8")
    key = "putback_settle_seconds_by_transport = "
    assert f"{key}{{ lan = 1.2 }}" in text
    path = tmp_path / "g7250.toml"
    path.write_text(
        text.replace(f"{key}{{ lan = 1.2 }}", f"{key}{table}"), encoding="utf-8"
    )
    with pytest.raises(RigLoadError, match="putback_settle_seconds_by_transport"):
        load_rig(path)


# ── The defect, on the LAN simulator ──────────────────────────────────


async def _driven(clock: VirtualClock, coro: Coroutine[Any, Any, T]) -> T:
    """Drive the virtual clock, letting loopback I/O in, until ``coro`` ends."""
    task = asyncio.create_task(coro)
    for _ in range(600):
        if task.done():
            return task.result()
        await clock.elapse(0.1)
        await _real_poll_delay(0.1)
    task.cancel()
    raise AssertionError("the step did not finish within 60 virtual seconds")


@contextlib.asynccontextmanager
async def _g7250_lan(
    clock: VirtualClock, **sim_options: Any
) -> AsyncIterator[tuple[CoreRadio, MockIcomRadio]]:
    sim = MockIcomRadio(
        radio_addr=0xA0,
        substream_discovery="ping",
        write_confirmation="echo",
        lan_civ_echo=False,
        ignored_civ_commands={(0x05, None)},
        freq_apply_delay_s=_APPLY_S,
        **sim_options,
    )
    sim.model_id = b"\xa0"  # recorded 19 00 answer (MOR-4436)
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
    assert isinstance(radio, CoreRadio)
    try:
        await _driven(clock, radio.connect())
        yield radio, sim
    finally:
        await _driven(clock, radio.disconnect())
        await sim.stop()


@pytest.mark.timeout(120)
async def test_lan_simulator_f_plus_55_then_f_ends_on_f(
    virtual_clock: VirtualClock,
) -> None:
    clock = virtual_clock
    async with _g7250_lan(clock) as (radio, sim):
        f = await _driven(clock, radio.get_freq())
        await _driven(clock, radio.set_freq(f + 55))
        await _driven(clock, radio.set_freq(f))
        await clock.elapse(_APPLY_S + 0.1)
        # The real register: the read-back answers f even when the write is lost.
        assert sim.applied_frequency == f


@pytest.mark.timeout(120)
async def test_lan_simulator_selection_probe_restores_the_other_vfo(
    virtual_clock: VirtualClock,
) -> None:
    """A == B with B selected: the probe writes A, whose restore is a put-back."""
    clock = virtual_clock
    async with _g7250_lan(clock, vfo_ab=True, absolute_vfo_selectors=True) as (
        radio,
        sim,
    ):
        f = await _driven(clock, radio.get_freq())
        await _driven(clock, radio.set_vfo_slot("B"))
        sim.set_frequency(f)
        sim._unselected_frequency = sim._applied_unselected_frequency = f  # noqa: SLF001
        radio._absolute_vfo_slot = None  # noqa: SLF001  # as after a connect

        await _driven(clock, radio.set_freq(f + 55))
        await clock.elapse(_APPLY_S + 0.1)

        assert sim.applied_frequency == f + 55
        assert sim._applied_unselected_frequency == f  # noqa: SLF001


# ── The write path ────────────────────────────────────────────────────


@virtual_clock
async def test_rigctld_answers_only_after_a_held_write_is_sent(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = _Link()
    radio = _radio(monkeypatch, link)
    handler = _rigctld(monkeypatch, radio)
    assert (await handler.execute(_rigctld_f(_A + 55))).error == HamlibError.OK

    started = clock.now
    answer = await _held(clock, handler.execute(_rigctld_f(_A)))
    assert link.writes == [_A + 55]
    assert await radio.get_freq() == _A + 55

    await clock.elapse(_SETTLE_S)
    assert (await answer).error == HamlibError.OK
    # WSJT-X gives up after about 2 s.
    assert clock.now - started < 2.0
    await clock.elapse(_APPLY_S)
    assert link.real[0] == _A


@virtual_clock
async def test_rigctld_answers_a_probing_write_within_the_budget(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A == B with register 01 selected: one F includes the restore's wait."""
    link = _Link()
    link.selected = 1
    link.reported = [_A, _A]
    link.real = [_A, _A]
    handler = _rigctld(monkeypatch, _radio(monkeypatch, link))

    answer = await _held(clock, handler.execute(_rigctld_f(_A + 55)))
    await clock.elapse(1.9)  # WSJT-X gives up after about 2 s
    assert answer.done()
    assert (await answer).error == HamlibError.OK
    assert link.writes == [_A + 55, _A, _A + 55]
    assert link.real == [_A, _A + 55]


@virtual_clock
async def test_rigctld_held_write_replaced_by_another_writer_answers_ok(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = _Link()
    radio = _radio(monkeypatch, link)
    handler = _rigctld(monkeypatch, radio)
    await handler.execute(_rigctld_f(_A + 55))
    answer = await _held(clock, handler.execute(_rigctld_f(_A)))

    await radio.set_freq(_A + 200)
    await clock.elapse(0)
    assert answer.done()
    assert (await answer).error == HamlibError.OK
    assert link.writes == [_A + 55, _A + 200]


@pytest.mark.parametrize("newer", [_A + 55, _A + 200])
@virtual_clock
async def test_a_newer_frequency_replaces_the_held_one_at_once(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, newer: int
) -> None:
    """A -> B -> A (held) -> B ends on B: the second B leaves immediately."""
    link = _Link()
    radio = _radio(monkeypatch, link)
    await radio.set_freq(_A + 55)
    put_back = await _held(clock, radio.set_freq(_A))

    started = clock.now
    await radio.set_freq(newer)
    with pytest.raises(FrequencyWriteSupersededError):
        await put_back
    assert clock.now == started
    await clock.elapse(2 * _SETTLE_S)
    assert link.writes == [_A + 55, newer]
    assert link.real[0] == newer


@virtual_clock
async def test_one_way_tuning_never_waits(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = _Link()
    radio = _radio(monkeypatch, link)
    targets = [_A + 100, _A + 200, _A + 300]
    started = clock.now
    for hz in targets:
        await radio.set_freq(hz)
    assert clock.now - started < _SETTLE_S / 2  # only the read-back settle
    assert link.writes == targets


@pytest.mark.parametrize(
    ("rig", "cls"),
    [("ic705", CoreRadio), ("ic7300", CoreRadio), ("g7250", _SerialCoreRadio)],
)
@virtual_clock
async def test_links_without_the_fact_never_wait(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    rig: str,
    cls: type[CoreRadio],
) -> None:
    link = _Link()
    radio = _radio(monkeypatch, link, rig, cls=cls)
    started = clock.now
    for hz in (_A, _A + 55, _A):
        await radio.set_freq(hz)
    assert clock.now == started
    assert link.writes == [_A, _A + 55, _A]


@pytest.mark.parametrize("path", ["set_freq", "selected_vfo"])
@virtual_clock
async def test_the_wait_is_shared_by_the_other_write_paths(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The plain 0x05 and the selected 0x25 writes of any radio with the fact."""
    link = _Link()
    radio = _radio(monkeypatch, link, "ic7300", settle_s=_SETTLE_S)

    async def write(hz: int) -> None:
        if path == "set_freq":
            await radio.set_freq(hz)
        else:
            await radio.write_relative_vfo_frequency(hz, selected=True)

    await write(_A)
    await write(_A + 55)
    put_back = await _held(clock, write(_A))
    await clock.elapse(_SETTLE_S)
    await put_back
    assert link.writes == [_A, _A + 55, _A]


@virtual_clock
async def test_a_value_set_on_the_radio_itself_counts_as_left(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = _Link()
    radio = _radio(monkeypatch, link, "ic7300", settle_s=_SETTLE_S)
    await radio.set_freq(_A)
    dial = _A + 5_000
    _observe(radio, FieldPath.active("0", "freq_mode", "freq_hz"), dial)

    await radio.set_freq(dial + 55)
    put_back = await _held(clock, radio.set_freq(dial))
    await clock.elapse(_SETTLE_S)
    await put_back


@virtual_clock
async def test_nothing_waits_while_the_radio_is_observed_transmitting(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = _Link()
    radio = _radio(monkeypatch, link)
    await radio.set_freq(_A + 55)
    _observe(radio, OBSERVED_PTT_PATH, ObservedPtt.ON)

    started = clock.now
    write = asyncio.create_task(radio.set_freq(_A))
    await clock.elapse(0)
    assert link.writes == [_A + 55, _A]
    assert clock.now == started
    await clock.elapse(1)
    await write


@pytest.mark.parametrize("rig", ["g7250", "ic7300"])
@virtual_clock
async def test_a_vfo_select_during_the_wait_sends_nothing(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, rig: str
) -> None:
    link = _Link()
    radio = _radio(monkeypatch, link, rig, settle_s=_SETTLE_S)
    await radio.set_freq(_A)
    await radio.set_freq(_A + 55)
    put_back = await _held(clock, radio.set_freq(_A))
    sent = list(link.writes)

    await radio.set_vfo_slot("B")
    await clock.elapse(_SETTLE_S)
    with pytest.raises(FrequencyWriteSupersededError, match="selection changed"):
        await put_back
    assert link.writes == sent


# ── Web command queue ─────────────────────────────────────────────────


class _Lifecycle:
    def __init__(self) -> None:
        self.superseded: list[str] = []
        self.failed: list[str] = []

    def supersede_command(self, command_id: str, **_: object) -> None:
        self.superseded.append(command_id)

    def fail_command(self, command_id: str, **_: object) -> None:
        self.failed.append(command_id)


@pytest.mark.parametrize("replaced", [False, True])
@virtual_clock
async def test_web_queue_runs_on_past_a_held_write(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, replaced: bool
) -> None:
    link = _Link()
    radio = _radio(monkeypatch, link)
    queue = CommandQueue()
    lifecycle = _Lifecycle()
    poller = RadioPoller(radio, queue, radio_state=radio._radio_state)

    def tune(hz: int, command_id: str) -> None:
        queue.put(SetFreq(hz), command_id=command_id, command_service=lifecycle)

    poller.start()
    try:
        tune(_A + 55, "first")
        await clock.elapse(0.3)
        tune(_A, "back")
        await clock.elapse(0.1)
        queue.put(PttOff())
        await clock.elapse(0.2)
        # The release is on the wire while the put-back is still waiting, and
        # the window still shows the value the radio is on.
        assert link.ptt == [b"\x00"]
        assert link.writes == [_A + 55]
        assert radio._radio_state.main.freq == _A + 55

        if replaced:
            tune(_A + 200, "newer")
        await clock.elapse(2 * _SETTLE_S)
        expected = _A + 200 if replaced else _A
        assert link.writes == [_A + 55, expected]
        assert radio._radio_state.main.freq == expected
        assert lifecycle.superseded == (["back"] if replaced else [])
        assert lifecycle.failed == []
    finally:
        poller.stop()
        await clock.elapse(0)


@virtual_clock
async def test_web_queue_runs_on_past_a_probe_restore(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = _Link()
    link.selected = 1
    link.reported = [_A, _A]
    link.real = [_A, _A]
    radio = _radio(monkeypatch, link)
    queue = CommandQueue()
    poller = RadioPoller(radio, queue)

    poller.start()
    try:
        queue.put(SetFreq(_A + 55))
        await clock.elapse(0.5)  # the probe wrote A and now waits to restore it
        queue.put(PttOff())
        await clock.elapse(0.1)
        queue.put(SetFreq(_A + 200))
        await clock.elapse(0.1)
        queue.put(PttOff())
        await clock.elapse(0.1)
        assert link.ptt == [b"\x00", b"\x00"]
        assert link.writes == [_A + 55]

        await clock.elapse(3 * _SETTLE_S)
        assert link.writes == [_A + 55, _A, _A + 55, _A + 200]
        assert link.real == [_A, _A + 200]
    finally:
        poller.stop()
        await clock.elapse(0)
