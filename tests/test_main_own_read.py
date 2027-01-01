"""MOR-7005: a direct MAIN read on the IC-7610 and the IC-9700 (simulated).

25 00 / 26 00 name MAIN whatever the panel selects. Once the radio answered
them (the state poll asks them anyway), a direct read uses them too, so the
operator pressing SUB unseen does not turn SUB's values into MAIN's. In every
other case the plain 03 / 04 read stays as it was. The IC-7110, whose plain
frames are never MAIN's, has its own file, ``test_ic7110_simulator.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rigplane.backends import _icom_serial_base
from rigplane.backends.ic9700.serial import Ic9700SerialRadio
from rigplane.backends.icom7610.drivers import serial_civ_link
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.backends.icom7610.serial import Icom7610SerialRadio
from rigplane.core import civ as civ_module
from rigplane.core.exceptions import TimeoutError
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core import _state_cache
from rigplane.profiles.rig_loader import discover_rigs
from rigplane.runtime import (
    _civ_rx,
    _dual_rx_runtime,
    radio as radio_module,
    selected_read_fallback,
)
from rigplane.runtime.callable_support import selector_zero_is_main
from rigplane.testing.timing import VirtualClock, virtual_clock
from rigplane_testkit.serial import CivSerialFake, civ_serial

REPO_ROOT = Path(__file__).resolve().parents[1]
_DEVICE = "civ-serial-fake"  # synthetic node name; no real path is opened
_MAIN_HZ = 14_074_000
_SUB_HZ = 7_074_000
_ANSWER_WINDOW_S = 2.0  # the shipped default; a wait for it would show

_MODELS = pytest.mark.parametrize(
    ("model", "addr", "radio_cls"),
    [("IC-7610", 0x98, Icom7610SerialRadio), ("IC-9700", 0xA2, Ic9700SerialRadio)],
)


@contextlib.asynccontextmanager
async def _connected(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
    *,
    silent: tuple[int, ...] = (),
) -> AsyncIterator[tuple[Any, CivSerialFake]]:
    """A connected radio on virtual time; ``silent`` reads are never answered."""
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
        # Ages are compared on the same clock; these modules only read it.
        for module in (
            _state_cache,
            _dual_rx_runtime,
            radio_module,
            selected_read_fallback,
        ):
            scoped.setattr(module, "time", SimpleNamespace(monotonic=clock))
        fake = CivSerialFake(
            model=model, model_id=bytes((addr,)), echo=False, synthesize_main_sub=True
        )
        fake.sub_frequency_hz = _SUB_HZ
        fake.sub_mode = 0x03
        fake.sub_filter_width = 2
        for command in silent:
            for _ in range(50):
                fake.lose_next_answer(command)
        radio = radio_cls(
            device=_DEVICE,
            model=model,
            civ_link=SerialCivLink(
                device=_DEVICE, open_serial_connection=fake.open_serial_connection
            ),
            _enumerate_serial_ports_fn=lambda: [],  # no real OS port enumeration
        )
        radio._civ_get_timeout = _ANSWER_WINDOW_S
        await _run(clock, radio.connect())
        try:
            yield radio, fake
        finally:
            await radio.disconnect()


async def _run(clock: VirtualClock, call: Coroutine[Any, Any, Any]) -> Any:
    task = asyncio.create_task(call)
    await clock.elapse_until(task.done, limit=20.0, description="radio call")
    return await task


def _bodies(fake: CivSerialFake, start: int) -> list[str]:
    return [raw[4:-1].hex() for raw in fake.wire_frames[start:]]


def _main_field(radio: Any, name: str) -> Any:
    return (
        radio._state_store.snapshot().field(FieldPath.active("0", "freq_mode", name))
    ).value


async def _poll_main(clock: VirtualClock, radio: Any) -> None:
    """Ask 25 00 and 26 00 once, as the state poll does all the time."""
    for command in (0x25, 0x26):
        await _run(clock, radio.send_civ(command, data=b"\x00", wait_response=True))


@virtual_clock
@_MODELS
async def test_sub_pressed_unseen_does_not_become_main(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        await _poll_main(clock, radio)
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        fake.select_sub()
        start = len(fake.wire_frames)
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        # One question per read, and nothing but MAIN's own address.
        assert _bodies(fake, start) == ["2500", "2600"]
        assert _main_field(radio, "freq_hz") == _MAIN_HZ
        assert _main_field(radio, "mode") == "USB"


@virtual_clock
@_MODELS
async def test_before_the_first_own_answer_main_is_read_plainly(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        start = len(fake.wire_frames)
        await _run(clock, radio.send_civ(0x25, data=b"\x00", wait_response=True))
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        # 25 00 was answered, 26 00 was not asked yet.
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        assert _bodies(fake, start) == ["2500", "2500", "04"]


@virtual_clock
@_MODELS
async def test_firmware_that_never_answers_costs_no_wait(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    async with _connected(
        clock, monkeypatch, model, addr, radio_cls, silent=(0x25, 0x26)
    ) as (radio, fake):
        for command in (0x25, 0x26):
            with pytest.raises(TimeoutError):
                await _run(
                    clock, radio.send_civ(command, data=b"\x00", wait_response=True)
                )
        start, began = len(fake.wire_frames), clock()
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        assert clock() - began < _ANSWER_WINDOW_S
        assert [b for b in _bodies(fake, start) if b != "07d2"] == ["03", "04"]


@virtual_clock
@_MODELS
async def test_a_refused_own_read_is_followed_by_the_plain_one(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    """The IC-9700 refuses 25 / 26 in satellite mode with a bare FA."""
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        await _poll_main(clock, radio)
        start = len(fake.wire_frames)
        fake.refuse_next(0x25)
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        fake.refuse_next(0x26)
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        assert [b for b in _bodies(fake, start) if b != "07d2"] == [
            "2500",
            "03",
            "2600",
            "04",
        ]


@virtual_clock
@_MODELS
async def test_a_lost_answer_gives_mains_recent_own_value(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        await _poll_main(clock, radio)
        fake.select_sub()
        fake.lose_next_answer(0x25)
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        fake.lose_next_answer(0x26)
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        # Past the age limit there is no stand-in.
        await clock.elapse(radio._cache_ttl_freq + 1.0)
        fake.lose_next_answer(0x25)
        with pytest.raises(TimeoutError):
            await _run(clock, radio.get_freq(0))


@virtual_clock
@_MODELS
async def test_a_plain_answer_never_stands_in_for_a_lost_one(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        await _poll_main(clock, radio)
        fake.select_sub()
        for command in (0x03, 0x04):  # filed as MAIN's: SUB was pressed unseen
            await _run(clock, radio.send_civ(command, wait_response=True))
        fake.lose_next_answer(0x25)
        with pytest.raises(TimeoutError):
            await _run(clock, radio.get_freq(0))
        fake.lose_next_answer(0x26)
        with pytest.raises(TimeoutError):
            await _run(clock, radio.get_mode(0))


@virtual_clock
@_MODELS
async def test_with_sub_known_selected_nothing_is_asked(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    """As before: no read whose lost answer could hold up a PTT release."""
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        await _poll_main(clock, radio)
        fake.select_sub()
        await _run(clock, radio.send_civ(0x07, data=b"\xd2", wait_response=True))
        start = len(fake.wire_frames)
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        assert _bodies(fake, start) == []


@virtual_clock
@_MODELS
async def test_a_lost_poll_answer_does_not_hold_the_direct_read(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    """The next 25 00 answer belongs to the open poll question, so a direct
    25 00 would hold the command queue for a whole window, a PTT release too."""
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        await _poll_main(clock, radio)
        for command, plain, read, value in (
            (0x25, "03", radio.get_freq, _MAIN_HZ),
            (0x26, "04", radio.get_mode, ("USB", 1)),
        ):
            fake.lose_next_answer(command)
            await _run(
                clock, radio.send_civ(command, data=b"\x00", wait_response=False)
            )
            start, began = len(fake.wire_frames), clock()
            assert await _run(clock, read(0)) == value
            assert clock() - began < _ANSWER_WINDOW_S / 2
            assert _bodies(fake, start) == [plain]


@virtual_clock
@_MODELS
async def test_concurrent_reads_ask_once(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        await _poll_main(clock, radio)
        start = len(fake.wire_frames)
        both = asyncio.gather(radio.get_freq(0), radio.get_freq(0))
        await clock.elapse_until(both.done, limit=20.0, description="both reads")
        assert await both == [_MAIN_HZ, _MAIN_HZ]
        assert _bodies(fake, start) == ["2500"]


@virtual_clock
@_MODELS
async def test_an_own_answer_refreshes_what_a_plain_read_falls_back_to(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        fake.select_sub()  # the radio-wide cache learns SUB's values
        for command in (0x03, 0x04):
            await _run(clock, radio.send_civ(command, wait_response=True))
        assert radio.state_cache.freq == _SUB_HZ
        assert radio.state_cache.mode == "CW"
        fake.select_main()
        await _run(clock, radio.send_civ(0x07, data=b"\xd2", wait_response=True))
        await _poll_main(clock, radio)
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        # The poll's question is open, so the read is plain; that answer is lost.
        for command, plain, read, value in (
            (0x25, 0x03, radio.get_freq, _MAIN_HZ),
            (0x26, 0x04, radio.get_mode, ("USB", 1)),
        ):
            fake.lose_next_answer(command)
            await _run(
                clock, radio.send_civ(command, data=b"\x00", wait_response=False)
            )
            fake.lose_next_answer(plain)
            assert await _run(clock, read(0)) == value


def test_which_profiles_address_main() -> None:
    """Profile data: 25 00 / 26 00 address MAIN on every Icom with two receivers."""
    rigs = discover_rigs(REPO_ROOT / "rigs")
    assert {
        model
        for model, rig in rigs.items()
        if rig.to_profile().protocol_type == "civ"
        and selector_zero_is_main(rig.to_profile())
    } == {"IC-7110", "IC-7610", "IC-9700"}
