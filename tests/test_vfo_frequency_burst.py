"""MOR-5751 frequency bursts through the native backends."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from rigplane.backends.yaesu_cat.poller import YaesuCatPoller
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.commands import CONTROLLER_ADDR, parse_civ_frame
from rigplane.core.exceptions import CommandError
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.types import CivFrame, bcd_decode, bcd_encode
from rigplane.profiles.rig_loader import load_rig
from rigplane.runtime._poller_types import (
    CommandQueue,
    PttOff,
    SelectVfo,
    SetFreq,
)
from rigplane.runtime.radio import CoreRadio
from rigplane.testing.timing import VirtualClock, await_until, virtual_clock
from rigplane.web.radio_poller import RadioPoller

from _g7250_absolute_profile import absolute_g7250

_RIGS = Path(__file__).resolve().parents[1] / "rigs"
_INITIAL_A = 14_000_000
_INITIAL_B = 7_100_000
_TARGETS = (14_010_000, 14_020_000, 14_030_000)
_RADIO_LAG_S = 0.125


class LaggingFrequency:
    def __init__(self, clock: VirtualClock) -> None:
        self.clock = clock
        self.selected = 0
        self.hz = [_INITIAL_A, _INITIAL_B]
        self.writes: list[tuple[int, int]] = []
        self.reads: list[tuple[int, int]] = []
        self.pending: list[tuple[float, int, int]] = []
        self.ignored_hz: int | None = None
        self.after_selected_read: Callable[[], Awaitable[None]] | None = None
        self.slot_queries: list[int] = []

    def write(self, slot: int, hz: int) -> None:
        self.writes.append((slot, hz))
        if hz != self.ignored_hz:
            self.pending.append((self.clock.now + _RADIO_LAG_S, slot, hz))

    def read(self, slot: int) -> int:
        while self.pending and self.pending[0][0] <= self.clock.now:
            _, written_slot, hz = self.pending.pop(0)
            self.hz[written_slot] = hz
        observed = self.hz[slot]
        self.reads.append((slot, observed))
        return observed


def _civ_radio(
    rig: str, fake: LaggingFrequency, monkeypatch: pytest.MonkeyPatch
) -> CoreRadio:
    # The absolute tests exercise acknowledged and cached slot identity.
    profile = (
        absolute_g7250()
        if rig == "g7250"
        else load_rig(_RIGS / f"{rig}.toml").to_profile()
    )
    radio = CoreRadio("127.0.0.1", profile=profile)

    async def exchange(frame: bytes, **_: object) -> CivFrame:
        sent = parse_civ_frame(frame)
        addr = sent.to_addr
        match sent.command:
            case 0x03:
                observed = fake.read(fake.selected)
                if fake.after_selected_read is not None:
                    await fake.after_selected_read()
                return CivFrame(
                    CONTROLLER_ADDR,
                    addr,
                    0x03,
                    data=bcd_encode(observed),
                )
            case 0x05:
                fake.write(fake.selected, bcd_decode(sent.data))
            case 0x07:
                fake.selected = sent.data[0]
            case 0x25:
                slot = sent.data[0]
                if len(sent.data) == 1:
                    fake.slot_queries.append(slot)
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

    monkeypatch.setattr(radio, "_check_connected", lambda: None)
    monkeypatch.setattr(radio, "_send_civ_raw", exchange)
    return radio


def _cat_radio(
    fake: LaggingFrequency, monkeypatch: pytest.MonkeyPatch
) -> YaesuCatRadio:
    radio = YaesuCatRadio("/dev/fixture", profile=load_rig(_RIGS / "ft991a.toml"))

    async def write(command: str) -> None:
        assert command[:2] in ("FA", "FB") and command.endswith(";")
        fake.write("AB".index(command[1]), int(command[2:-1]))

    async def query(command: str) -> str:
        assert command in ("FA;", "FB;")
        hz = fake.read("AB".index(command[1]))
        return f"{command[:2]}{hz:09d}"

    monkeypatch.setattr(radio, "_require_connected", lambda: None)
    monkeypatch.setattr(radio._transport, "write", write)
    monkeypatch.setattr(radio._transport, "query", query)
    return radio


async def _g7250_with_vfo_a(
    fake: LaggingFrequency, monkeypatch: pytest.MonkeyPatch
) -> CoreRadio:
    radio = _civ_radio("g7250", fake, monkeypatch)
    await radio.set_vfo_slot("A")
    return radio


@virtual_clock
async def test_burst_verifies_latest_after_radio_settles(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = LaggingFrequency(clock)
    radio = await _g7250_with_vfo_a(fake, monkeypatch)
    first = asyncio.create_task(radio.set_freq(_TARGETS[0]))
    await clock.elapse(0)
    assert fake.writes == [(0, _TARGETS[0])]
    first_waited = not first.done()

    second = asyncio.create_task(radio.set_freq(_TARGETS[1]))
    latest = asyncio.create_task(radio.set_freq(_TARGETS[2]))
    await clock.elapse(_RADIO_LAG_S)
    assert not first.done()
    assert fake.writes == [(0, _TARGETS[0])]

    await clock.elapse(1)
    await await_until(latest.done, description="final tuning command")
    results = await asyncio.gather(first, second, latest, return_exceptions=True)
    assert all(result is None for result in results), results
    assert first_waited
    assert fake.writes[-1] == (0, _TARGETS[2])
    assert fake.reads[-1] == (0, _TARGETS[2])
    assert fake.hz == [_TARGETS[2], _INITIAL_B]


@pytest.mark.parametrize("selected", (0, 1))
@virtual_clock
async def test_burst_reuses_verified_slot_for_the_next_write(
    clock: VirtualClock, selected: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = LaggingFrequency(clock)
    fake.selected = selected
    initial = fake.hz.copy()
    radio = _civ_radio("g7250", fake, monkeypatch)
    slot = "AB"[selected]
    active_slot = FieldPath.active_slot("0")
    slot_frequency = FieldPath.vfo_slot("0", slot, "freq_mode", "freq_hz")

    first_reply_sampled = asyncio.Event()
    release_first_reply = asyncio.Event()

    async def hold_first_verification_reply() -> None:
        if not fake.writes:
            return  # Let the initial slot inference read through.
        fake.after_selected_read = None
        assert fake.reads[-1] == (selected, initial[selected])
        first_reply_sampled.set()
        await release_first_reply.wait()

    fake.after_selected_read = hold_first_verification_reply
    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(radio.set_freq(_TARGETS[0]))
        await clock.elapse(0)
        assert fake.writes == [(selected, _TARGETS[0])]
        assert first_reply_sampled.is_set() and not first.done()

        latest = tasks.create_task(radio.set_freq(_TARGETS[1]))
        await clock.elapse(0)
        assert fake.writes == [(selected, _TARGETS[0])]

        release_first_reply.set()
        await clock.elapse(0)
        assert not first.done() and not latest.done()
        await clock.elapse(0.2)
        assert first.done() and not latest.done()
        assert fake.writes[-1] == (selected, _TARGETS[1])
        assert radio._state_store.field(active_slot).value == slot
        assert radio._state_store.field(slot_frequency).value == _TARGETS[0]
        await clock.elapse(1)

    assert fake.slot_queries == [0, 1]
    assert fake.writes == [(selected, hz) for hz in _TARGETS[:2]]
    assert fake.reads[-1] == (selected, _TARGETS[1])
    assert fake.hz[selected] == _TARGETS[1]
    assert fake.hz[1 - selected] == initial[1 - selected]
    assert radio._state_store.field(active_slot).value == slot
    assert radio._state_store.field(slot_frequency).value == _TARGETS[1]


@virtual_clock
async def test_cat_absolute_slot_burst_is_write_only(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = LaggingFrequency(clock)
    radio = _cat_radio(fake, monkeypatch)

    tunes = asyncio.gather(
        radio.set_freq(_TARGETS[0]),
        radio.set_freq(_TARGETS[1], receiver=1),
        radio.set_freq(_TARGETS[2]),
    )
    await clock.elapse(0)

    assert tunes.done()
    await tunes
    assert fake.writes == [(0, _TARGETS[0]), (1, _TARGETS[1]), (0, _TARGETS[2])]
    assert fake.reads == []

    await clock.elapse(_RADIO_LAG_S)
    assert await radio.read_freq(0) == _TARGETS[2]
    assert await radio.read_freq(1) == _TARGETS[1]


@virtual_clock
async def test_cancelled_pending_tune_leaves_previous_verification_in_place(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = LaggingFrequency(clock)
    radio = await _g7250_with_vfo_a(fake, monkeypatch)

    first = asyncio.create_task(radio.set_freq(_TARGETS[0]))
    await clock.elapse(0)
    cancelled = asyncio.create_task(radio.set_freq(_TARGETS[1]))
    await clock.elapse(0)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    await clock.elapse(1)
    await first

    assert fake.writes == [(0, _TARGETS[0])]
    assert fake.reads[-1] == (0, _TARGETS[0])


@virtual_clock
async def test_successor_cancelled_after_first_readback_sample_cannot_hide_noop(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = LaggingFrequency(clock)
    fake.ignored_hz = _TARGETS[0]
    radio = await _g7250_with_vfo_a(fake, monkeypatch)
    sampled = asyncio.Event()
    release = asyncio.Event()

    async def hold_first_sample() -> None:
        fake.after_selected_read = None
        sampled.set()
        await release.wait()

    fake.after_selected_read = hold_first_sample
    first = asyncio.create_task(radio.set_freq(_TARGETS[0]))
    await clock.elapse(0)
    assert sampled.is_set()
    successor = asyncio.create_task(radio.set_freq(_TARGETS[1]))
    await clock.elapse(0)
    assert not successor.done()

    # Resume A's sampled reply while B is still registered. Cancel B before
    # the lock wakeup could let it send its SET.
    release.set()
    asyncio.get_running_loop().call_soon(successor.cancel)
    with pytest.raises(asyncio.CancelledError):
        await successor
    await clock.elapse(1)
    with pytest.raises(CommandError, match=f"VFO A took {_TARGETS[0]}"):
        await first
    assert fake.writes == [(0, _TARGETS[0])]
    assert fake.hz[0] == _INITIAL_A


@virtual_clock
async def test_burst_reports_a_mismatch_on_the_last_write(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = LaggingFrequency(clock)
    radio = await _g7250_with_vfo_a(fake, monkeypatch)
    fake.ignored_hz = _TARGETS[2]

    first = asyncio.create_task(radio.set_freq(_TARGETS[0]))
    await clock.elapse(0)
    latest = asyncio.create_task(radio.set_freq(_TARGETS[2]))
    await clock.elapse(1)

    early, final = await asyncio.gather(first, latest, return_exceptions=True)
    assert early is None
    assert isinstance(final, CommandError)
    assert str(_TARGETS[2]) in str(final)
    assert str(_TARGETS[0]) in str(final)


@virtual_clock
async def test_inflight_tune_reports_a_real_selected_slot_change(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = LaggingFrequency(clock)
    radio = await _g7250_with_vfo_a(fake, monkeypatch)

    first = asyncio.create_task(radio.set_freq(_TARGETS[0]))
    await clock.elapse(0)
    fake.selected = 1
    await clock.elapse(1)

    with pytest.raises(CommandError) as failure:
        await first
    assert str(failure.value) == (
        f"VFO A took {_TARGETS[0]} Hz but the selected VFO reads {_INITIAL_B} Hz: "
        "the VFO selection changed on the radio"
    )
    assert fake.read(1) == _INITIAL_B


@pytest.mark.parametrize("selected", (0, 1))
@virtual_clock
async def test_lagging_probe_leaves_the_unselected_frequency_intact(
    clock: VirtualClock, selected: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = LaggingFrequency(clock)
    fake.hz[1] = _INITIAL_A
    fake.selected = selected
    radio = _civ_radio("g7250", fake, monkeypatch)

    tune = asyncio.create_task(radio.set_freq(_TARGETS[0]))
    await clock.elapse(1)
    await tune

    assert fake.writes[-1] == (selected, _TARGETS[0])
    assert fake.hz[selected] == _TARGETS[0]
    assert fake.hz[1 - selected] == _INITIAL_A


@virtual_clock
async def test_selected_unselected_tuning_keeps_plain_ack_path(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = LaggingFrequency(clock)
    radio = _civ_radio("ic7300", fake, monkeypatch)

    tunes = asyncio.gather(*(radio.set_freq(hz) for hz in _TARGETS))
    await clock.elapse(0)

    assert tunes.done()
    await tunes
    assert fake.writes == [(0, hz) for hz in _TARGETS]
    assert fake.reads == []
    await clock.elapse(_RADIO_LAG_S)
    assert await radio.get_freq(bypass_cache=True) == _TARGETS[2]


class _SupersedeRecorder:
    """Stand-in command service: records the commands ended as superseded."""

    def __init__(self) -> None:
        self.superseded: list[str] = []

    def supersede_command(self, command_id: str, **kwargs: object) -> bool:
        self.superseded.append(command_id)
        return True


@pytest.mark.parametrize("model", ["ic7300", "ft991a"])
@virtual_clock
async def test_queued_tuning_writes_only_latest_to_native_transport(
    clock: VirtualClock, model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = LaggingFrequency(clock)
    queue = CommandQueue()
    service = _SupersedeRecorder()
    for index, hz in enumerate(_TARGETS):
        queue.put(
            SetFreq(hz),
            command_id=f"tune-{index}",
            source="websocket",
            session_id="tuning",
            command_service=service,
        )

    if model == "ft991a":
        cat = _cat_radio(fake, monkeypatch)
        await YaesuCatPoller(cat, command_queue=queue)._drain_commands()
    else:
        civ = _civ_radio(model, fake, monkeypatch)
        poller = RadioPoller(civ, queue)
        while (entry := queue.take_entry()) is not None:
            await poller._execute_queued_entry(entry)

    assert service.superseded == ["tune-0", "tune-1"]
    assert fake.writes == [(0, _TARGETS[-1])]
    assert fake.reads == []
    await clock.elapse(_RADIO_LAG_S)
    assert fake.read(0) == _TARGETS[-1]


@pytest.mark.asyncio
async def test_tuning_queue_preserves_distinct_receivers_and_selection_order() -> None:
    queue = CommandQueue()
    service = _SupersedeRecorder()
    sub = SetFreq(_TARGETS[0], receiver=1)
    queue.put(SetFreq(_TARGETS[0]), command_id="older", command_service=service)
    queue.put(sub)
    queue.put(SetFreq(_TARGETS[1]), command_id="before-select", command_service=service)
    queue.put(SelectVfo("B"))
    queue.put(PttOff())
    queue.put(SetFreq(_TARGETS[2]))

    # Only the still-queued receiver-0 write was replaced; the one the
    # selection change separated from its successor survives.
    assert service.superseded == ["older"]
    assert queue.drain() == [
        PttOff(),
        sub,
        SetFreq(_TARGETS[1]),
        SelectVfo("B"),
        SetFreq(_TARGETS[2]),
    ]
