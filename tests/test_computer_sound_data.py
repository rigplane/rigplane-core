"""Unit rows for the computer-sound DATA switch (MOR-4822)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from rigplane.core.exceptions import CommandError
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import FreshnessClock, StateStore
from rigplane.profiles import resolve_radio_profile
from rigplane.runtime import computer_sound_data
from rigplane.runtime.computer_sound_data import (
    COMPUTER_SOUND_PREPARE_BOUND_S,
    ComputerSoundDataMode,
)


def _seeded_store(
    *,
    mode: str | None = "USB",
    data_mode: int | None = 0,
    split: bool | None = False,
    active_slot: str | None = "A",
    filter_num: int | None = None,
    stale: bool = False,
) -> StateStore:
    clock = FreshnessClock(start=10.0)
    store = StateStore(freshness_clock=clock)

    def apply(path: FieldPath, value: object) -> None:
        store.apply(
            Observation(
                path=path,
                value=value,
                source=SourceMetadata(source="poll_response", provider="test"),
                timestamp_monotonic=clock.now(),
                max_age=60.0,
            )
        )

    facts = {
        FieldPath.active_slot("0"): active_slot,
        FieldPath.active("0", "freq_mode", "mode"): mode,
        FieldPath.active("0", "freq_mode", "data_mode"): data_mode,
        FieldPath.active("0", "freq_mode", "filter_num"): filter_num,
        FieldPath.global_("tx_state", "split"): split,
    }
    for path, value in facts.items():
        if value is not None:
            apply(path, value)
    if stale:
        store.mark_stale_due(now=clock.now() + 120.0)
    return store


class _FakeRadio:
    """A G7250-shaped radio: USB serial claim, DATA writes recorded."""

    def __init__(
        self,
        model: str = "G7250",
        *,
        backend_id: str = "icom_serial",
        tx_demand: int | None = 1,
        with_filter: bool = True,
    ) -> None:
        self.profile = resolve_radio_profile(model=model)
        self.model = self.profile.model
        self.backend_id = backend_id
        self._audio_session = (
            None if tx_demand is None else SimpleNamespace(tx_demand=tx_demand)
        )
        self.data_mode: int = 0
        self.set_calls: list[tuple[Any, ...]] = []
        self.fail_set: Exception | None = None
        self.set_gate: asyncio.Event | None = None
        if not with_filter:
            self.set_data_mode_with_filter = None  # type: ignore[assignment]

    async def get_data_mode(self) -> int:
        return self.data_mode

    async def set_data_mode(self, on: int | bool, receiver: int = 0) -> None:
        self.set_calls.append(("set", on))
        if self.set_gate is not None:
            await self.set_gate.wait()
        if self.fail_set is not None:
            raise self.fail_set
        self.data_mode = int(on)

    async def set_data_mode_with_filter(
        self, on: int | bool, *, filter_width: int
    ) -> None:
        self.set_calls.append(("with_filter", on, filter_width))
        if self.set_gate is not None:
            await self.set_gate.wait()
        if self.fail_set is not None:
            raise self.fail_set
        self.data_mode = int(on)


def _sound(radio: _FakeRadio, store: StateStore) -> ComputerSoundDataMode:
    return ComputerSoundDataMode(radio, lambda: store)  # type: ignore[arg-type]


def test_switches_when_voice_needs_data_on() -> None:
    radio = _FakeRadio()
    sound = _sound(radio, _seeded_store())
    assert sound.needs_switch() is True


def test_no_switch_when_data_already_on() -> None:
    radio = _FakeRadio()
    sound = _sound(radio, _seeded_store(data_mode=1))
    assert sound.needs_switch() is False


@pytest.mark.parametrize("mode", ["CW", "RTTY", "DV", "WFM"])
def test_no_switch_when_not_voice(mode: str) -> None:
    radio = _FakeRadio()
    sound = _sound(radio, _seeded_store(mode=mode))
    assert sound.needs_switch() is False


async def test_no_switch_on_lan() -> None:
    radio = _FakeRadio(backend_id="rigplane")
    sound = _sound(radio, _seeded_store())
    assert sound.needs_switch() is False
    assert await sound.prepare() is True
    assert radio.set_calls == []


@pytest.mark.parametrize("tx_demand", [0, None])
def test_no_switch_without_tx_audio_lease(tx_demand: int | None) -> None:
    radio = _FakeRadio(tx_demand=tx_demand)
    sound = _sound(radio, _seeded_store())
    assert sound.needs_switch() is False


@pytest.mark.parametrize("model", ["IC-7300", "IC-705", "X6200"])
async def test_other_profiles_never_write(model: str) -> None:
    radio = _FakeRadio(model=model)
    sound = _sound(radio, _seeded_store())
    assert sound.needs_switch() is False
    assert await sound.prepare() is True
    assert radio.set_calls == []
    assert sound.restore_owed is False


def test_no_switch_when_split_on() -> None:
    radio = _FakeRadio()
    sound = _sound(radio, _seeded_store(split=True))
    assert sound.needs_switch() is False


def test_no_switch_when_split_unknown_but_readable() -> None:
    """A profile that can report split refuses the judgement when it is missing."""
    radio = _FakeRadio(model="IC-7300")
    sound = _sound(radio, _seeded_store(split=None))
    assert sound.needs_switch() is False


def test_no_switch_when_facts_stale() -> None:
    radio = _FakeRadio()
    sound = _sound(radio, _seeded_store(stale=True))
    assert sound.needs_switch() is False


def test_no_switch_without_store() -> None:
    radio = _FakeRadio()
    sound = ComputerSoundDataMode(radio, lambda: None)  # type: ignore[arg-type]
    assert sound.needs_switch() is False


async def test_prepare_switches_data_on() -> None:
    radio = _FakeRadio(with_filter=False)
    sound = _sound(radio, _seeded_store())
    assert await sound.prepare() is True
    assert radio.set_calls == [("set", 1)]
    assert sound.restore_owed is True


async def test_prepare_carries_the_current_filter() -> None:
    radio = _FakeRadio()
    sound = _sound(radio, _seeded_store(filter_num=2))
    assert await sound.prepare() is True
    assert radio.set_calls == [("with_filter", 1, 2)]
    assert sound.restore_owed is True


async def test_prepare_without_claim_writes_nothing() -> None:
    radio = _FakeRadio(model="IC-7300")
    sound = _sound(radio, _seeded_store())
    assert await sound.prepare() is True
    assert radio.set_calls == []
    assert sound.restore_owed is False


async def test_prepare_writes_again_while_the_state_still_says_off() -> None:
    """A new key before the restore: one more write is harmless, silence is not."""
    radio = _FakeRadio(with_filter=False)
    sound = _sound(radio, _seeded_store())
    assert await sound.prepare() is True
    assert await sound.prepare() is True
    assert radio.set_calls == [("set", 1), ("set", 1)]
    radio.data_mode = 1
    assert await sound.restore() is True
    assert radio.set_calls[-1] == ("set", 0)


async def test_restore_keeps_the_debt_when_data_still_reads_on() -> None:
    """Acknowledged but not applied is a failure, not a success."""
    radio = _FakeRadio(with_filter=False)
    sound = _sound(radio, _seeded_store())
    assert await sound.prepare() is True
    radio.data_mode = 1

    async def ack_only(on: int | bool, receiver: int = 0) -> None:
        radio.set_calls.append(("set", int(on)))

    radio.set_data_mode = ack_only  # type: ignore[method-assign]
    assert await sound.restore() is False
    assert sound.restore_owed is True


async def test_failed_prepare_never_refuses_and_keeps_the_debt(
    caplog: pytest.LogCaptureFixture,
) -> None:
    radio = _FakeRadio(with_filter=False)
    radio.fail_set = CommandError("NAK")
    sound = _sound(radio, _seeded_store())
    assert await sound.prepare() is False
    assert sound.restore_owed is True
    assert any(record.levelno >= 20 for record in caplog.records)


async def test_prepare_timeout_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(computer_sound_data, "COMPUTER_SOUND_PREPARE_BOUND_S", 0.02)
    radio = _FakeRadio(with_filter=False)
    radio.set_gate = asyncio.Event()
    sound = _sound(radio, _seeded_store())
    assert COMPUTER_SOUND_PREPARE_BOUND_S == 1.0
    assert await sound.prepare() is False
    assert sound.restore_owed is True


async def test_restore_puts_data_back() -> None:
    radio = _FakeRadio(with_filter=False)
    sound = _sound(radio, _seeded_store())
    assert await sound.prepare() is True
    radio.data_mode = 1
    assert await sound.restore() is True
    assert radio.set_calls == [("set", 1), ("set", 0)]
    assert sound.restore_owed is False


async def test_restore_without_debt_writes_nothing() -> None:
    radio = _FakeRadio()
    sound = _sound(radio, _seeded_store(data_mode=1))
    assert sound.restore_owed is False
    assert await sound.restore() is True
    assert radio.set_calls == []


async def test_restore_drops_the_debt_when_someone_else_changed_data() -> None:
    radio = _FakeRadio(with_filter=False)
    sound = _sound(radio, _seeded_store())
    assert await sound.prepare() is True
    radio.data_mode = 0
    assert await sound.restore() is True
    assert radio.set_calls == [("set", 1)]
    assert sound.restore_owed is False


def _vfos(store: StateStore, selected: int, unselected: int) -> None:
    """What the G7250 over USB reports: two frequencies, never a letter."""
    for path, value in (
        (FieldPath.active("0", "freq_mode", "freq_hz"), selected),
        (FieldPath.unselected("0", "freq_mode", "freq_hz"), unselected),
    ):
        _observe(store, path, value)


def _observe(store: StateStore, path: FieldPath, value: object) -> None:
    store.apply(
        Observation(
            path=path,
            value=value,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=10.0,
            max_age=60.0,
        )
    )


_DATA = FieldPath.active("0", "freq_mode", "data_mode")


async def test_restore_leaves_another_vfo_alone_and_waits_for_its_own() -> None:
    """A DATA write reaches the selected VFO: B's own DATA is not ours."""
    radio = _FakeRadio(with_filter=False)
    store = _seeded_store(active_slot=None)
    _vfos(store, 7_184_000, 7_050_000)
    sound = _sound(radio, store)
    assert await sound.prepare() is True
    assert radio.data_mode == 1
    _vfos(store, 7_050_000, 7_184_000)
    assert sound.restore_ready is False
    assert await sound.restore() is True
    assert radio.set_calls == [("set", 1)]
    assert sound.restore_owed is True
    _vfos(store, 7_060_000, 7_184_000)  # tuned there
    assert sound.restore_ready is False
    _vfos(store, 7_184_000, 7_060_000)
    assert sound.restore_ready is True
    assert await sound.restore() is True
    assert radio.set_calls == [("set", 1), ("set", 0)]
    assert sound.restore_owed is False


