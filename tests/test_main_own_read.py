"""MOR-7005: a direct MAIN read on the IC-7610 and the IC-9700 (simulated).

25 00 / 26 00 name MAIN whatever the panel selects, so the operator pressing
SUB unseen does not turn SUB's values into MAIN's. Firmware and modes that do
not answer them keep the plain 03 / 04 read, no slower than before. The
receive-only IC-7110 has its own file, ``test_ic7110_simulator.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Coroutine
from types import SimpleNamespace
from typing import Any

import pytest

from rigplane.backends import _icom_serial_base
from rigplane.backends.ic9700.serial import Ic9700SerialRadio
from rigplane.backends.icom7610.drivers import serial_civ_link
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.backends.icom7610.serial import Icom7610SerialRadio
from rigplane.commands import parse_civ_frame
from rigplane.core import civ as civ_module
from rigplane.core.exceptions import (
    CommandRejectedError,
    ReceiverNotSelectedError,
    TimeoutError,
)
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core import _state_cache
from rigplane.runtime import (
    _civ_rx,
    _dual_rx_runtime,
    radio as radio_module,
    selected_read_fallback,
)
from rigplane.testing.timing import VirtualClock, virtual_clock
from rigplane_testkit.serial import CivSerialFake, civ_serial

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
        # From the very first read after the connect on.
        fake.select_sub()
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        start = len(fake.wire_frames)
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        assert _bodies(fake, start) == ["2500", "07d2", "2600", "07d2"]
        assert _main_field(radio, "freq_hz") == _MAIN_HZ
        assert _main_field(radio, "mode") == "USB"


@virtual_clock
@_MODELS
@pytest.mark.parametrize("lost", [0, 1, 2])
async def test_mains_value_is_not_written_back_to_sub(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
    lost: int,
) -> None:
    """A read-modify-write learns from its own read that SUB is selected,
    also when ``lost`` answers to 07 D2 never arrive."""
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        fake.select_sub()
        for _ in range(lost):
            fake.lose_next_answer(0x07)
        with pytest.raises(ReceiverNotSelectedError):
            await _run(clock, radio.set_filter(2, receiver=0))
        assert not any(frame.command in (0x05, 0x06) for frame in fake.commands)
        # On MAIN the same call still writes.
        fake.select_main()
        await _run(clock, radio.get_mode(0))
        await _run(clock, radio.set_filter(2, receiver=0))
        assert await _run(clock, radio.get_mode(0)) == ("USB", 2)


@virtual_clock
@_MODELS
async def test_lost_answer_is_replaced_by_mains_last_value(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        for _ in range(2):  # the second time with SUB selected
            assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
            assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
            fake.lose_next_answer(0x25)
            assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
            fake.lose_next_answer(0x26)
            assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
            fake.select_sub()


@virtual_clock
@_MODELS
async def test_fixed_filter_width_is_published_by_mains_own_read(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    """FM has no width readback: 26 00 publishes the declared one, as 04 does."""
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        fake.mode = 0x05
        fake.filter_width = 1
        await _run(clock, radio.get_mode(0))
        fake.filter_width = 2  # seen by the next read only, and that is 26 00
        start = len(fake.wire_frames)
        assert await _run(clock, radio.get_mode(0)) == ("FM", 2)
        assert "04" not in _bodies(fake, start)
        width = radio._state_store.snapshot().field(
            FieldPath.active("0", "freq_mode", "filter_width")
        )
        assert (width.value, width.quality) == (10_000, ("declared",))


@virtual_clock
async def test_old_ic9700_firmware_is_read_plainly_without_a_wait(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before firmware 1.10 the IC-9700 never answers 25 / 26."""
    async with _connected(
        clock, monkeypatch, "IC-9700", 0xA2, Ic9700SerialRadio, silent=(0x25, 0x26)
    ) as (radio, fake):
        await _run(clock, radio.send_civ(0x07, data=b"\xd2"))  # MAIN is selected
        start, began = len(fake.wire_frames), clock.now
        for _ in range(2):
            assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
            assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        assert clock.now - began < 0.5
        # The question for the selection goes along; nothing waits for it.
        assert _bodies(fake, start) == ["07d2", "03", "07d2", "04"] * 2
        # SUB pressed unseen: MAIN's last value, and SUB's is not filed as its.
        fake.select_sub()
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        fake.select_main()
        await _run(clock, radio.send_civ(0x07, data=b"\xd2"))
        fake.select_sub()
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        assert _main_field(radio, "freq_hz") == _MAIN_HZ
        assert _main_field(radio, "mode") == "USB"
        # SUB selected for long: MAIN's last value, nothing sent.
        fake.select_sub()
        await _run(clock, radio.send_civ(0x07, data=b"\xd2"))
        await clock.elapse(60.0)
        assert not radio._state_cache.is_fresh("freq", 10.0)
        start = len(fake.wire_frames)
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        assert not {"03", "04"} & set(_bodies(fake, start))


