"""A front-panel VFO selection must not leave a false A/B binding in web state."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from rigplane.commands import build_civ_frame, parse_civ_frame
from rigplane.core.acquisition_scheduler import (
    AcquisitionScheduler,
    StateFreshnessService,
)
from rigplane.core.radio_transport import control_transport_of
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.types import CivFrame
from rigplane.rigctld.contract import HamlibError, RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.runtime.radio import IcomRadio
from rigplane.web.radio_poller import CommandQueue, RadioPoller, SelectVfo, VfoSwap
from rigplane.web.runtime_helpers import build_public_state_payload_from_snapshot
from rigplane_testkit.icom import MockIcomRadio


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "scenario", "expected_letter"),
    [
        ("IC-7300", "front-panel", None),
        ("IC-705", "front-panel", None),
        ("IC-705", "front-panel-between", None),
        ("IC-7300", "dial-turn", "A"),
        ("IC-7300", "equal-frequency-mode", None),
        ("IC-7300", "equal-frequency-data", None),
        ("IC-7300", "equal-frequency-filter", None),
        ("IC-7300", "identical", "A"),
        ("IC-7300", "one-poll", "A"),
        ("IC-7300", "tx", "A"),
        ("IC-7300", "split", "A"),
        ("IC-7300", "web-select", "B"),
        ("IC-7300", "rigctld-select", "A"),
        ("IC-7300", "sdk-select", "A"),
        ("IC-7300", "web-swap", "A"),
        ("IC-7300", "sdk-equalize", "A"),
        ("IC-7300", "memory-read", "A"),
        ("IC-7300", "memory-recall", "A"),
        ("G7250", "absolute", "A"),
    ],
)
async def test_front_panel_vfo_b_selection_is_reflected_in_published_state(
    model: str,
    scenario: str,
    expected_letter: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radio = IcomRadio("127.0.0.1", model=model)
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
    await poller._execute(SelectVfo("A"))
    assert b"\x07\x00" in sent
    if scenario == "absolute":
        assert (
            radio.profile.vfo_readback_for_transport(control_transport_of(radio))
            == "absolute"
        )
        await poll_pair()
    before = public_main()
    assert before["activeSlot"] == "A"
    assert before["vfoA"]["freqHz"] == 14_074_000
    assert before["vfoB"]["freqHz"] == sim._unselected_frequency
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
    assert public_main()["activeSlot"] == ("B" if scenario == "web-select" else "A")

    if scenario == "one-poll":
        sim._swap_selected_unselected()
    # Poll 2 of 2: for front-panel, this second full poll drops the A/B letters.
    await poll_pair()
    after = public_main()
    assert after["activeSlot"] == expected_letter
    if expected_letter is None:
        assert after["freqHz"] == sim._frequency
        assert after["unselectedVfo"]["freqHz"] == sim._unselected_frequency
        assert after["vfoA"]["freqHz"] is None
        assert after["vfoB"]["freqHz"] is None
        for slot in ("A", "B"):
            for leaf in ("freq_hz", "mode", "filter_num", "data_mode"):
                with pytest.raises(KeyError):
                    store.field(FieldPath.vfo_slot("0", slot, "freq_mode", leaf))
        for (active, other), (selected_value, other_value) in zip(
            relative_paths, before_pair, strict=True
        ):
            assert store.field(active).value == other_value
            assert store.field(other).value == selected_value
    if scenario == "absolute":
        assert after["vfoA"]["freqHz"] == sim._frequency
        assert after["vfoB"]["freqHz"] == sim._unselected_frequency
    if scenario in {"tx", "split"}:
        sim._ptt_state = False
        sim._split_on = False
        await radio.send_civ(0x1C, sub=0x00)
        await radio.send_civ(0x0F)
        await poll_pair()
        await poll_pair()
        assert public_main()["activeSlot"] == "A"