async def test_key_after_an_unconfirmed_restore_switches_again() -> None:
    """OFF went out, its read did not answer: the state may still say on."""
    radio = _FakeRadio(with_filter=False)
    store = _seeded_store(active_slot=None)
    _vfos(store, 7_184_000, 7_050_000)
    sound = _sound(radio, store)
    assert await sound.prepare() is True
    _observe(store, _DATA, 1)
    reads = iter([1])

    async def second_read_fails() -> int:
        try:
            return next(reads)
        except StopIteration:
            raise CommandError("timeout") from None

    radio.get_data_mode = second_read_fails  # type: ignore[method-assign]
    assert await sound.restore() is False
    assert radio.data_mode == 0
    # On the other VFO, whose own DATA is on, nothing is doubted or owed.
    _vfos(store, 7_050_000, 7_184_000)
    assert sound.needs_switch() is False
    _vfos(store, 7_184_000, 7_050_000)
    assert await sound.prepare() is True
    assert radio.data_mode == 1


async def _keyed_on_a() -> tuple[_FakeRadio, StateStore, ComputerSoundDataMode]:
    radio = _FakeRadio(with_filter=False)
    store = _seeded_store(active_slot=None)
    _vfos(store, 7_184_000, 7_050_000)
    sound = _sound(radio, store)
    assert await sound.prepare() is True
    return radio, store, sound


