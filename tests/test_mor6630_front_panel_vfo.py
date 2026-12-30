"""A front-panel VFO selection must not leave a false A/B binding in web state."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from rigplane.backends.ic705.serial import XieguSerialRadio
from rigplane.commands import build_civ_frame, parse_civ_frame
from rigplane.core.acquisition_scheduler import (
    AcquisitionScheduler,
    StateFreshnessService,
)
from rigplane.core.radio_transport import RadioTransport, control_transport_of
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.tx_target import KnownTxTarget
from rigplane.core.types import CivFrame, bcd_encode
from rigplane.profiles.rig_loader import RigLoadError, discover_rigs, load_rig
from rigplane.rigctld.contract import HamlibError, RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.runtime.radio import IcomRadio
from rigplane.web.radio_poller import CommandQueue, RadioPoller, SelectVfo, VfoSwap
from rigplane.web.runtime_helpers import build_public_state_payload_from_snapshot
from rigplane.web.server import WebServer
from rigplane_testkit.icom import MockIcomRadio


def test_front_panel_exchange_profile_data(tmp_path: Path) -> None:
    rigs_dir = Path(__file__).parents[1] / "rigs"
    documented = {"IC-7300", "IC-7300MK2", "IC-705", "IC-905"}
    profiles = discover_rigs(rigs_dir)
    assert documented <= profiles.keys()
    for model, config in profiles.items():
        expected = False if model in documented else None
        assert config.vfo_front_panel_exchange is expected, model
        assert config.to_profile().vfo_front_panel_exchange is expected, model

    profile = tmp_path / "ic7300.toml"
    original = (rigs_dir / profile.name).read_text()
    profile.write_text(
        original.replace(
            "front_panel_exchange = false", 'front_panel_exchange = "false"'
        )
    )
    (tmp_path / "_ctcss_tables_v1.toml").write_text(
        (rigs_dir / "_ctcss_tables_v1.toml").read_text()
    )
    with pytest.raises(RigLoadError, match="front_panel_exchange must be a boolean"):
        load_rig(profile)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "scenario", "expected_letter"),
    [
        ("IC-7300", "front-panel", "B"),
        ("IC-705", "front-panel", "B"),
        ("IC-705", "front-panel-between", None),
        ("IC-7300", "front-panel-retuned", None),
        ("IC-7300", "dial-turn", "A"),
        ("IC-7300", "equal-frequency-mode", "B"),
        ("IC-7300", "equal-frequency-data", "B"),
        ("IC-7300", "equal-frequency-filter", "B"),
        ("IC-7300", "identical", "A"),
        ("IC-7300", "one-poll", "A"),
        ("IC-7300", "tx", None),
        ("IC-7300", "split", None),
        ("IC-7300", "stale-identical", None),
        ("IC-7300", "stale-split", None),
        ("IC-705", "stale-split", None),
        ("IC-7300", "stale-tx", None),
        ("IC-7300", "stale-cat", None),
        ("IC-7300", "tuning-writes", "B"),
        ("IC-7300", "web-select", "B"),
        ("IC-7300", "rigctld-select", "A"),
        ("IC-7300", "sdk-select", "A"),
        ("IC-7300", "web-swap", "A"),
        ("IC-7300", "sdk-equalize", "A"),
        ("IC-7300", "memory-read", "A"),
        ("IC-7300", "memory-recall", "A"),
        ("G7250", "absolute", "A"),
        ("G7250", "usb", None),
    ],
)
async def test_front_panel_vfo_b_selection_is_reflected_in_published_state(
    model: str,
    scenario: str,
    expected_letter: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radio = (
        XieguSerialRadio(device="/dev/null", model=model)
        if scenario == "usb"
        else IcomRadio("127.0.0.1", model=model)
    )
    if scenario == "usb":
        assert control_transport_of(radio) is RadioTransport.SERIAL
        assert radio.profile.vfo_readback_for_transport(RadioTransport.SERIAL) == (
            "selected_unselected"
        )
    sim = MockIcomRadio(
        radio_addr=radio.profile.civ_addr,
        vfo_ab=True,
        absolute_vfo_selectors=scenario == "absolute",
        stateful_ptt=True,
    )
    sim._unselected_mode = 0x00  # LSB
    if scenario.startswith("equal-frequency") or scenario == "identical":
        sim._unselected_frequency = sim._frequency
        sim._unselected_mode = sim._mode
        sim._unselected_data_mode = sim._data_mode
        sim._unselected_filter = sim._filter
        if scenario == "equal-frequency-mode":
            sim._unselected_mode = 0x00
        elif scenario == "equal-frequency-data":
            sim._unselected_data_mode = 1
        elif scenario == "equal-frequency-filter":
            sim._unselected_filter = 2
    store = radio.state_store
    acquisition = radio.profile.state_acquisition
    assert acquisition is not None
    scheduler = AcquisitionScheduler(profile=acquisition)
    radio._acquisition_scheduler = scheduler
    freshness = StateFreshnessService(store=store, scheduler=scheduler)
    poller = RadioPoller(
        radio, CommandQueue(), radio_state=radio.radio_state, state_store=store
    )
    sent: list[bytes] = []
    pending_replies: list[CivFrame] = []
    transport = SimpleNamespace(send_tracked=AsyncMock())

    async def receive(reply: CivFrame) -> None:
        await radio._civ_runtime._route_civ_frame(reply, generation=radio._civ_epoch)

    async def exchange(
        frame: bytes, *, wait_response: bool = True, **_kwargs: object
    ) -> CivFrame | None:
        body = frame[4:-1]
        sent.append(body)
        await radio._civ_runtime._send_ptt_accounted(
            transport, frame, parse_civ_frame(frame)
        )
        if body in (b"\x07\xb0", b"\x07\xa0", b"\x1a\x00\x00\x01", b"\x08"):
            # Inject an exchanged pair on these command boundaries, even
            # for commands whose normal effect is a copy or a memory read.
            sim._swap_selected_unselected()
            raw = build_civ_frame(frame[3], frame[2], 0xFB)
        elif body.startswith(b"\x08"):
            raw = build_civ_frame(frame[3], frame[2], 0xFB)
        else:
            raw = sim._dispatch_civ(body[0], body[1:], frame[3])
        if raw is None:
            return None
        reply = parse_civ_frame(raw)
        if wait_response:
            await receive(reply)
            return reply
        pending_replies.append(reply)
        return None

    monkeypatch.setattr(radio, "_check_connected", lambda: None)
    monkeypatch.setattr(radio, "_send_civ_raw", exchange)

    async def poll_side(slot: int) -> None:
        for command in (0x25, 0x26):
            raw = sim._dispatch_civ(command, bytes([slot]), 0xE0)
            assert raw is not None
            await receive(parse_civ_frame(raw))

    async def poll_pair() -> None:
        await poll_side(0)
        await poll_side(0)  # The selected side is polled every cycle.
        await poll_side(1)  # The unselected side is polled less often.

    def public_main() -> dict[str, Any]:
        return build_public_state_payload_from_snapshot(
            store.snapshot(), radio=radio, receiver_count=1
        )["main"]

    sim._ptt_state = scenario == "tx"
    sim._split_on = scenario == "split"
    await radio.send_civ(0x1C, sub=0x00)
    await radio.send_civ(0x0F)
    if scenario == "front-panel":
        await poller.select_vfo_a_on_connect(read_only=False)
    else:
        await poller._execute(SelectVfo("A"))
    assert b"\x07\x00" in sent
    if scenario == "absolute":
        assert (
            radio.profile.vfo_readback_for_transport(control_transport_of(radio))
            == "absolute"
        )
        await poll_pair()

    if scenario == "stale-identical":
        other_frequency, other_mode = sim._unselected_frequency, sim._unselected_mode
        sim._unselected_frequency, sim._unselected_mode = sim._frequency, sim._mode
        await poll_pair()
        sim._unselected_frequency, sim._unselected_mode = other_frequency, other_mode
    elif scenario in {"stale-tx", "stale-split"}:
        sim._ptt_state = scenario == "stale-tx"
        sim._split_on = scenario == "stale-split"
        await radio.send_civ(0x1C, sub=0x00)
        await radio.send_civ(0x0F)
        await poll_pair()
        sim._ptt_state = sim._split_on = False
        await radio.send_civ(0x1C, sub=0x00)
        await radio.send_civ(0x0F)
    elif scenario == "stale-cat":
        radio.begin_external_cat_session()
        radio.end_external_cat_session()
    elif scenario == "tuning-writes":
        await radio.send_civ(0x05, data=bcd_encode(14_075_000))
        await radio.send_civ(0x06, data=b"\x02\x01")

    if scenario.startswith("stale-") or scenario == "tuning-writes":
        await poll_pair()
        await poll_pair()

    before = public_main()
    assert before["activeSlot"] == "A"
    assert before["vfoA"]["freqHz"] == (
        14_075_000 if scenario == "tuning-writes" else 14_074_000
    )
    assert before["vfoB"]["freqHz"] == sim._unselected_frequency
    tx_target_path = FieldPath.global_("tx_state", "tx_target")
    if scenario == "front-panel":
        poller._publish_tx_target()
        assert store.field(tx_target_path).value == KnownTxTarget(
            "MAIN", "A", sim._frequency
        )
    relative_paths = [
        (
            FieldPath.active("0", "freq_mode", leaf),
            FieldPath.unselected("0", "freq_mode", leaf),
        )
        for leaf in ("freq_hz", "mode", "filter_num", "data_mode")
    ]
    before_pair = (
        [
            (store.field(active).value, store.field(other).value)
            for active, other in relative_paths
        ]
        if expected_letter is None
        else []
    )

    if scenario == "web-select":
        await poller._execute(SelectVfo("B"))
    elif scenario == "rigctld-select":
        handler = RigctldHandler(radio, RigctldConfig(), state_store=store)
        assert await handler._execute_set_vfo("VFOB") == HamlibError.OK
    elif scenario == "sdk-select":
        await radio.set_vfo_slot("B")
    elif scenario == "web-swap":
        await poller._execute(VfoSwap())
    elif scenario == "sdk-equalize":
        await radio.equalize_vfo_ab()
    elif scenario == "memory-read":
        await radio.send_civ(0x1A, sub=0x00, data=b"\x00\x01")
    elif scenario == "memory-recall":
        await radio.set_memory_mode(1, group=0)
    elif scenario not in {"front-panel-between", "dial-turn"}:
        sim._swap_selected_unselected()
        if scenario != "absolute":
            sim._selected_vfo_letter = "B"
        if scenario == "front-panel-retuned":
            # The operator turns the dial after pressing B, before either
            # poll observes the exchanged pair.
            sim._frequency += 1000

    if scenario == "front-panel-between":
        await poll_side(0)
        await poll_side(0)
        sim._swap_selected_unselected()  # Press between selected and unselected reads.
        sim._selected_vfo_letter = "B"
        await poll_side(1)
        assert public_main()["activeSlot"] == "A"
        await poll_pair()
        assert public_main()["activeSlot"] == "A"
    elif scenario == "dial-turn":
        sim._frequency += 1000
        await poll_pair()
        await poll_pair()
        assert public_main()["activeSlot"] == "A"
    elif scenario == "front-panel":
        sent.clear()
        freshness.tick()
        await poller._send_query()
        assert {b"\x25\x00", b"\x25\x01", b"\x26\x00", b"\x26\x01"} <= set(sent)
        assert all(body[0] != 0x07 for body in sent)
        # Poll 1 of 2: delivering these four 25/26 replies completes one full poll and keeps "A".
        for reply in pending_replies:
            await receive(reply)
    else:
        await poll_pair()
    # During TX or SPLIT a changed pair cannot be attributed, so the letter is
    # dropped at the first such poll.
    first = (
        None
        if scenario in {"tx", "split"}
        else "B"
        if scenario == "web-select"
        else "A"
    )
    assert public_main()["activeSlot"] == first

    if scenario == "one-poll":
        sim._swap_selected_unselected()
    # Poll 2 of 2 confirms the exchanged readings.
    await poll_pair()
    after = public_main()
    assert after["activeSlot"] == expected_letter
    if expected_letter == "B" and scenario != "web-select":
        assert after["vfoA"] == before["vfoA"]
        assert after["vfoB"] == before["vfoB"]
        assert after["freqHz"] == after["vfoB"]["freqHz"]
        assert after["unselectedVfo"]["freqHz"] == after["vfoA"]["freqHz"]
        assert await radio.get_vfo_slot() == "B"
        assert radio.radio_state.main.active_slot == "B"
        assert radio.radio_state.main.vfo_a.freq_hz == sim._unselected_frequency
        assert radio.radio_state.main.vfo_b.freq_hz == sim._frequency
    if scenario == "front-panel":
        with pytest.raises(KeyError):
            store.field(tx_target_path)
        assert poller._compute_tx_target() == KnownTxTarget("MAIN", "B", sim._frequency)
        sim._swap_selected_unselected()
        sim._selected_vfo_letter = "A"
        await poll_pair()
        assert public_main()["activeSlot"] == "B"
        await poll_pair()
        restored = public_main()
        assert restored["activeSlot"] == "A"
        assert restored["vfoA"] == before["vfoA"]
        assert restored["vfoB"] == before["vfoB"]
        assert restored["freqHz"] == restored["vfoA"]["freqHz"]
        assert restored["unselectedVfo"]["freqHz"] == restored["vfoB"]["freqHz"]
        assert radio.radio_state.main.vfo_a.freq_hz == sim._frequency
        assert radio.radio_state.main.vfo_b.freq_hz == sim._unselected_frequency
        assert await radio.get_vfo_slot() == "A"
    if expected_letter is None:
        assert after["freqHz"] == sim._frequency
        assert after["unselectedVfo"]["freqHz"] == sim._unselected_frequency
        assert after["vfoA"]["freqHz"] is None
        assert after["vfoB"]["freqHz"] is None
        # Web and SDK agree the letter is unknown: no stale A/B anywhere.
        assert radio.radio_state.main.active_slot is None
        assert await radio.get_vfo_slot() is None
        for slot in ("A", "B"):
            for leaf in ("freq_hz", "mode", "filter_num", "data_mode"):
                with pytest.raises(KeyError):
                    store.field(FieldPath.vfo_slot("0", slot, "freq_mode", leaf))
        if scenario == "front-panel-retuned":
            # The retuned selected side carries the dialled frequency; every
            # other leaf still shows the exchanged pair.
            assert store.field(relative_paths[0][0]).value == sim._frequency
            assert store.field(relative_paths[0][1]).value == sim._unselected_frequency
            for (active, other), (selected_value, other_value) in zip(
                relative_paths[1:], before_pair[1:], strict=True
            ):
                assert store.field(active).value == other_value
                assert store.field(other).value == selected_value
        else:
            for (active, other), (selected_value, other_value) in zip(
                relative_paths, before_pair, strict=True
            ):
                assert store.field(active).value == other_value
                assert store.field(other).value == selected_value
    if scenario == "absolute":
        assert after["vfoA"]["freqHz"] == sim._frequency
        assert after["vfoB"]["freqHz"] == sim._unselected_frequency
    if scenario.startswith("stale-"):
        await poller._execute(SelectVfo("B"))
        assert public_main()["activeSlot"] == "B"
        sim._swap_selected_unselected()
        sim._selected_vfo_letter = "A"
        await poll_pair()
        await poll_pair()
        assert public_main()["activeSlot"] == "A"
        # The confirmed reselect cleared the stale identity, so the next
        # front-panel press flips the letter again instead of dropping it.
        sim._swap_selected_unselected()
        sim._selected_vfo_letter = "B"
        await poll_pair()
        await poll_pair()
        rebound = public_main()
        assert rebound["activeSlot"] == "B"
        assert rebound["vfoA"]["freqHz"] == sim._unselected_frequency
        assert rebound["vfoB"]["freqHz"] == sim._frequency
        assert rebound["freqHz"] == rebound["vfoB"]["freqHz"]
        assert rebound["unselectedVfo"]["freqHz"] == rebound["vfoA"]["freqHz"]
        assert await radio.get_vfo_slot() == "B"
    if scenario in {"tx", "split"}:
        sim._ptt_state = False
        sim._split_on = False
        await radio.send_civ(0x1C, sub=0x00)
        await radio.send_civ(0x0F)
        await poll_pair()
        await poll_pair()
        # The interrupted comparison dropped the binding while TX/split was
        # on; switching it off recovers the readings, never the old letter.
        dropped = public_main()
        assert dropped["activeSlot"] is None
        assert dropped["freqHz"] == sim._frequency
        assert dropped["unselectedVfo"]["freqHz"] == sim._unselected_frequency
        assert dropped["vfoA"]["freqHz"] is None
        assert dropped["vfoB"]["freqHz"] is None
        assert radio.radio_state.main.active_slot is None
        assert await radio.get_vfo_slot() is None


class _HttpWriter:
    """Minimal asyncio.StreamWriter stand-in that captures response bytes."""

    def __init__(self) -> None:
        self.buffer = bytearray()

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        pass


def _http_json_body(writer: _HttpWriter) -> dict[str, Any]:
    text = writer.buffer.decode("ascii", errors="replace")
    body_start = text.index("\r\n\r\n") + 4
    return json.loads(text[body_start:])


@pytest.mark.asyncio
async def test_g7250_vfo_readback_follows_live_transport_in_server_responses() -> None:
    """The G7250 vfoReadback follows the live transport in real responses.

    USB serial reads the selected/unselected VFO while LAN reads absolute
    A/B frequencies, so the VFO presentation and selector availability
    differ per link. Both HTTP documents must publish the effective value
    for the backend actually attached.
    """
    lan = IcomRadio("127.0.0.1", model="G7250")
    usb = XieguSerialRadio(device="/dev/null", model="G7250")
    assert control_transport_of(lan) is RadioTransport.LAN
    assert control_transport_of(usb) is RadioTransport.SERIAL
    for radio, expected in (
        (lan, "none"),
        (usb, "selected_unselected"),
    ):
        server = WebServer(radio)
        info_writer = _HttpWriter()
        await server._serve_info(info_writer)  # noqa: SLF001
        info = _http_json_body(info_writer)
        assert info["capabilities"]["vfoReadback"] == expected
        caps_writer = _HttpWriter()
        await server._serve_capabilities(caps_writer)  # noqa: SLF001
        assert _http_json_body(caps_writer)["vfoReadback"] == expected
