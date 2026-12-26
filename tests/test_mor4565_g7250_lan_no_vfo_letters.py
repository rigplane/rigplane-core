"""MOR-4565 — over LAN the Xiegu G7250 gets no VFO A/B letters, and the
frequency tooltip says why.

Bench G7250, firmware 2.0.1 (2026-12-25): over LAN ``25 00`` follows the
VFO that was selected when the session connected, not VFO A. A session
opened with B selected reads B's frequency in ``25 00`` and A's in ``25
01``. A later A/B change made on the radio's panel is not reported and is
visible in no LAN read: in one short transmission the radio transmitted on
the panel's VFO while LAN still read the old one. USB serial is unaffected.

So the profile's LAN entry of ``[vfo].readback_by_transport`` is ``none``
(the shared shape of MOR-4562: the selected frequency, no letter), and
``[vfo].front_panel_vfo_change_by_transport = { lan = "unreported" }``
publishes ``frontPanelVfoChangeUnreported`` for the link, which the
frequency tooltip states. Nothing here refuses, disables or blocks: the
transmit key follows the TX target, which stays ``unsupported`` on this
radio (no source to resolve, MOR-4433), so no ``tx-target-unknown`` block
exists to wait on.

Harnesses are reused, not reinvented:

* ``tests/test_g7250_local_api.py`` ``_station`` — the real local API over
  the real CLI-built G7250 on the register fake; ``lan=True`` declares the
  radio's backend LAN, so the shipped profile resolves its LAN link.
* ``tests/test_rigctld_profile_modes.py`` ``_start_lan`` — the G7250 over
  the LAN simulator, and the embedded rigctld server over it.
"""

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
from rigplane.rigctld.contract import HamlibError, RigctldConfig
from rigplane.rigctld.server import RigctldServer
from rigplane.runtime._state_queries import acquisition_query_resolver_for_profile
from rigplane.web.server import (
    _serialize_front_panel_vfo_change,
    _serialize_vfo_readback,
)
from rigplane_testkit.serial import CivSerialFake

from test_g7250_local_api import (
    _addr,
    _http_capabilities,
    _http_state,
    _run,
    _single_set,
    _station,
    _wait_served,
)
from test_mor5463_vfo_readback_by_transport import _MINIMAL_TOML, _write_rig
from test_rigctld_profile_modes import _start_lan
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
        assert profile.vfo_readback_for_transport(RadioTransport.LAN) == "none"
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


@pytest.mark.asyncio
async def test_lan_serves_the_selected_readout_with_no_letter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The selected frequency is served; nothing names a VFO; the fact is out."""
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
        await poller._send_query()
        state = await _wait_served(host, port, ("main", "freqHz"), fake.frequency_hz)
        assert state["main"]["freqHz"] == fake.frequency_hz
        assert state["fieldStatus"]["main.freqHz"]["observed"] is True
        for path in _LAN_UNOBSERVED:
            assert state["fieldStatus"].get(path, {}).get("observed") is not True, path

        # No read ever addresses VFO A/B or the unselected VFO: every 0x25
        # frame on the wire carries selector 00 or is the plain tune.
        for _sub, data in _frames(fake, 0x25):
            assert data[:1] != b"\x01", data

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
@pytest.mark.parametrize("slot", ["A", "B"])
async def test_lan_tune_goes_to_the_vfo_the_session_selected_never_25_01(
    monkeypatch: pytest.MonkeyPatch, slot: str
) -> None:
    """A tune is ``25 00`` + BCD: the VFO the session is on, whatever was
    selected. ``25 01`` is never written as if it were "B"."""
    async with _station(monkeypatch, lan=True) as (
        web,
        _radio,
        fake,
        entries,
        executed,
        poller,
    ):
        host, port = _addr(web)
        await _run(web, entries, executed, "set_vfo", {"vfo": slot})
        await _run(
            web, entries, executed, "set_freq", {"freq": 7_280_000, "receiver": 0}
        )
        written = _single_set(fake, 0x25, None)
        assert bytes(written.data) == b"\x00" + bcd_encode(7_280_000)
        # No slot-addressed write to "B", and no bare 05 (echoed, not
        # applied, over LAN).
        assert not [data for _s, data in _frames(fake, 0x25) if data[:1] == b"\x01"]
        assert not _frames(fake, 0x05)

        await poller._send_query()
        state = await _wait_served(host, port, ("main", "freqHz"), 7_280_000)
        assert state["main"]["freqHz"] == 7_280_000
        # The operator's own select can leave the command service's
        # optimistic ``main.activeSlot`` in the served state, as on every
        # radio; over LAN nothing confirms it, and readback ``none`` drops
        # the letter (MOR-4562, ``relativeVfoIdentityUnknown``). Not
        # asserted here.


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
    """What a third-party hamlib client gets over the shipped LAN link.

    Pinned, not changed: ``f`` answers the selected readout; ``F`` tunes
    with ``25 00`` + BCD and never writes ``25 01``; ``v`` answers the slot
    the session itself selected (the legacy radio state, not a letter the
    LAN link confirmed); ``V VFOB`` sends ``07 01``; ``i`` (split frequency)
    is answered ``ENAVAIL`` and sends nothing, because the link declares no
    unselected VFO to read (the routing rule of MOR-3754, which already
    refused it on the absolute link of MOR-5291). No refusal was added.
    """
    rig = discover_rigs(RIGS_DIR)["G7250"]
    async with AsyncExitStack() as stack:
        sim, radio = await _start_lan(stack, rig)
        stack.push_async_callback(radio.disconnect)
        await radio.connect()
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

            # F — tunes the VFO the session is on: 25 00 + BCD, read back
            # with 25 00.
            mark = len(sim.civ_frames_received)
            assert await _exchange(writer, reader, b"F 7074000\n") == b"RPRT 0\n"
            bodies = sent(mark)
            assert [bytes(b[1:]) for b in bodies if b[0] == 0x25 and len(b) == 7] == [
                b"\x00" + bcd_encode(7_074_000)
            ]
            assert not [b for b in bodies if b[0] == 0x25 and b[1] == 0x01]
            assert not [b for b in bodies if b[0] == 0x05]
            assert await _exchange(writer, reader, b"f\n") == b"7074000\n"

            # v — the slot the session itself selected.
            assert await _exchange(writer, reader, b"v\n") == b"VFOA\n"

            # V VFOB — sent as 07 01; v then says VFOB.
            mark = len(sim.civ_frames_received)
            assert await _exchange(writer, reader, b"V VFOB\n") == b"RPRT 0\n"
            assert [bytes(b) for b in sent(mark) if b[0] == 0x07 and len(b) == 2] == [
                b"\x07\x01"
            ]
            assert await _exchange(writer, reader, b"v\n") == b"VFOB\n"

            # i — no unselected VFO on this link: nothing is asked.
            mark = len(sim.civ_frames_received)
            unavailable = f"RPRT {int(HamlibError.ENAVAIL)}\n".encode()
            assert await _exchange(writer, reader, b"i\n") == unavailable
            assert not [b for b in sent(mark) if b[0] in (0x25, 0x26) and b[1] == 0x01]