async def test_restore_waits_while_the_unselected_keyed_vfo_is_retuned() -> None:
    """A CAT program sets the split frequency of A while B is selected."""
    radio, store, sound = await _keyed_on_a()
    _vfos(store, 7_050_000, 7_184_000)
    assert sound.restore_ready is False
    _vfos(store, 7_050_000, 7_190_000)
    assert sound.restore_ready is False
    _vfos(store, 7_190_000, 7_050_000)
    assert sound.restore_ready is True


async def test_tuned_and_then_changed_vfo_is_not_restored_on_the_other() -> None:
    _radio, store, sound = await _keyed_on_a()
    _vfos(store, 7_050_000, 7_190_000)
    assert sound.restore_ready is False


async def test_selection_is_told_before_the_other_frequency_is_read() -> None:
    """After a selection the unselected VFO is unknown for some seconds."""
    _radio, store, sound = await _keyed_on_a()
    store.discard_unselected_vfo("0")
    _observe(store, FieldPath.active("0", "freq_mode", "freq_hz"), 7_050_000)
    assert sound.restore_ready is False
    assert await sound.prepare() is True  # a key on B
    assert sound.restore_ready is True
    assert await sound.restore() is True
    assert sound.restore_owed is True
    _vfos(store, 7_184_000, 7_050_000)
    assert sound.restore_ready is True


