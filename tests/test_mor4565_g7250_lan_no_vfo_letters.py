"""MOR-4565: the G7250 LAN link serves its selected readout without A/B identity."""

from __future__ import annotations

from contextlib import AsyncExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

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
    _G7250OperatorFake,
    _addr,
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


def _assert_kept_selection(state: dict, slot: str) -> None:
    """MOR-6727: the ACKed selection is kept, the slot leaves are not.

    After our own select the served state still names no A/B or unselected
    frequency — nothing on this link reads those — but ``activeSlot``
    carries the kept selection, FRESH (the link cannot re-read it, so it
    never expires until something contradicts it).
    """
    main = state["main"]
    assert main.get("activeSlot") == slot
    for key in ("vfoA", "vfoB", "unselectedVfo"):
        assert (main.get(key) or {}).get("freqHz") is None
    status = state["fieldStatus"]["main.activeSlot"]
    assert status["observed"] is True
    assert status["freshness"] == "fresh"
    for path in ("main.vfoA.freqHz", "main.vfoB.freqHz", "main.unselectedVfo.freqHz"):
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
@pytest.mark.parametrize("follows_select", [False, True], ids=["fixed", "session-relative"])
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
                _assert_kept_selection(await _http_state(host, port), "B")

            selector = int(slot == "B" and not follows_select)
            mark = len(fake.commands)
            await _run(web, entries, executed, "set_freq", {"freq": target, "receiver": 0})
            wire = [(frame.command, bytes(frame.data)) for frame in fake.commands[mark:]]
            expected = [
                (0x03, b""),
                (0x25, b"\x00"),
                (0x25, b"\x01"),
                (0x25, bytes([selector]) + bcd_encode(target)),
                (0x03, b""),
            ]
            assert [frame for frame in wire if frame[0] in (0x03, 0x05, 0x25)] == expected
            state = await _wait_served(host, port, ("main", "freqHz"), target)
            if slot == "B":
                # MOR-6727: the write keeps the select's letter; the slot
                # leaves stay unobserved (the probe dance reads them but
                # the link declares none of them).
                _assert_kept_selection(state, "B")
            else:
                _assert_no_vfo_identity(state)
            assert fake._slot_hz == (7_280_000, 14_200_000 if slot == "A" else target)


@pytest.mark.asyncio
@pytest.mark.parametrize("follows_select", [False, True], ids=["fixed", "session-relative"])
async def test_lan_write_after_a_panel_change_hits_the_now_selected_vfo(
    monkeypatch: pytest.MonkeyPatch, follows_select: bool
) -> None:
    """MOR-6727 review (MOR-5606 restored): the LAN write routing stays probe-first.

    Select A in the app, tune once, then change the radio's selection behind
    the app's back (no LAN frame reports a panel A/B press). The next write
    must land on the now-selected VFO only — a remembered selector would
    steer it to the NOT selected VFO (and only then fail the read-back).
    The served letter stays the select's: it is the display memory, never
    the write routing.
    """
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
        await _run(web, entries, executed, "set_vfo", {"vfo": "A"})
        assert (None, b"\x00") in _frames(fake, 0x07)
        _assert_kept_selection(await _http_state(host, port), "A")

        first = 7_280_000
        await _run(web, entries, executed, "set_freq", {"freq": first, "receiver": 0})
        state = await _wait_served(host, port, ("main", "freqHz"), first)
        _assert_kept_selection(state, "A")
        assert fake._slot_hz == (first, 14_200_000)

        # The panel A/B press the link never reports.
        fake._selected = 1
        fake.frequency_hz = 14_200_000

        second = 14_234_000
        await _run(web, entries, executed, "set_freq", {"freq": second, "receiver": 0})
        state = await _wait_served(host, port, ("main", "freqHz"), second)
        # Only the now-selected VFO moved; the kept letter still names the
        # app's own select.
        assert fake._slot_hz == (first, second)
        _assert_kept_selection(state, "A")
        writes = [
            bytes(frame.data)
            for frame in fake.commands
            if frame.command == 0x25 and len(frame.data) == 6
        ]
        expected_selector = 0 if follows_select else 1
        assert writes[-1] == bytes([expected_selector]) + bcd_encode(second)


@pytest.mark.asyncio
async def test_lan_acknowledged_select_is_answered_but_publishes_no_slot_letter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-4565 fix: the session VFO follows an acknowledged select on LAN.

    The unlabeled link upgrades ``set_vfo_slot`` to the confirmed path, so
    after the ACK ``get_vfo_slot()`` answers ``"B"`` (the regression left
    it at ``"A"``). MOR-6727: the store keeps that ACKed selection letter
    (it never expires on this link), but still no A/B frequency: nothing
    on this link reads the slot leaves.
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
        assert await radio.get_vfo_slot() == "A"
        await radio.set_vfo_slot("B")
        assert (None, b"\x01") in _frames(fake, 0x07)
        assert await radio.get_vfo_slot() == "B"
        _assert_kept_selection(await _http_state(host, port), "B")
        snapshot = poller._state_store.snapshot()  # noqa: SLF001
        assert snapshot.field(FieldPath.active_slot("0")).value == "B"
        for path in (
            _SLOT_A,
            _SLOT_B,
        ):
            with pytest.raises(KeyError):
                snapshot.field(path)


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
