"""MOR-4565: the G7250 LAN link serves its selected readout without A/B identity."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rigplane.commands import CONTROLLER_ADDR, build_civ_frame
from rigplane.core.exceptions import CommandError
from rigplane.core.radio_transport import RadioTransport, control_transport_of
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.tx_target import UnknownTxTarget
from rigplane.core.types import bcd_encode
from rigplane.profiles import RadioProfile, get_radio_profile
from rigplane.profiles.rig_loader import RigLoadError, discover_rigs, load_rig
from rigplane.radio import IcomRadio
from rigplane.rigctld.contract import HamlibError, RigctldConfig
from rigplane.rigctld.server import RigctldServer
from rigplane.runtime._state_queries import acquisition_query_resolver_for_profile
from rigplane.web.server import (
    _serialize_front_panel_vfo_change,
    _serialize_vfo_readback,
)
from rigplane_testkit.serial import CivSerialFake
from rigplane_testkit.sim.serve import build_lan_personality

from test_g7250_local_api import (
    _CIV_ADDR,
    _G7250OperatorFake,
    _addr,
    _frequency_writes,
    _http_capabilities,
    _http_state,
    _run,
    _station,
    _wait_served,
)
from test_mor5463_vfo_readback_by_transport import _MINIMAL_TOML, _write_rig
from test_rigctld_wsjtx_split_mk2 import _client, _exchange

ROOT = Path(__file__).resolve().parents[1]
RIGS_DIR = ROOT / "rigs"

_ACTIVE = FieldPath.active("0", "freq_mode", "freq_hz")
_UNSELECTED = FieldPath.unselected("0", "freq_mode", "freq_hz")
_SLOT_A = FieldPath.vfo_slot("0", "A", "freq_mode", "freq_hz")
_SLOT_B = FieldPath.vfo_slot("0", "B", "freq_mode", "freq_hz")

#: Served leaves that would name a VFO A/B or the unselected VFO. Over LAN
#: the G7250 observes none of them.
_LAN_UNOBSERVED = (
    "main.activeSlot",
    "main.vfoA.freqHz",
    "main.vfoB.freqHz",
    "main.unselectedVfo.freqHz",
)


# ── Profile data ──────────────────────────────────────────────────────


class TestProfileData:
    def test_g7250_declares_the_lan_link_unreported_and_without_ab_identity(
        self,
    ) -> None:
        profile = get_radio_profile("G7250")
        assert profile.front_panel_vfo_change_unreported(RadioTransport.LAN) is True
        # USB serial follows the panel (MOR-6630): no claim there.
        assert profile.front_panel_vfo_change_unreported(RadioTransport.SERIAL) is False
        for transport in (RadioTransport.REMOTE, RadioTransport.UNKNOWN):
            assert profile.front_panel_vfo_change_unreported(transport) is False
        assert profile.vfo_readback_for_transport(RadioTransport.LAN) == "unlabeled"
        assert (
            profile.vfo_readback_for_transport(RadioTransport.SERIAL)
            == "selected_unselected"
        )

    def test_only_the_g7250_declares_the_fact(self) -> None:
        declared = {
            model: rig.front_panel_vfo_change_by_transport
            for model, rig in sorted(discover_rigs(RIGS_DIR).items())
            if (
                rig.front_panel_vfo_change_by_transport.serial is not None
                or rig.front_panel_vfo_change_by_transport.lan is not None
            )
        }
        assert set(declared) == {"G7250"}
        assert declared["G7250"].lan == "unreported"
        assert declared["G7250"].serial is None

    @pytest.mark.parametrize("model", ["IC-7300", "IC-705"])
    def test_other_radios_are_unchanged_and_publish_no_fact(self, model: str) -> None:
        profile = get_radio_profile(model)
        for transport in RadioTransport:
            assert not profile.front_panel_vfo_change_unreported(transport), (
                model,
                transport,
            )
            assert profile.vfo_readback_for_transport(transport) == (
                "selected_unselected"
            )
        # The serializer the capabilities and info bodies spread: a LAN and
        # a USB backend, named by the one backend-to-transport table.
        for backend_id in ("rigplane", "icom_serial"):
            radio = SimpleNamespace(backend_id=backend_id)
            assert control_transport_of(radio) is not RadioTransport.UNKNOWN
            assert _serialize_front_panel_vfo_change(profile, radio) == {}
            assert _serialize_vfo_readback(profile, radio) == "selected_unselected"
        # The read plan is the one that never changed for these radios.
        for transport in (RadioTransport.LAN, RadioTransport.SERIAL):
            resolve = acquisition_query_resolver_for_profile(
                profile, transport=transport
            )
            selected = resolve(_ACTIVE)
            assert selected is not None
            assert (selected.command, selected.data) == (0x25, b"\x00")
            unselected = resolve(_UNSELECTED)
            assert unselected is not None
            assert (unselected.command, unselected.data) == (0x25, b"\x01")
            assert resolve(_SLOT_A) is None
            assert resolve(_SLOT_B) is None


# ── Loader validation ────────────────────────────────────────────────


def _with_fact(toml_text: str, line: str) -> str:
    return toml_text.replace('[vfo]\nscheme = "ab"', f'[vfo]\nscheme = "ab"\n{line}')


def _load(tmp_path: Path, toml_text: str) -> RadioProfile:
    return load_rig(_write_rig(tmp_path, toml_text)).to_profile()


class TestLoader:
    def test_lan_fact_parses(self, tmp_path: Path) -> None:
        profile = _load(
            tmp_path,
            _with_fact(
                _MINIMAL_TOML,
                'front_panel_vfo_change_by_transport = { lan = "unreported" }',
            ),
        )
        assert profile.front_panel_vfo_change_unreported(RadioTransport.LAN) is True
        assert profile.front_panel_vfo_change_unreported(RadioTransport.SERIAL) is False

    def test_absent_table_claims_nothing(self, tmp_path: Path) -> None:
        profile = _load(tmp_path, _MINIMAL_TOML)
        for transport in RadioTransport:
            assert profile.front_panel_vfo_change_unreported(transport) is False

    def test_serial_fact_parses_on_a_radio_without_lan(self, tmp_path: Path) -> None:
        profile = _load(
            tmp_path,
            _with_fact(
                _MINIMAL_TOML.replace("has_lan = true", "has_lan = false"),
                'front_panel_vfo_change_by_transport = { serial = "unreported" }',
            ),
        )
        assert profile.front_panel_vfo_change_unreported(RadioTransport.SERIAL) is True
        assert profile.front_panel_vfo_change_unreported(RadioTransport.LAN) is False

    def test_unknown_value_is_a_load_error(self, tmp_path: Path) -> None:
        with pytest.raises(RigLoadError, match="front_panel_vfo_change_by_transport"):
            _load(
                tmp_path,
                _with_fact(
                    _MINIMAL_TOML,
                    'front_panel_vfo_change_by_transport = { lan = "reported" }',
                ),
            )

    def test_non_string_value_is_a_load_error(self, tmp_path: Path) -> None:
        with pytest.raises(RigLoadError, match="front_panel_vfo_change_by_transport"):
            _load(
                tmp_path,
                _with_fact(
                    _MINIMAL_TOML,
                    "front_panel_vfo_change_by_transport = { lan = true }",
                ),
            )

    def test_unknown_transport_key_is_a_load_error(self, tmp_path: Path) -> None:
        with pytest.raises(RigLoadError, match="front_panel_vfo_change_by_transport"):
            _load(
                tmp_path,
                _with_fact(
                    _MINIMAL_TOML,
                    'front_panel_vfo_change_by_transport = { usb = "unreported" }',
                ),
            )

    def test_non_table_is_a_load_error(self, tmp_path: Path) -> None:
        with pytest.raises(RigLoadError, match="front_panel_vfo_change_by_transport"):
            _load(
                tmp_path,
                _with_fact(
                    _MINIMAL_TOML, 'front_panel_vfo_change_by_transport = "lan"'
                ),
            )

    def test_lan_fact_requires_has_lan(self, tmp_path: Path) -> None:
        with pytest.raises(RigLoadError, match="has_lan"):
            _load(
                tmp_path,
                _with_fact(
                    _MINIMAL_TOML.replace("has_lan = true", "has_lan = false"),
                    'front_panel_vfo_change_by_transport = { lan = "unreported" }',
                ),
            )


# ── The G7250 over LAN, through the local API ────────────────────────


def _frames(fake: CivSerialFake, command: int) -> list[tuple[int | None, bytes]]:
    """``(sub, data)`` of every frame with *command* the fake recorded."""
    return [
        (frame.sub, bytes(frame.data))
        for frame in fake.commands
        if frame.command == command
    ]


def _assert_no_vfo_identity(state: dict) -> None:
    main = state["main"]
    assert main.get("activeSlot") is None
    for key in ("vfoA", "vfoB", "unselectedVfo"):
        assert (main.get(key) or {}).get("freqHz") is None
    for path in _LAN_UNOBSERVED:
        assert state["fieldStatus"].get(path, {}).get("observed") is not True, path


@pytest.mark.asyncio
async def test_lan_opened_with_b_serves_the_selected_readout_with_no_letter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _G7250OperatorFake()
    fake._slot_hz = (7_138_000, 14_200_000)
    fake._selected = 1
    fake._selectors_follow_selection = True
    fake.frequency_hz = fake._slot_hz[1]
    async with _station(monkeypatch, lan=True, fake=fake) as (
        web,
        radio,
        _fake,
        _entries,
        _executed,
        _poller,
    ):
        host, port = _addr(web)
        assert control_transport_of(radio) is RadioTransport.LAN
        assert await radio.get_freq(bypass_cache=True) == 14_200_000
        await radio.get_mode()
        state = await _wait_served(host, port, ("main", "freqHz"), 14_200_000)
        assert state["fieldStatus"]["main.freqHz"]["observed"] is True
        _assert_no_vfo_identity(state)
        assert _frames(fake, 0x03)
        assert _frames(fake, 0x04)
        assert not _frames(fake, 0x25)

        caps = await _http_capabilities(host, port)
        assert caps["vfoReadback"] == "none"
        assert caps["frontPanelVfoChangeUnreported"] is True


@pytest.mark.asyncio
async def test_lan_tx_target_has_no_source_so_no_key_block_waits_on_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The TX target is ``unsupported`` (no source), never ``not-observed``.

    MOR-4433: an unresolvable target must not block transmit-adjacent
    controls — there is no source that a wait could resolve. The frontend's
    key rule adds no ``tx-target-unknown`` reason for it.
    """
    async with _station(monkeypatch, lan=True) as (
        web,
        _radio,
        _fake,
        _entries,
        _executed,
        poller,
    ):
        host, port = _addr(web)
        target = poller._compute_tx_target()  # noqa: SLF001
        assert isinstance(target, UnknownTxTarget)
        assert target.reason == "unsupported"
        poller._publish_tx_target()  # noqa: SLF001
        state = await _http_state(host, port)
        assert state["txTarget"] == {"status": "unknown", "reason": "unsupported"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "follows_select", [False, True], ids=["fixed", "session-relative"]
)
async def test_lan_tune_matches_selected_frequency_before_and_after_selecting_b(
    monkeypatch: pytest.MonkeyPatch, follows_select: bool
) -> None:
    fake = _G7250OperatorFake()
    fake._slot_hz = (7_138_000, 14_200_000)
    fake._selectors_follow_selection = follows_select
    async with _station(monkeypatch, lan=True, fake=fake) as (
        web,
        _radio,
        _fake,
        entries,
        executed,
        _poller,
    ):
        host, port = _addr(web)
        for slot, target in (("A", 7_280_000), ("B", 14_234_000)):
            if slot == "B":
                await _run(web, entries, executed, "set_vfo", {"vfo": slot})
                assert (None, b"\x01") in _frames(fake, 0x07)
                _assert_no_vfo_identity(await _http_state(host, port))

            selector = int(slot == "B" and not follows_select)
            mark = len(fake.commands)
            await _run(
                web, entries, executed, "set_freq", {"freq": target, "receiver": 0}
            )
            wire = [
                (frame.command, bytes(frame.data)) for frame in fake.commands[mark:]
            ]
            expected = [
                (0x03, b""),
                (0x25, b"\x00"),
                (0x25, b"\x01"),
                (0x25, bytes([selector]) + bcd_encode(target)),
                (0x03, b""),
            ]
            assert [
                frame for frame in wire if frame[0] in (0x03, 0x05, 0x25)
            ] == expected
            state = await _wait_served(host, port, ("main", "freqHz"), target)
            _assert_no_vfo_identity(state)
            assert fake._slot_hz == (7_280_000, 14_200_000 if slot == "A" else target)


