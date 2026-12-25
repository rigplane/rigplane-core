"""A front-panel VFO selection must not leave a false A/B binding in web state."""

from __future__ import annotations

import pytest

from rigplane.commands import parse_civ_frame
from rigplane.core.acquisition_scheduler import (
    AcquisitionScheduler,
    StateFreshnessService,
)
from rigplane.core.types import CivFrame
from rigplane.runtime.radio import IcomRadio
from rigplane.web.radio_poller import CommandQueue, RadioPoller, SelectVfo
from rigplane.web.runtime_helpers import build_public_state_payload_from_snapshot
from rigplane_testkit.icom import MockIcomRadio


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-7300", "IC-705"])
async def test_front_panel_vfo_b_selection_is_reflected_in_published_state(
    model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    radio = IcomRadio("127.0.0.1", model=model)
    sim = MockIcomRadio(radio_addr=radio.profile.civ_addr, vfo_ab=True)
    sim._unselected_mode = 0x00  # LSB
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

    async def receive(reply: CivFrame) -> None:
        await radio._civ_runtime._route_civ_frame(reply, generation=radio._civ_epoch)

    async def exchange(
        frame: bytes, *, wait_response: bool = True, **_kwargs: object
    ) -> CivFrame | None:
        body = frame[4:-1]
        sent.append(body)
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

    await radio.send_civ(0x1C, sub=0x00)  # Observe RX before selecting A.
    await poller._execute(SelectVfo("A"))
    assert b"\x07\x00" in sent
    before = build_public_state_payload_from_snapshot(
        store.snapshot(), radio=radio, receiver_count=1
    )["main"]
    assert before["activeSlot"] == "A"
    assert before["vfoA"]["freqHz"] == 14_074_000
    assert before["vfoB"]["freqHz"] == 7_074_000

    sent.clear()
    # Change the simulator's front-panel selection without injecting a CAT write.
    sim._swap_selected_unselected()
    sim._selected_vfo_letter = "B"

    freshness.tick()
    await poller._send_query()
    assert {b"\x25\x01", b"\x26\x01"} <= set(sent)
    vfo_writes = {b"\x07", b"\x07\x00", b"\x07\x01", b"\x07\xa0", b"\x07\xb0"}
    assert vfo_writes.isdisjoint(sent)
    for reply in pending_replies:
        await receive(reply)

    after = build_public_state_payload_from_snapshot(
        store.snapshot(), radio=radio, receiver_count=1
    )["main"]
    assert (after["freqHz"], after["mode"]) == (7_074_000, "LSB")
    other = after["unselectedVfo"]
    assert (other["freqHz"], other["mode"]) == (14_074_000, "USB")
    binding = (
        after["activeSlot"],
        after["vfoA"]["freqHz"],
        after["vfoB"]["freqHz"],
    )
    # When the two relative reads cannot establish the letter, leave it unknown.
    assert binding in (("B", 14_074_000, 7_074_000), (None, None, None))
