"""MOR-6056, work A2: a listener joining while RECOVERING, the radio
transmitting and the bus WITHOUT a stream.

The repair closes the dead capture and its re-open FAILS: the bus has no
stream (``bus.rx_active`` False) and the session stays RECOVERING. A
transmission pressed there parks the repair, and a listener arrives (the
call the web relay makes, ``subscribe_rx``). There is nothing to join:
the subscribe runs the ordinary recover path of the released version,
which re-opens the stream itself and RAISES when that fails — it never
returns a subscription whose inner iterator is inactive (that iterator
ends at once, the web audio relay exits and the tab stays silent for
good, even after the repair).
"""

import pytest
from test_audio_session_health import _TIMEOUT, _ManualClock, _clocked_session
from test_mor6056_recovering_truth import _PACKET, _RepairableDeadDuplexRadio

from rigplane.audio.session import AudioSession, AudioSessionState
from rigplane.testing.timing import await_until


class _ReopenRefusableRadio(_RepairableDeadDuplexRadio):
    """The dead capture's re-open answers as the test says."""

    def __init__(self) -> None:
        super().__init__()
        self.refuse_opens = False

    async def start_rx(self, callback, *, jitter_depth: int | None = None) -> None:
        if self.refuse_opens:
            raise RuntimeError("the codec is gone")
        await super().start_rx(callback, jitter_depth=jitter_depth)


async def _transmitting_over_a_streamless_bus():
    """RECOVERING while the radio transmits, the bus without a stream."""
    radio = _ReopenRefusableRadio()
    clock = _ManualClock()
    session: AudioSession = _clocked_session(radio, clock)
    events: list[str] = []
    session.add_listener(lambda event: events.append(event.reason))
    held = await session.subscribe_rx("held")
    assert radio.opens == ["rx"] and session.bus.rx_active

    # No frame comes and the radio transmits: RECOVERING, the repair
    # offered and waiting for the release.
    radio.transmitting = True
    clock.advance(2 * _TIMEOUT)
    assert await await_until(lambda: session.state is AudioSessionState.RECOVERING)
    assert await await_until(lambda: session.rx_repair_running), (
        "the repair was not offered"
    )

    # The end state of a repair round whose re-open failed: the dead
    # capture closed (the bus primitive the recover converge uses), the
    # bus without a stream.
    assert await session.bus.close_dead_rx()
    assert radio.closed == 1 and not radio.rx_open
    assert not session.bus.rx_active
    return radio, session, held, events


async def test_join_without_a_stream_reopens_and_returns_an_active_subscription() -> None:
    """The re-open works: the subscription is active, hears the next frame,
    and the ordinary recover path reported it (``rx_reopened``)."""
    radio, session, held, events = await _transmitting_over_a_streamless_bus()
    try:
        opens_before = len(radio.opens)

        joined = await session.subscribe_rx("tab")

        assert joined._inner.active, "an inactive subscription was returned"
        assert session.rx_demand == 2 and session.bus.rx_active
        assert radio.opens[opens_before:] == ["rx"], radio.opens
        assert events[-1] == "rx_reopened", events
        assert session.state is AudioSessionState.RX_ONLY

        # The next frame reaches BOTH listeners.
        radio.rx_callback(_PACKET)
        assert joined.get_nowait() is not None
        assert held.get_nowait() is not None
        await joined.release()
    finally:
        await session._rx_repair.cancel()
        await held.release()
    assert session.rx_demand == 0


async def test_join_without_a_stream_raises_and_leaves_the_demand() -> None:
    """The re-open fails: ``subscribe_rx`` raises and the demand is as it
    was — the held listener only, nothing leaked; the repair parked on the
    transmission is still the one to bring the sound back."""
    radio, session, held, events = await _transmitting_over_a_streamless_bus()
    try:
        radio.refuse_opens = True

        with pytest.raises(RuntimeError):
            await session.subscribe_rx("tab")

        assert session.rx_demand == 1
        assert session.bus.subscriber_count == 1
        assert held._inner.active
        assert not session.bus.rx_active
        assert radio.opens == ["rx"] and radio.closed == 1
        assert "rx_reopened" not in events

        # The release comes: the parked repair re-opens the stream by
        # itself and the held listener hears the next frame.
        radio.refuse_opens = False
        radio.transmitting = False
        assert await await_until(lambda: session.bus.rx_active), (
            "the parked repair never re-opened the stream"
        )
        radio.rx_callback(_PACKET)
        assert held.get_nowait() is not None
    finally:
        await session._rx_repair.cancel()
        await held.release()
    assert session.rx_demand == 0
