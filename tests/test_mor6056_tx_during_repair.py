"""MOR-6056 A2: a transmission must never pay for the receive repair.

One rule in the session for every radio: a failed or missing RECEIVE leg
never stops, delays or closes a transmit leg that can work by itself.
Each test names its defect (D1 transmit refused after a failed round,
D2 ``acquire_tx`` waits for a running round, D3 a Yaesu power cycle does
not renew a spent budget). The rig is the one of
``tests/test_mor6056_real_power_cycle.py``: a real serial radio, the real
USB driver, the real reconnect machinery, on a fake sound card whose
stream opens this file refuses by kind — the capture side of the radio
codec gone while its output side stays healthy.

The transmit demand is the session call the web ``audio_start`` (tx)
handler makes — ``audio_session.acquire_tx("web")`` — with its release.
"""

import asyncio
from types import SimpleNamespace

import pytest
from test_mor6056_real_power_cycle import (
    _CABLE,
    _TONE_AFTER,
    _TONE_FAILED,
    _block,
    _expect_block,
    _inject_newest,
    _newest_rx_capture,
    _newest_tx_stream,
    _power_cycle_rig,
    _power_off,
    _power_on,
    _start_rig,
    _teardown,
    _wait_capture_back,
    _wait_link_down,
    _wait_link_up,
    _wait_tone,
    _ws_audio_start,
)
from test_serial_link_health import _patch_serial_monotonic

from rigplane.audio.backend import FakeAudioBackend
from rigplane.audio.bridge import AudioBridge
from rigplane.audio.session import AudioSessionState
from rigplane.audio.usb_driver import AudioCaptureOpenTimeoutError
from rigplane.testing.timing import virtual_clock
from rigplane.web.server import WebConfig, WebServer

_MIC_FRAME = b"\x27\x10" * 960  # the microphone's block
_MIC_FRAME_2 = b"\x27\x11" * 960


def _refuse_opens(rig, monkeypatch) -> set[str]:
    """Refuse stream opens on the radio codec by kind.

    A kind in the returned set fails its open — that side of the device
    is gone; the other kinds open as usual, so the capture can die while
    the output stays healthy (the split Windows devices).
    """
    backend = rig.backend
    refused: set[str] = set()

    def wrap(kind, original):
        def open_(device, **kwargs):
            if kind in refused:
                backend.open_attempts += 1
                raise AudioCaptureOpenTimeoutError(
                    f"test: {kind} on the radio codec refused"
                )
            return original(device, **kwargs)

        return open_

    for kind in ("open_rx", "open_tx", "open_duplex"):
        monkeypatch.setattr(backend, kind, wrap(kind, getattr(backend, kind)))
    return refused


async def _listening(clock, monkeypatch, personality) -> SimpleNamespace:
    """The rig connected, one web listener, block 1 heard."""
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio = rig.radio
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    rig.server, rig.writers = server, []
    rig.stop, rig.keepalive = None, None
    try:
        rig.stop, rig.keepalive = await _start_rig(rig, monkeypatch)
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        rig.reader, writer = await _ws_audio_start(server, rig.pump)
        rig.writers.append(writer)
        rig.session = radio.audio_session
        rig.old_capture = _newest_rx_capture(rig)
        await _inject_newest(rig, rig.pump, 1)
        await _expect_block(rig.reader, rig.pump, 1)
    except BaseException:
        await _teardown(rig, server, rig.writers, rig.stop, rig.keepalive)
        raise
    return rig


async def _dead_capture(rig, rounds: str) -> None:
    """The capture dies (CAT up) and the repair spends ``rounds``."""
    rig.refused.add("open_rx")
    if rounds == "all":
        await rig.pump.wait_for(
            lambda: rig.session.rx_restore_failed or None,
            description="the ONE rx_restore_failed",
            timeout=120.0,
        )
    else:
        repair = rig.session._rx_repair
        assert repair is not None
        await rig.pump.wait_for(
            lambda: repair._audio_silence_repair_attempts == 1 or None,
            description="the first round spent",
            timeout=120.0,
        )