async def test_key_on_a_tuned_vfo_right_after_a_selection() -> None:
    _radio, store, sound = await _keyed_on_a()
    store.discard_unselected_vfo("0")
    _observe(store, FieldPath.active("0", "freq_mode", "freq_hz"), 7_055_000)
    assert sound.restore_ready is False
    assert await sound.prepare() is True
    assert await sound.restore() is True
    assert sound.restore_owed is True
    _vfos(store, 7_055_000, 7_184_000)
    assert sound.restore_ready is False
    _vfos(store, 7_184_000, 7_055_000)
    assert sound.restore_ready is True


async def test_half_read_selection_is_not_judged() -> None:
    """The two frequencies are read one after the other."""
    _radio, store, sound = await _keyed_on_a()
    _vfos(store, 7_050_000, 7_050_000)
    assert sound.restore_ready is False
    _vfos(store, 7_050_000, 7_184_000)
    assert sound.restore_ready is False
    _vfos(store, 7_184_000, 7_050_000)
    assert sound.restore_ready is True


async def test_both_vfos_keyed_are_both_put_back() -> None:
    radio, store, sound = await _keyed_on_a()
    _vfos(store, 7_050_000, 7_184_000)
    assert await sound.prepare() is True
    assert await sound.restore() is True
    assert sound.restore_owed is True
    _vfos(store, 7_184_000, 7_050_000)
    radio.data_mode = 1  # A, as the key left it
    assert sound.restore_ready is True
    assert await sound.restore() is True
    assert radio.data_mode == 0
    assert sound.restore_owed is False


async def test_restore_follows_a_tuned_vfo() -> None:
    radio = _FakeRadio(with_filter=False)
    store = _seeded_store(active_slot=None)
    _vfos(store, 7_184_000, 7_050_000)
    sound = _sound(radio, store)
    assert await sound.prepare() is True
    _vfos(store, 7_190_000, 7_050_000)
    assert await sound.restore() is True
    assert radio.data_mode == 0
    assert sound.restore_owed is False


async def test_restore_keeps_the_debt_when_the_read_fails() -> None:
    radio = _FakeRadio(with_filter=False)
    sound = _sound(radio, _seeded_store())
    assert await sound.prepare() is True
    radio.data_mode = 1

    async def failing_read() -> int:
        raise CommandError("timeout")

    radio.get_data_mode = failing_read  # type: ignore[method-assign]
    assert await sound.restore() is False
    assert sound.restore_owed is True


async def test_restore_keeps_the_debt_when_the_write_fails() -> None:
    radio = _FakeRadio(with_filter=False)
    sound = _sound(radio, _seeded_store())
    assert await sound.prepare() is True
    radio.data_mode = 1
    radio.fail_set = CommandError("NAK")
    assert await sound.restore() is False
    assert sound.restore_owed is True


async def test_cancelled_prepare_propagates_and_keeps_the_debt() -> None:
    radio = _FakeRadio(with_filter=False)
    radio.set_gate = asyncio.Event()
    sound = _sound(radio, _seeded_store())
    task = asyncio.create_task(sound.prepare())
    for _ in range(100):
        if radio.set_calls:
            break
        await asyncio.sleep(0)
    else:
        raise AssertionError("prepare never reached the radio")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sound.restore_owed is True
