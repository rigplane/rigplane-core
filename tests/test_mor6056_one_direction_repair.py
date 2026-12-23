"""The seam of MOR-6056 (USB repair) and MOR-6241 (one direction each).

The repair of MOR-6056 closes a capture the frames proved dead and opens
a fresh one; MOR-6241 lets each direction of the radio's sound card be
found, or refused, on its own. Together: a card that comes back with
only one side must restore that side through the repair, and the missing
side must refuse only its own starts, with its own typed refusal.

The rigs are the ones of ``tests/test_mor6056_tx_during_repair.py`` — a
real serial radio (Yaesu on macOS, serial Icom on Windows), the real USB
driver and the real session on a fake sound card — and their helpers are
imported, not copied. What this file models in the fake backend is the
OS device list itself: the card's entries vanish from the list, and a
returned side becomes visible to opens only after a device re-scan
(``refresh_devices``), exactly as with the real PortAudio re-scan, which
restarts PortAudio and therefore declines while any stream is open in
the process (the ``_PowerCycleBackend.refresh_devices`` rule). The
pending side is what the OS would list after the re-scan; the visible
list is what an open sees before it.
"""

from dataclasses import replace

import pytest
from test_mor6056_real_power_cycle import (
    _expect_block,
    _inject_newest,
    _newest_rx_capture,
    _newest_tx_stream,
    _wait_capture_back,
    _ws_audio_start,
)
from test_mor6056_tx_during_repair import (
    _MIC_FRAME,
    _MIC_FRAME_2,
    _close,
    _listening,
    _mic_on_the_output,
    _released,
)
from test_web_server import _close_ws

from rigplane.audio.usb_driver import (
    AudioDeviceSelectionError,
    classify_audio_start_failure,
)
from rigplane.testing.timing import virtual_clock


class _Card:
    """The radio card's entries in the fake's device list, by direction.

    ``capture``/``playback`` are the one-direction listings of the card's
    devices (for the Yaesu's one duplex device, the same entry with the
    other direction's channels gone); ``duplex`` is its full listing.
    ``pending`` is what the next successful re-scan will make visible.
    """

    def __init__(self, rig) -> None:
        backend = rig.backend
        by_id = {int(info.id): info for info in backend.list_devices()}
        rx = rig.driver.selected_rx_device
        tx = rig.driver.selected_tx_device
        assert rx is not None and tx is not None
        rx_info, tx_info = by_id[rx.index], by_id[tx.index]
        self.rx_index, self.tx_index = rx.index, tx.index
        self.ids = {rx.index, tx.index}
        self.capture = replace(
            rx_info, input_channels=rx_info.input_channels or 2, output_channels=0
        )
        self.playback = replace(
            tx_info, input_channels=0, output_channels=tx_info.output_channels or 2
        )
        self.duplex = (
            replace(
                rx_info,
                input_channels=rx_info.input_channels or tx_info.input_channels or 2,
                output_channels=rx_info.output_channels or tx_info.output_channels or 2,
            )
            if rx.index == tx.index
            else None
        )
        self.pending: list = []
        self._install_refresh(rig)

    def _install_refresh(self, rig) -> None:
        """The re-scan, as the real one decides it: it runs only while no
        stream is open in the process, and it makes the pending listing —
        the card as the OS now reports it — visible to opens, replacing
        the card's stale entries."""
        backend, card = rig.backend, self

        def refresh_devices() -> bool:
            backend.refresh_devices_calls += 1
            if any(
                stream.running
                for stream in (
                    *backend.rx_streams,
                    *backend.tx_streams,
                    *backend.duplex_streams,
                )
            ):
                backend.refresh_declined += 1
                return False
            backend._devices = [
                info for info in backend._devices if int(info.id) not in card.ids
            ] + list(card.pending)
            return True

        backend.refresh_devices = refresh_devices

    def vanish(self, rig) -> None:
        """The whole card goes: nothing listed, nothing a re-scan finds."""
        backend = rig.backend
        self.pending = []
        backend._devices = [
            info for info in backend._devices if int(info.id) not in self.ids
        ]

    def back(self, *, capture: bool, playback: bool) -> None:
        """One or both sides are back at the OS: the next re-scan lists
        exactly these, and no open sees them before that re-scan."""
        self.pending = [
            info
            for wanted, info in ((capture, self.capture), (playback, self.playback))
            if wanted
        ]