async def _mic_on_the_output(rig, lease, frame: bytes) -> None:
    await rig.pump.finish(lease.push(frame), "the microphone frame")
    await rig.pump.wait_for(
        lambda: (frame in _newest_tx_stream(rig).written_frames) or None,
        description="the microphone on the radio's output",
        timeout=30.0,
    )
    assert rig.driver.tx_running, "the transmit leg is not up"


async def _released(rig) -> None:
    await rig.pump.wait_for(
        lambda: (not rig.session.tx_demand and not rig.driver.tx_running) or None,
        description="the release — no lease, no leg",
        timeout=30.0,
    )
    assert rig.session._tx_leases == []


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
@pytest.mark.parametrize("rounds", ["one", "all"])
async def test_d1_transmit_demand_after_a_failed_round_goes_up_on_its_own(
    clock, monkeypatch, personality, rounds
):
    """D1: after a failed receive round (one, and all three) the transmit
    demand of the web handler raises nothing and goes up on its own —
    the microphone frames reach the radio's output, receive is reported
    exactly as before, and the release leaves nothing behind."""
    rig = await _listening(clock, monkeypatch, personality)
    rig.refused = _refuse_opens(rig, monkeypatch)
    session = rig.session
    try:
        await _dead_capture(rig, rounds)
        assert not session._lock.locked()
        assert not session.bus.rx_active, "the capture reads live: not D1"

        lease = await rig.pump.finish(session.acquire_tx("web"), "the TX demand")
        assert session.tx_demand == 1
        await _mic_on_the_output(rig, lease, _MIC_FRAME)
        # Receive is reported exactly as before the demand.
        assert session.reported_state is AudioSessionState.RECOVERING
        assert session.rx_restore_failed is (rounds == "all")
        await _mic_on_the_output(rig, lease, _MIC_FRAME_2)

        await rig.pump.finish(lease.release(), "the release")
        await _released(rig)
        assert session.reported_state is AudioSessionState.RECOVERING

        if rounds == "one":
            # The capture returns while the budget still has rounds: the
            # next one is paid for and receive comes back by itself.
            rig.refused.clear()
            await _wait_capture_back(rig, rig.old_capture, "receive back by itself")
            await _inject_newest(rig, rig.pump, 2)
            await _expect_block(rig.reader, rig.pump, 2)
            assert not session.rx_restore_failed, "a failure was reported"
    finally:
        await _teardown(rig, rig.server, rig.writers, rig.stop, rig.keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_d1_the_bridge_keeps_its_own_output(clock, monkeypatch, personality):
    """D1 on the atomic order / after a close: a real ``AudioBridge``
    holds its lease, only the capture dies — the failed rounds must not
    close the working output, and the cable's tones keep reaching the
    radio; the capture's return carries the next tone."""
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, driver, pump = rig.radio, rig.driver, rig.pump
    session = radio.audio_session
    rig.refused = _refuse_opens(rig, monkeypatch)
    cable = FakeAudioBackend([_CABLE])
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        label="test-bridge",
        backend=cable,
    )
    stop, keepalive = None, None
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        await pump.finish(bridge.start(), "the bridge start")
        assert bridge._tx_enabled, "the bridge came up RX-only"
        assert driver.tx_running and driver.rx_running
        first = _newest_rx_capture(rig)
        await _inject_newest(rig, pump, 1)
        await pump.wait_for(
            lambda: (_block(1) in cable.tx_streams[0].written_frames) or None,
            description="receive sound on the cable",
        )

        # Only the capture dies; the repair spends its budget.
        rig.refused.add("open_rx")
        await pump.wait_for(
            lambda: session.rx_restore_failed or None,
            description="the ONE rx_restore_failed",
            timeout=120.0,
        )
        assert not session._lock.locked()
        cable.rx_streams[0].inject_frame(_TONE_FAILED)
        await _wait_tone(rig, _TONE_FAILED, "the tone on the radio's output")
        assert driver.tx_running, "the failed rounds closed the working output"
        assert bridge._tx_enabled, "the bridge switched itself to RX-only"

        # The capture returns; Retry carries the next tone.
        rig.refused.clear()
        assert await pump.finish(radio.retry_audio(), "retry_audio")
        await _wait_capture_back(rig, first)
        cable.rx_streams[0].inject_frame(_TONE_AFTER)
        await _wait_tone(rig, _TONE_AFTER, "the tone on the new stream")
        assert bridge._tx_enabled
    finally:
        rig.pump.slow = False
        try:
            await pump.finish(bridge.stop(), "bridge stop")
        finally:
            if stop is not None:
                stop.set()
            if rig.poller is not None:
                await rig.poller.stop()
            await pump.finish(radio.disconnect())


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_d2_acquire_tx_inside_a_slow_round_returns_at_once(
    clock, monkeypatch, personality
):
    """D2: a round sits in its device open behind a 6 s USB device-list
    read, holding the session lock; ``acquire_tx`` returns with no
    virtual time passing — the lease is demand at once — and the
    microphone reaches the output once the round is done."""
    rig = await _listening(clock, monkeypatch, personality)
    rig.refused = _refuse_opens(rig, monkeypatch)
    pump, session = rig.pump, rig.session
    try:
        pump.slow = True
        rig.refused.add("open_rx")
        await pump.wait_for(
            lambda: (
                (session._lock.locked() and pump._live_record() is not None) or None
            ),
            description="the round inside its device open, lock held",
            timeout=120.0,
        )

        t0 = clock()
        lease = await pump.finish(session.acquire_tx("web"), "the TX demand")
        assert clock() - t0 < 1.0, "the transmit demand waited for the repair round"
        assert session.tx_demand == 1 and lease in session._tx_leases

        await pump.wait_for(
            lambda: (not session._lock.locked()) or None,
            description="the round done",
            timeout=60.0,
        )
        await _mic_on_the_output(rig, lease, _MIC_FRAME)
        await pump.finish(lease.release(), "the release")
        await _released(rig)
    finally:
        await _teardown(rig, rig.server, rig.writers, rig.stop, rig.keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_a_missing_transmit_device_is_still_refused(
    clock, monkeypatch, personality
):
    """The transmit device itself gone (the whole codec): the transmit
    demand is refused as before — its error reaches the caller, no lease
    stays, no leg opens."""
    rig = await _listening(clock, monkeypatch, personality)
    rig.refused = _refuse_opens(rig, monkeypatch)
    try:
        rig.refused.update(("open_rx", "open_tx", "open_duplex"))
        await rig.pump.wait_for(
            lambda: rig.session.rx_restore_failed or None,
            description="the ONE rx_restore_failed",
            timeout=120.0,
        )
        with pytest.raises(RuntimeError):
            await rig.pump.finish(
                rig.session.acquire_tx("web"), "the refused TX demand"
            )
        assert rig.session.tx_demand == 0
        assert not rig.driver.tx_running
    finally:
        await _teardown(rig, rig.server, rig.writers, rig.stop, rig.keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_d3_power_cycle_renews_the_spent_budget(clock, monkeypatch, personality):
    """D3: three rounds spent with the link up, then the radio is
    switched off and on with a healthy sound card — receive comes back by
    itself, no Retry."""
    rig = await _listening(clock, monkeypatch, personality)
    backend, pump = rig.backend, rig.pump
    try:
        backend.set_radio_present(False)
        await pump.wait_for(
            lambda: rig.session.rx_restore_failed or None,
            description="the ONE rx_restore_failed",
            timeout=120.0,
        )

        await _power_off(rig)
        await _wait_link_down(rig)
        await pump.elapse(10.0)
        await _power_on(rig)
        await _wait_link_up(rig)
        await _wait_capture_back(rig, rig.old_capture)
        await _inject_newest(rig, pump, 2)
        await _expect_block(rig.reader, pump, 2)
        await pump.wait_for(
            lambda: (not rig.session.rx_restore_failed) or None,
            description="the failure cleared by the resumed frames",
            timeout=60.0,
        )
    finally:
        await _teardown(rig, rig.server, rig.writers, rig.stop, rig.keepalive)