@pytest.mark.asyncio
async def test_lan_acknowledged_select_is_answered_but_publishes_no_slot_letter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-4565 fix: the session VFO follows an acknowledged select on LAN.

    The unlabeled link upgrades ``set_vfo_slot`` to the confirmed path,
    and takes the selected/unselected design for the letter (core#5577):
    ``active_slot`` stays ``None``, so ``get_vfo_slot()`` answers
    ``None`` before and after the ACK. The store still carries no slot
    letter and no A/B frequency: nothing on this link builds those from
    the legacy field.
    """
    async with _station(monkeypatch, lan=True) as (
        web,
        radio,
        fake,
        _entries,
        _executed,
        poller,
    ):
        host, port = _addr(web)
        assert control_transport_of(radio) is RadioTransport.LAN
        assert await radio.get_vfo_slot() is None
        await radio.set_vfo_slot("B")
        assert (None, b"\x01") in _frames(fake, 0x07)
        assert await radio.get_vfo_slot() is None
        _assert_no_vfo_identity(await _http_state(host, port))
        snapshot = poller._state_store.snapshot()  # noqa: SLF001
        for path in (
            FieldPath.active_slot("0"),
            _SLOT_A,
            _SLOT_B,
        ):
            with pytest.raises(KeyError):
                snapshot.field(path)


@pytest.mark.asyncio
async def test_lan_select_vfo_event_names_no_letter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-4565 fix: the web select on LAN names no VFO letter.

    The unlabeled link takes the selected/unselected design for the
    letter (core#5577): the ``vfo_changed`` event carries the receiver
    only, and the served state keeps no ``activeSlot``. On the present
    code the event names ``"B"`` and the state serves it.
    """
    async with _station(monkeypatch, lan=True) as (
        web,
        radio,
        fake,
        entries,
        executed,
        poller,
    ):
        host, port = _addr(web)
        assert control_transport_of(radio) is RadioTransport.LAN
        seen: list[tuple[str, dict]] = []

        def _collect(name: str, data: dict) -> None:
            seen.append((name, data))

        poller._on_state_event = _collect  # noqa: SLF001
        await _run(web, entries, executed, "set_vfo", {"vfo": "B"})
        assert (None, b"\x01") in _frames(fake, 0x07)
        assert await radio.get_vfo_slot() is None
        _assert_no_vfo_identity(await _http_state(host, port))
        vfo_events = [data for name, data in seen if name == "vfo_changed"]
        assert vfo_events, "expected a vfo_changed event"
        assert all("vfo" not in data for data in vfo_events)


@pytest.mark.asyncio
async def test_lan_select_discards_old_selected_readings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-4565 fix: after a select the old VFO values are never served.

    Read 7.138, select the other VFO (14.2), then ask for ``f`` at once:
    the answer is freshly read from the radio, never the old VFO. The
    store holds neither the old frequency nor the old mode until the
    03/04 refresh lands, and the unselected VFO is never published on
    this link. On the present code the cached 7.138 is served.
    """
    fake = _G7250OperatorFake()
    fake._slot_hz = (7_138_000, 14_200_000)
    fake._selected = 0
    fake._selectors_follow_selection = False
    fake.frequency_hz = 7_138_000
    async with _station(monkeypatch, lan=True, fake=fake) as (
        web,
        radio,
        _fake,
        _entries,
        _executed,
        poller,
    ):
        host, port = _addr(web)
        assert await radio.get_freq(bypass_cache=True) == 7_138_000
        await radio.get_mode()
        served = await _wait_served(host, port, ("main", "freqHz"), 7_138_000)
        assert served["fieldStatus"]["main.freqHz"]["observed"] is True
        await radio.set_vfo_slot("B")
        assert (None, b"\x01") in _frames(fake, 0x07)
        snapshot = poller._state_store.snapshot()  # noqa: SLF001
        for name in ("freq_hz", "mode"):
            with pytest.raises(KeyError):
                snapshot.field(FieldPath.active("0", "freq_mode", name))
        reads_25 = len(_frames(fake, 0x25))
        assert await radio.get_freq() == 14_200_000
        assert len(_frames(fake, 0x25)) == reads_25
        _assert_no_vfo_identity(await _http_state(host, port))


@pytest.mark.asyncio
async def test_lan_reconnect_forgets_old_selected_readings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-4565 fix: a reconnect serves no pre-drop VFO values.

    After the CI-V generation turns over, the selected frequency and
    mode are unknown until the 03/04 refresh reads them again. On the
    present code the old values stay cached and served.
    """
    fake = _G7250OperatorFake()
    fake._slot_hz = (7_138_000, 14_200_000)
    fake._selected = 0
    fake._selectors_follow_selection = False
    fake.frequency_hz = 7_138_000
    async with _station(monkeypatch, lan=True, fake=fake) as (
        web,
        radio,
        _fake,
        _entries,
        _executed,
        poller,
    ):
        host, port = _addr(web)
        assert await radio.get_freq(bypass_cache=True) == 7_138_000
        await radio.set_vfo_slot("B")
        assert await radio.get_freq() == 14_200_000
        await radio.get_mode()
        await _wait_served(host, port, ("main", "freqHz"), 14_200_000)
        reads_03 = len(_frames(fake, 0x03))
        radio._forget_selection()  # noqa: SLF001
        poller.reset_vfo_session()
        snapshot = poller._state_store.snapshot()  # noqa: SLF001
        for name in ("freq_hz", "mode"):
            with pytest.raises(KeyError):
                snapshot.field(FieldPath.active("0", "freq_mode", name))
        assert await radio.get_freq() == 14_200_000
        assert len(_frames(fake, 0x03)) > reads_03


@pytest.mark.asyncio
async def test_lan_equal_registers_failed_check_restores_the_written_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-4565 fix: a failed final check restores the written register.

    Both registers hold the same frequency and the 00 probe is not seen
    in 03 in time, so 00 is restored and 01 written. When the final 03
    check still fails, 01 goes back to its old value and the write
    reports the failure. On the present code 01 keeps the new
    frequency. The probe order is unchanged.
    """
    old, target = 14_200_000, 7_280_000
    fake = _G7250OperatorFake()
    fake._slot_hz = (old, old)
    fake._selected = 0
    fake._selectors_follow_selection = False
    fake.frequency_hz = old

    def hide_the_new_selection() -> None:
        fake.frequency_hz = old

    fake._after_frequency_read = hide_the_new_selection
    async with _station(monkeypatch, lan=True, fake=fake) as (
        _web,
        radio,
        _fake,
        _entries,
        _executed,
        _poller,
    ):
        with pytest.raises(CommandError, match="took 7280000 Hz"):
            await radio.set_freq(target)
        assert fake._slot_hz == (old, old)
        assert _frequency_writes(fake) == [
            b"\x00" + bcd_encode(target),
            b"\x00" + bcd_encode(old),
            b"\x01" + bcd_encode(target),
            b"\x01" + bcd_encode(old),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["select", "cancel", "refuse"])
async def test_lan_failed_check_is_undone_before_anything_else_happens(
    monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """A write that fails its 03 check is undone, whatever arrives meanwhile.

    ``select``: another client selects VFO B during the final check. On this
    link the registers follow the selection, so the select must wait until the
    old value is back; otherwise the restore would retune VFO B.
    ``cancel``: the request is cancelled during the final check.
    ``refuse``: the radio refuses the final ``03`` itself.
    """
    old, target = 14_200_000, 7_280_000
    fake = _G7250OperatorFake()
    fake._slot_hz = (old, old)
    fake._selected = 0
    fake.frequency_hz = old
    async with _station(monkeypatch, lan=True, fake=fake) as (
        _web,
        radio,
        _fake,
        _entries,
        _executed,
        _poller,
    ):
        selects: list[asyncio.Task[None]] = []

        def during_the_final_check() -> None:
            fake.frequency_hz = old
            if b"\x01" + bcd_encode(target) not in _frequency_writes(fake):
                return
            if event == "cancel":
                write.cancel()
            elif event == "select" and not selects:
                selects.append(asyncio.create_task(radio.set_vfo_slot("B")))

        guards: list[Any] = []
        send_civ = radio.send_civ

        async def record_the_guard(command: int, *args: Any, **kwargs: Any) -> Any:
            if command == 0x25 and kwargs.get("is_current") is not None:
                guards.append(kwargs["is_current"])
                assert guards[-1]()
            return await send_civ(command, *args, **kwargs)

        monkeypatch.setattr(radio, "send_civ", record_the_guard)
        fake._after_frequency_read = during_the_final_check
        answer = fake._answer

        def refuse_the_final_check(parsed: Any, *args: Any) -> bytes | None:
            reply = answer(parsed, *args)
            if (
                event == "refuse"
                and parsed.command == 0x03
                and b"\x01" + bcd_encode(target) in _frequency_writes(fake)
            ):
                return build_civ_frame(CONTROLLER_ADDR, _CIV_ADDR, 0xFA)
            return reply

        monkeypatch.setattr(fake, "_answer", refuse_the_final_check)
        write = asyncio.create_task(radio.set_freq(target))
        expected = asyncio.CancelledError if event == "cancel" else CommandError
        with pytest.raises(expected):
            await write
        await asyncio.gather(*selects)
        assert fake._slot_hz == (old, old)
        # The LAN transport drops a late resend of a write that is over.
        assert len(guards) == 4
        assert not any(guard() for guard in guards)
        wire = [
            (frame.command, bytes(frame.data))
            for frame in fake.commands
            if frame.command == 0x07 or (frame.command == 0x25 and len(frame.data) > 1)
        ]
        undone = (0x25, b"\x01" + bcd_encode(old))
        assert wire[-1] == ((0x07, b"\x01") if event == "select" else undone)
        assert undone in wire


@pytest.mark.asyncio
async def test_lan_select_is_not_resent_after_it_is_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard of a VFO select ends with it, so a late resend is dropped.

    A select that reached the radio after a later one would move the frequency
    registers under a running write.
    """
    async with _station(monkeypatch, lan=True) as (_web, radio, fake, *_rest):
        guards: list[Any] = []
        send = radio._send_civ_expect  # noqa: SLF001

        async def record_the_guard(civ: bytes, **kwargs: Any) -> Any:
            if civ[4] == 0x07:
                guards.append(kwargs["is_current"])
                assert guards[-1]()
            return await send(civ, **kwargs)

        monkeypatch.setattr(radio, "_send_civ_expect", record_the_guard)
        await radio.set_vfo_slot("B")
        assert (None, b"\x01") in _frames(fake, 0x07)
        assert [guard() for guard in guards] == [False]


# ── The G7250 over USB serial: unchanged ──────────────────────────────


@pytest.mark.asyncio
async def test_usb_serial_link_is_unchanged_and_publishes_no_fact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _station(monkeypatch) as (
        web,
        radio,
        _fake,
        _entries,
        _executed,
        poller,
    ):
        assert control_transport_of(radio) is RadioTransport.SERIAL
        profile = get_radio_profile("G7250")
        assert _serialize_front_panel_vfo_change(profile, radio) == {}
        assert _serialize_vfo_readback(profile, radio) == "selected_unselected"

        caps = await _http_capabilities(*_addr(web))
        assert caps["vfoReadback"] == "selected_unselected"
        assert "frontPanelVfoChangeUnreported" not in caps

        # The read plan of MOR-5463 / MOR-6630: the selected and the
        # unselected VFO, no A/B slot read.
        resolve = acquisition_query_resolver_for_profile(
            profile, transport=RadioTransport.SERIAL
        )
        selected = resolve(_ACTIVE)
        assert selected is not None
        assert (selected.command, selected.data) == (0x25, b"\x00")
        unselected = resolve(_UNSELECTED)
        assert unselected is not None
        assert (unselected.command, unselected.data) == (0x25, b"\x01")
        assert resolve(_SLOT_A) is None
        assert resolve(_SLOT_B) is None

        # No split read over USB either: the target has no source there.
        target = poller._compute_tx_target()  # noqa: SLF001
        assert isinstance(target, UnknownTxTarget)
        assert target.reason == "unsupported"


# ── One rigctld row over the G7250 LAN fake ───────────────────────────


@pytest.mark.asyncio
@pytest.mark.realtime(reason="Uses loopback sockets for rigctld and the LAN simulator")
async def test_rigctld_row_over_the_g7250_lan_fake() -> None:
    """Exercise the rigctld wire on the LAN simulator with fixed selectors."""
    profile = get_radio_profile("G7250")
    async with AsyncExitStack() as stack:
        sim = build_lan_personality(
            profile,
            enable_audio=True,
            vfo_ab=True,
            absolute_vfo_selectors=True,
            capture_civ_frames=True,
            ignored_civ_commands={(0x05, None)},
        )
        stack.push_async_callback(sim.stop)
        await sim.start()
        radio = IcomRadio(
            "127.0.0.1",
            port=sim.control_port,
            username="testuser",
            password="testpass",
            profile=profile,
        )
        stack.push_async_callback(radio.disconnect)
        await radio.connect()
        await radio.send_civ(0x1C, sub=0x00)
        config = RigctldConfig(host="127.0.0.1", port=0, cache_ttl=0, command_timeout=2)
        server = RigctldServer(radio, config, allow_not_ready=True)
        stack.push_async_callback(server.stop)
        await server.start()

        def sent(mark: int) -> list[bytes]:
            """Frame bodies (command first) the radio sent since *mark*."""
            return [frame[4:-1] for frame in sim.civ_frames_received[mark:]]

        async with _client(server) as (reader, writer):
            selected = await radio.get_freq(bypass_cache=True)
            assert selected > 0

            # f — the selected readout, nothing else asked for it.
            mark = len(sim.civ_frames_received)
            reply = await _exchange(writer, reader, b"f\n")
            assert int(reply) == selected
            assert not [b for b in sent(mark) if b[0] == 0x25 and b[1:2] == b"\x01"]

            # F matches both registers, writes selector 00 and verifies via 03.
            mark = len(sim.civ_frames_received)
            assert await _exchange(writer, reader, b"F 7280000\n") == b"RPRT 0\n"
            bodies = sent(mark)
            assert [bytes(b[1:]) for b in bodies if b[0] == 0x25 and len(b) == 7] == [
                b"\x00" + bcd_encode(7_280_000)
            ]
            assert bytes.fromhex("25 01") in bodies
            assert [b for b in bodies if b == b"\x03"] == [b"\x03", b"\x03"]
            assert not [b for b in bodies if b[0] == 0x05]
            assert await _exchange(writer, reader, b"f\n") == b"7280000\n"

            # v answers the current VFO without a letter, even after V VFOB.
            assert await _exchange(writer, reader, b"v\n") == b"currVFO\n"

            # V VFOB still sends 07 01.
            mark = len(sim.civ_frames_received)
            assert await _exchange(writer, reader, b"V VFOB\n") == b"RPRT 0\n"
            assert [bytes(b) for b in sent(mark) if b[0] == 0x07 and len(b) == 2] == [
                b"\x07\x01"
            ]
            assert await _exchange(writer, reader, b"v\n") == b"currVFO\n"
            mark = len(sim.civ_frames_received)
            assert await _exchange(writer, reader, b"F 14100000\n") == b"RPRT 0\n"
            assert b"\x25\x01" + bcd_encode(14_100_000) in sent(mark)
            assert await _exchange(writer, reader, b"f\n") == b"14100000\n"

            # i — no unselected VFO on this link: nothing is asked.
            mark = len(sim.civ_frames_received)
            unavailable = f"RPRT {int(HamlibError.ENAVAIL)}\n".encode()
            assert await _exchange(writer, reader, b"i\n") == unavailable
            assert not [b for b in sent(mark) if b[0] in (0x25, 0x26) and b[1] == 0x01]