async def _one_round_spent(rig) -> None:
    """The silence is declared and the first repair round has failed."""
    repair = rig.session._rx_repair
    assert repair is not None
    await rig.pump.wait_for(
        lambda: repair._audio_silence_repair_attempts == 1 or None,
        description="the first repair round spent",
        timeout=120.0,
    )


async def _capture_only_back(rig, card: _Card) -> None:
    """Receive back by the repair on a fresh capture, the card listing
    only its capture side, without a Retry."""
    old = _newest_rx_capture(rig)
    card.back(capture=True, playback=False)
    await _wait_capture_back(rig, old, "receive back on the capture side only")
    await _inject_newest(rig, rig.pump, 2)
    await _expect_block(rig.reader, rig.pump, 2)
    session = rig.session
    assert not session.rx_restore_failed, "a failure was reported"
    assert rig.driver.rx_running
    assert rig.driver.selected_rx_device.index == card.rx_index
    assert rig.driver.selected_tx_device is None, "a playback device was found"


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_1_receive_returns_on_the_capture_side_only(
    clock, monkeypatch, personality
):
    """Case 1: the card vanishes whole, one round fails, then only its
    capture side is listed again — receive comes back by the repair, on
    a fresh capture, with no Retry and no failure left reported."""
    rig = await _listening(clock, monkeypatch, personality)
    retries: list[str] = []
    original_retry_audio = rig.radio.retry_audio

    async def counted_retry_audio(*args, **kwargs):
        retries.append("retry_audio")
        return await original_retry_audio(*args, **kwargs)

    monkeypatch.setattr(rig.radio, "retry_audio", counted_retry_audio)
    card = _Card(rig)
    card.vanish(rig)
    try:
        await _one_round_spent(rig)
        await _capture_only_back(rig, card)
        assert retries == [], "receive came back only after a Retry"
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
@pytest.mark.parametrize("owner", ["web", "audio-bridge"])
async def test_2_receive_returns_with_a_held_tx_lease_playback_missing(
    clock, monkeypatch, personality, owner
):
    """Case 2: as case 1 with a transmit lease held the whole time (the
    browser's, and the bridge's). The missing playback device does not
    cost the round; afterwards a frame of the lease leaves receive
    running and the transmit refusal the caller gets is the typed
    tx-only one."""
    rig = await _listening(clock, monkeypatch, personality)
    session, pump = rig.session, rig.pump
    card = _Card(rig)
    try:
        lease = await pump.finish(session.acquire_tx(owner), "the held lease")
        assert rig.driver.tx_running
        card.vanish(rig)
        await _one_round_spent(rig)
        await _capture_only_back(rig, card)
        assert session.tx_demand == 1 and lease in session._tx_leases
        assert not rig.driver.tx_running, "a transmit leg without a device"
        # The frame below is pushed after the episode: while the session
        # still reports the restoration, a frame that cannot reach the
        # radio is dropped, never raised (TxLease.push), so the typed
        # refusal is owed only once the resumed frames have settled it.
        await pump.wait_for(
            lambda: (not session._restoring()) or None,
            description="the restoration settled by the resumed frames",
            timeout=30.0,
        )

        with pytest.raises(AudioDeviceSelectionError) as raised:
            await pump.finish(lease.push(_MIC_FRAME), "the lease's frame")
        detail = classify_audio_start_failure(raised.value)
        assert detail.missing_direction == "tx", detail
        assert detail.detail_reason == "topology_mismatch", detail
        assert rig.driver.rx_running, "the refused frame disturbed receive"
        await _inject_newest(rig, pump, 3)
        await _expect_block(rig.reader, pump, 3)

        await pump.finish(lease.release(), "the release")
        await _released(rig)
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_3_a_new_press_after_case_1_is_refused_for_transmit_only(
    clock, monkeypatch, personality
):
    """Case 3: after case 1, a new press is refused for transmit only,
    with the typed refusal, and receive goes on without a new open."""
    rig = await _listening(clock, monkeypatch, personality)
    session, pump = rig.session, rig.pump
    card = _Card(rig)
    card.vanish(rig)
    try:
        await _one_round_spent(rig)
        await _capture_only_back(rig, card)
        capture = _newest_rx_capture(rig)
        opens = len(rig.backend.capture_log)

        with pytest.raises(AudioDeviceSelectionError) as raised:
            await pump.finish(session.acquire_tx("web"), "the refused press")
        detail = classify_audio_start_failure(raised.value)
        assert detail.missing_direction == "tx", detail
        assert session.tx_demand == 0 and not rig.driver.tx_running
        assert _newest_rx_capture(rig) is capture, "receive was re-opened"
        assert len(rig.backend.capture_log) == opens, "a new stream was opened"
        await _inject_newest(rig, pump, 3)
        await _expect_block(rig.reader, pump, 3)
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_4_the_playback_side_back_is_read_once_receive_is_off(
    clock, monkeypatch, personality
):
    """Case 4: the playback side is listed again later. What re-reads the
    list is the driver's own re-scan after a failed start
    (``refresh_devices``); it declines while a stream is open, so with
    receive running the press is still refused, and the press works only
    once receive is off and the re-scan can run."""
    rig = await _listening(clock, monkeypatch, personality)
    session, pump, backend = rig.session, rig.pump, rig.backend
    card = _Card(rig)
    card.vanish(rig)
    try:
        await _one_round_spent(rig)
        await _capture_only_back(rig, card)

        # The playback side returns at the OS; no open sees it yet. For
        # the Yaesu's one device the returned card is the full duplex
        # listing again; the split Icom devices keep their own entries.
        if card.duplex is not None:
            card.pending = [card.duplex]
        else:
            card.back(capture=True, playback=True)
        declined = backend.refresh_declined
        with pytest.raises(AudioDeviceSelectionError) as raised:
            await pump.finish(session.acquire_tx("web"), "the press, receive on")
        assert classify_audio_start_failure(raised.value).missing_direction == "tx"
        assert backend.refresh_declined > declined, "the re-scan did not decline"
        assert not rig.driver.tx_running

        # Receive off: the listener leaves and every stream closes.
        writer = rig.writer
        rig.writers.remove(writer)
        await _close_ws(writer)
        await pump.wait_for(
            lambda: (session.rx_demand == 0 and not rig.driver.rx_running) or None,
            description="receive off, no stream open",
            timeout=30.0,
        )

        # The press: the first start still finds no playback, the re-scan
        # now runs and lists it, and the retried start opens the leg.
        lease = await pump.finish(session.acquire_tx("web"), "the press, receive off")
        await pump.finish(lease.push(_MIC_FRAME), "the microphone frame")
        await pump.wait_for(
            lambda: (
                _MIC_FRAME in getattr(_newest_tx_stream(rig), "written_frames", ())
                or None
            ),
            description="the microphone on the radio's output",
            timeout=30.0,
        )
        assert rig.driver.tx_running
        await pump.finish(lease.release(), "the release")
        await _released(rig)

        # Receive joins the returned card again and delivers.
        rig.reader, rig.writer = await _ws_audio_start(rig.server, pump)
        rig.writers.append(rig.writer)
        await _inject_newest(rig, pump, 3)
        await _expect_block(rig.reader, pump, 3)
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_5_only_the_playback_side_back_spends_the_budget_tx_works(
    clock, monkeypatch, personality
):
    """Case 5: only the playback side comes back. Receive is refused
    with its own typed reason, the repair budget is spent, exactly one
    failure is reported — and a press still transmits."""
    rig = await _listening(clock, monkeypatch, personality)
    session, pump = rig.session, rig.pump
    events: list = []
    session.add_listener(events.append)
    card = _Card(rig)
    card.vanish(rig)
    try:
        await _one_round_spent(rig)
        card.back(capture=False, playback=True)
        await pump.wait_for(
            lambda: session.rx_restore_failed or None,
            description="the ONE rx_restore_failed",
            timeout=120.0,
        )
        repair = session._rx_repair
        assert repair is not None
        assert repair._audio_silence_repair_attempts == 3, "the budget not spent"
        failures = [e for e in events if e.reason == "rx_restore_failed"]
        assert len(failures) == 1, events
        assert not rig.driver.rx_running

        with pytest.raises(AudioDeviceSelectionError) as raised:
            await pump.finish(
                rig.driver._select_devices_bounded(direction="rx"),
                "the receive selection",
            )
        detail = classify_audio_start_failure(raised.value)
        assert detail.missing_direction == "rx", detail
        assert detail.detail_reason == "topology_mismatch", detail
        assert rig.driver.selected_rx_device is None
        assert rig.driver.selected_tx_device.index == card.tx_index

        lease = await pump.finish(session.acquire_tx("web"), "the press")
        assert rig.driver.tx_running, "the press did not transmit"
        await _mic_on_the_output(rig, lease, _MIC_FRAME_2)
        await pump.finish(lease.release(), "the release")
        await _released(rig)
        assert len([e for e in events if e.reason == "rx_restore_failed"]) == 1
    finally:
        await _close(rig)