@virtual_clock
async def test_old_ic9700_read_does_not_hold_a_ptt_release(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _connected(
        clock, monkeypatch, "IC-9700", 0xA2, Ic9700SerialRadio, silent=(0x25, 0x26)
    ) as (radio, fake):
        await _run(clock, radio.set_ptt(True))
        assert fake.ptt is True
        read = asyncio.create_task(radio.get_freq(0))
        await clock.elapse_until(
            lambda: "2500" in _bodies(fake, 0), limit=2.0, description="the own read"
        )
        release = asyncio.create_task(radio.set_ptt(False))
        await clock.elapse_until(
            lambda: not fake.ptt, limit=0.3, description="key up on the wire"
        )
        await clock.elapse_until(
            lambda: read.done() and release.done(), limit=5.0, description="both"
        )
        assert await read == _MAIN_HZ
        await release


@virtual_clock
@_MODELS
async def test_lost_answer_does_not_hold_a_ptt_release(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        await _run(clock, radio.set_ptt(True))
        assert fake.ptt is True
        fake.lose_next_answer(0x25)
        start = len(fake.wire_frames)
        read = asyncio.create_task(radio.get_freq(0))
        await clock.elapse_until(
            lambda: "2500" in _bodies(fake, start), limit=2.0, description="own read"
        )
        release = asyncio.create_task(radio.set_ptt(False))
        await clock.elapse_until(
            lambda: not fake.ptt, limit=0.3, description="key up on the wire"
        )
        await clock.elapse_until(
            lambda: read.done() and release.done(), limit=5.0, description="both"
        )
        assert await read == _MAIN_HZ
        await release


@virtual_clock
async def test_lost_answer_is_never_replaced_by_subs_plain_answer(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SUB is read plainly on the IC-9700; the panel then returns to MAIN."""
    async with _connected(clock, monkeypatch, "IC-9700", 0xA2, Ic9700SerialRadio) as (
        radio,
        fake,
    ):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        fake.select_sub()
        await _run(clock, radio.send_civ(0x07, data=b"\xd2"))
        assert await _run(clock, radio.get_freq(1)) == _SUB_HZ
        assert await _run(clock, radio.get_mode(1)) == ("CW", 2)
        fake.select_main()
        fake.lose_next_answer(0x25)
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        fake.lose_next_answer(0x26)
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)


@virtual_clock
async def test_ic9700_is_tried_again_after_satellite_mode(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _connected(clock, monkeypatch, "IC-9700", 0xA2, Ic9700SerialRadio) as (
        radio,
        fake,
    ):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        fake.refuse_next(0x25)
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        fake.select_sub()  # unseen
        fake.frequency_hz = 14_100_000
        assert await _run(clock, radio.get_freq(0)) == 14_100_000
        assert _main_field(radio, "freq_hz") == 14_100_000


@virtual_clock
async def test_lost_plain_answer_after_a_refusal_is_not_replaced_by_subs(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Satellite mode, SUB read plainly, MAIN selected unseen, 03 / 04 lost:
    MAIN's last value is given and a PTT release does not wait."""
    async with _connected(clock, monkeypatch, "IC-9700", 0xA2, Ic9700SerialRadio) as (
        radio,
        fake,
    ):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        await _run(clock, radio.set_ptt(True))
        for read, own, plain, sub, main in (
            (radio.get_mode, 0x26, 0x04, ("CW", 2), ("USB", 1)),
            (radio.get_freq, 0x25, 0x03, _SUB_HZ, _MAIN_HZ),
        ):
            fake.select_sub()
            await _run(clock, radio.send_civ(0x07, data=b"\xd2"))
            assert await _run(clock, read(1)) == sub
            fake.select_main()
            fake.refuse_next(own)
            fake.lose_next_answer(plain)
            start = len(fake.wire_frames)
            pending = asyncio.create_task(read(0))
            await clock.elapse_until(
                lambda: f"{plain:02x}" in _bodies(fake, start),
                limit=2.0,
                description="the plain read on the wire",
            )
            release = asyncio.create_task(radio.set_ptt(False))
            await clock.elapse_until(
                lambda: not fake.ptt, limit=0.3, description="key up on the wire"
            )
            await clock.elapse_until(
                lambda: pending.done() and release.done(), limit=5.0, description="both"
            )
            assert await pending == main
            await release
            await _run(clock, radio.set_ptt(True))
        await _run(clock, radio.set_ptt(False))


@virtual_clock
async def test_refusal_taken_by_an_older_question_still_reads_main(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unanswered 07 D2 of the poller takes the bare FA meant for 25 00."""
    async with _connected(clock, monkeypatch, "IC-9700", 0xA2, Ic9700SerialRadio) as (
        radio,
        fake,
    ):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        await clock.elapse(11.0)
        fake.frequency_hz = 14_100_000
        fake.lose_next_answer(0x07)
        await _run(clock, radio.send_civ(0x07, data=b"\xd2", wait_response=False))
        fake.refuse_next(0x25)
        assert await _run(clock, radio.get_freq(0)) == 14_100_000


@virtual_clock
async def test_ic9700_refusal_in_satellite_mode_reads_plainly(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """25 / 26 answered before; in satellite mode the radio refuses them."""
    async with _connected(clock, monkeypatch, "IC-9700", 0xA2, Ic9700SerialRadio) as (
        radio,
        fake,
    ):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        fake.refuse_next(0x25)
        fake.refuse_next(0x26)
        start = len(fake.wire_frames)
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        assert _bodies(fake, start) == [
            *("2500", "07d2", "03"),
            *("2600", "07d2", "04"),
        ]


@virtual_clock
@_MODELS
async def test_an_old_value_of_main_does_not_stand_in(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        await clock.elapse(11.0)
        # MAIN is confirmed as selected, so the plain read answers for it.
        fake.frequency_hz = 14_100_000
        fake.filter_width = 2
        fake.lose_next_answer(0x25)
        assert await _run(clock, radio.get_freq(0)) == 14_100_000
        fake.lose_next_answer(0x26)
        assert await _run(clock, radio.get_mode(0)) == ("USB", 2)
        await clock.elapse(11.0)
        fake.lose_next_answer(0x25)
        fake.lose_next_answer(0x03)
        with pytest.raises(TimeoutError):
            await _run(clock, radio.get_freq(0))


@virtual_clock
async def test_ic9700_satellite_refusal_with_a_lost_selection_answer(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal names no command: it must end the read it answers."""
    async with _connected(clock, monkeypatch, "IC-9700", 0xA2, Ic9700SerialRadio) as (
        radio,
        fake,
    ):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        await clock.elapse(11.0)
        fake.frequency_hz = 14_100_000
        fake.lose_next_answer(0x07)
        fake.refuse_next(0x25)
        start = len(fake.wire_frames)
        assert await _run(clock, radio.get_freq(0)) == 14_100_000
        assert _bodies(fake, start) == ["2500", "07d2", "07d2", "03"]


@virtual_clock
@_MODELS
@pytest.mark.parametrize("lost", [0x25, 0x07])
async def test_another_commands_refusal_beside_a_lost_answer_frees_the_queue(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
    lost: int,
) -> None:
    """A refusal names no command: an open question must not take it, or the
    refused command would hold the queue in front of a PTT release."""
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        await _run(clock, radio.set_ptt(True))
        fake.lose_next_answer(lost)
        fake.refuse_next(0x14)
        start = len(fake.wire_frames)
        read = asyncio.create_task(radio.get_freq(0))
        await clock.elapse_until(
            lambda: "07d2" in _bodies(fake, start), limit=0.5, description="07 D2"
        )
        other = asyncio.create_task(radio.get_rf_power())
        await clock.elapse_until(
            lambda: "140a" in _bodies(fake, start), limit=0.5, description="14 0A"
        )
        release = asyncio.create_task(radio.set_ptt(False))
        await clock.elapse_until(
            lambda: not fake.ptt, limit=0.3, description="key up on the wire"
        )
        await clock.elapse_until(
            lambda: read.done() and other.done() and release.done(),
            limit=5.0,
            description="all",
        )
        assert await read == _MAIN_HZ
        with pytest.raises(CommandRejectedError):
            await other
        await release


@virtual_clock
@_MODELS
async def test_both_answers_lost_with_sub_selected_for_long(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    """MAIN cannot be read plainly then: its last value at any age."""
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        fake.select_sub()
        await _run(clock, radio.send_civ(0x07, data=b"\xd2"))
        await clock.elapse(11.0)
        fake.lose_next_answer(0x25)
        fake.lose_next_answer(0x07)
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ


@virtual_clock
async def test_satellite_mode_at_connect_then_sub_pressed_unseen(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """25 refused when first asked: the plain read still tells SUB from MAIN."""
    async with _connected(clock, monkeypatch, "IC-9700", 0xA2, Ic9700SerialRadio) as (
        radio,
        fake,
    ):
        fake.refuse_next(0x25)
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        fake.select_sub()
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert _main_field(radio, "freq_hz") == _MAIN_HZ


@virtual_clock
async def test_an_older_selection_answer_does_not_replace_a_newer_one(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _connected(clock, monkeypatch, "IC-7610", 0x98, Icom7610SerialRadio) as (
        radio,
        _fake,
    ):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        receive = radio._civ_runtime.read_civ_after_dispatch

        async def then_sub(civ: bytes, **kwargs: Any) -> Any:
            frame = await receive(civ, **kwargs)
            if frame.command == 0x07:  # the next poll's answer came in already
                radio._record_selection("SUB")
            return frame

        radio._civ_runtime.read_civ_after_dispatch = then_sub
        await _run(clock, radio.get_mode(0))
        assert radio._selected_receiver() == 1


@virtual_clock
@_MODELS
async def test_silence_drops_the_selection_and_keeps_the_age_limit(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    """A second silent read must not bring MAIN's value at any age."""
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        await clock.elapse(11.0)
        for command in (0x25, 0x07):
            fake.lose_next_answer(command)
        with pytest.raises(TimeoutError):
            await _run(clock, radio.get_freq(0))
        # What the next silent read goes by (a third timeout ends the link).
        assert radio._selected_receiver() is None
        assert radio._main_value_age_limit(10.0) == 10.0


@virtual_clock
@_MODELS
async def test_an_answer_ends_the_older_lost_read_at_once(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    """07 D2 and another command's FA arrive in one batch: the lost own read is
    gone before the FA is looked at, so the refused command gets it."""
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, _fake):
        tracker = radio._civ_request_tracker
        key = civ_module.CivRequestKey
        lost = tracker.register_response(
            key(0x25, None, None, b"\x00"), ends_when_passed=True
        )
        lost_nak = tracker.register_ack(
            consume_backlog=False, nak_only=True, paired_with=lost
        )
        tracker.mark_sent(clock.now, futures=(lost, lost_nak))
        asked = tracker.register_response(key(0x07, None, None, b"\xd2"))
        tracker.mark_sent(clock.now, futures=(asked,))
        other = tracker.register_response(key(0x14, 0x0A, None, b""))
        other_nak = tracker.register_ack(
            consume_backlog=False, nak_only=True, paired_with=other
        )
        tracker.mark_sent(clock.now, futures=(other, other_nak))
        header = bytes([0xFE, 0xFE, 0xE0, addr])
        for body in (b"\x07\xd2\x00", b"\xfa"):  # no turn of the loop between
            frame = parse_civ_frame(header + body + b"\xfd")
            kind = (
                civ_module.CivEventType.NAK
                if body == b"\xfa"
                else civ_module.CivEventType.RESPONSE
            )
            tracker.resolve(
                civ_module.CivEvent(type=kind, frame=frame), ordered_ingress=True
            )
        assert asked.done() and other_nak.done()
        assert isinstance(lost.exception(), asyncio.TimeoutError)
        assert not lost_nak.done()


@virtual_clock
async def test_old_ic9700_leaves_no_question_open(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """25 / 26 stay unanswered: they end with the answer to 07 D2."""
    async with _connected(
        clock, monkeypatch, "IC-9700", 0xA2, Ic9700SerialRadio, silent=(0x25, 0x26)
    ) as (radio, fake):
        start, began = len(fake.wire_frames), clock.now
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert _bodies(fake, start) == ["2500", "2600", "07d2", "03"]
        fake.refuse_next(0x14)
        with pytest.raises(CommandRejectedError):
            await _run(clock, radio.get_rf_power())
        assert clock.now - began < 0.5


@virtual_clock
async def test_lost_plain_answer_leaves_no_trust_in_the_selection(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old firmware, SUB pressed unseen, 04 lost: nothing is written to SUB."""
    async with _connected(
        clock, monkeypatch, "IC-9700", 0xA2, Ic9700SerialRadio, silent=(0x25, 0x26)
    ) as (radio, fake):
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        fake.select_sub()
        fake.lose_next_answer(0x07)
        fake.lose_next_answer(0x04)
        with pytest.raises(ReceiverNotSelectedError):
            await _run(clock, radio.set_filter(2, receiver=0))
        assert not any(frame.command in (0x05, 0x06) for frame in fake.commands)


@virtual_clock
@_MODELS
async def test_lost_selection_answers_do_not_hold_a_ptt_release(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        await _run(clock, radio.set_ptt(True))
        for _ in range(3):
            fake.lose_next_answer(0x07)
        assert await _run(clock, radio.get_freq(0)) == _MAIN_HZ
        assert radio._selected_receiver() is None
        start = len(fake.wire_frames)
        read = asyncio.create_task(radio.get_freq(0))
        await clock.elapse_until(
            lambda: "07d2" in _bodies(fake, start), limit=2.0, description="07 D2"
        )
        release = asyncio.create_task(radio.set_ptt(False))
        await clock.elapse_until(
            lambda: not fake.ptt, limit=0.3, description="key up on the wire"
        )
        await clock.elapse_until(
            lambda: read.done() and release.done(), limit=9.0, description="both"
        )
        assert await read == _MAIN_HZ
        await release


@virtual_clock
@_MODELS
async def test_silence_leaves_no_trust_in_the_selection(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    addr: int,
    radio_cls: Any,
) -> None:
    """Both answers lost: MAIN's last value is given, and not written to SUB."""
    async with _connected(clock, monkeypatch, model, addr, radio_cls) as (radio, fake):
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        fake.select_sub()
        fake.lose_next_answer(0x07)
        fake.lose_next_answer(0x26)
        with pytest.raises(ReceiverNotSelectedError):
            await _run(clock, radio.set_filter(2, receiver=0))
        assert not any(frame.command in (0x05, 0x06) for frame in fake.commands)


@virtual_clock
async def test_concurrent_first_reads_all_get_mains_value(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _connected(clock, monkeypatch, "IC-9700", 0xA2, Ic9700SerialRadio) as (
        radio,
        fake,
    ):
        fake.select_sub()
        start = len(fake.wire_frames)
        reads = [asyncio.create_task(radio.get_mode(0)) for _ in range(3)]
        await clock.elapse_until(
            lambda: all(read.done() for read in reads), limit=5.0, description="reads"
        )
        assert [await read for read in reads] == [("USB", 1)] * 3
        assert "04" not in _bodies(fake, start)
        assert _main_field(radio, "mode") == "USB"


@virtual_clock
async def test_filter_without_a_number_is_not_subs(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _connected(clock, monkeypatch, "IC-9700", 0xA2, Ic9700SerialRadio) as (
        radio,
        fake,
    ):
        assert await _run(clock, radio.get_filter(0)) == 1
        fake.select_sub()
        await _run(clock, radio.send_civ(0x07, data=b"\xd2"))
        assert await _run(clock, radio.get_filter(1)) == 2
        fake.hold(b"\x26\x00", b"\x01\x00")
        assert await _run(clock, radio.get_filter(0)) is None


@virtual_clock
async def test_first_read_keeps_mains_answer(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SUB pressed unseen before the first read: SUB never becomes MAIN's last."""
    async with _connected(clock, monkeypatch, "IC-9700", 0xA2, Ic9700SerialRadio) as (
        radio,
        fake,
    ):
        fake.select_sub()
        start = len(fake.wire_frames)
        assert await _run(clock, radio.get_mode(0)) == ("USB", 1)
        assert "04" not in _bodies(fake, start)
        assert _main_field(radio, "mode") == "USB"
