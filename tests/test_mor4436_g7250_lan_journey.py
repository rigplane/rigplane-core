"""MOR-4436 T1 journey: production LAN client vs the wfview-mode simulator.

One end-to-end pass of the recorded Xiegu G7250 "wfview" network mode
(MOR-4436): the production LAN client built from the real G7250 profile
(``rigs/g7250.toml``) through the normal ``create_radio`` /
``LanBackendConfig`` path, against ``MockIcomRadio`` with the wfview
knobs on (``radio_addr=0xA0``, ``substream_discovery="ping"``,
``write_confirmation="echo"``, ``lan_civ_echo=False``,
``ignored_civ_commands={(0x05, None)}``, ``model_id=b"\\xa0"`` — the
recorded ``19 00`` answer): connect, initial frequency read, frequency
write (``05`` is ignored by the simulator, so only the profile's ``25 00``
write can move it), read-back on the client and on the simulator, RX audio frames at
the client's audio callback, clean disconnect. Bounded by the virtual
clock, paced to real time step by step; the one wait that is pure real
time is the loopback delivery of already-sent RX frames into the client
callback.

Every await that talks to the radio runs through :func:`_bounded`, which
drives the virtual clock until the step finishes or a virtual deadline
passes — a missing reply fails fast with a clear
``AssertionError`` instead of hanging on a frozen clock.
``@pytest.mark.timeout`` stays only as a last-resort guard.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

import pytest

from rigplane.backends.config import LanBackendConfig
from rigplane.backends.factory import create_radio
from rigplane.radio import IcomRadio
from rigplane.testing.timing import VirtualClock, _real_poll_delay, await_until

from rigplane_testkit.icom import MockIcomRadio

T = TypeVar("T")


async def _bounded(
    clock: VirtualClock,
    step: str,
    coro: Coroutine[Any, Any, T],
    budget_s: float,
    granule_s: float = 0.1,
) -> T:
    """Drive ``clock`` until ``coro`` finishes or ``budget_s`` virtual seconds pass.

    The coroutine runs as a task while the clock advances in ``granule_s``
    steps (each :meth:`VirtualClock.elapse` fires every timer on the way and
    settles loop callbacks, so real localhost I/O interleaves with timer
    progress). Awaiting the task directly would freeze on a missing reply:
    its internal timeouts run on this clock and nothing else moves it. On
    success the task's own result (or exception) is returned (or raised);
    only an exhausted budget raises
    ``AssertionError("<step> did not finish within N virtual s")``. Budget
    exhaustion — or an :meth:`VirtualClock.elapse` failure — cancels the step
    task and awaits it (suppressing ``CancelledError``) before raising, so no
    radio operation keeps running into teardown.

    Each clock step also costs its length in REAL time (MOR-5539, the same
    pacing as ``testkit/test_ic7300_air_capture.py``: ``_pump_clock``). The
    radio's replies are real loopback datagrams: handing one to the client's
    socket is the kernel's own asynchronous step, and a loaded WSL2 host
    takes hundreds of loop turns for it. A free-running driver spends a
    handful of turns per step, so the client's own 2 s response windows
    (``login response timed out``, ``CI-V response timed out``) lapsed in
    a few real milliseconds while the reply was still in the kernel. While
    the driver waits, the loop keeps serving I/O; virtual time does not.
    """
    task = asyncio.create_task(coro)
    spent = 0.0
    try:
        while not task.done():
            if spent >= budget_s:
                break
            step_s = min(granule_s, budget_s - spent)
            await clock.elapse(step_s)
            await _real_poll_delay(step_s)
            spent += granule_s
        if task.done():
            return task.result()
    except BaseException:  # noqa: BLE001 — must free the orphaned step task
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        raise
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    raise AssertionError(f"{step} did not finish within {budget_s:g} virtual s")


@pytest.mark.timeout(120)
async def test_g7250_wfview_lan_journey(
    virtual_clock: VirtualClock,
) -> None:
    """The G7250 LAN journey over the wfview-mode simulator (MOR-4436)."""
    sim = MockIcomRadio(
        radio_addr=0xA0,
        substream_discovery="ping",
        write_confirmation="echo",
        lan_civ_echo=False,
        ignored_civ_commands={(0x05, None)},
        enable_audio=True,
    )
    sim.model_id = b"\xa0"  # recorded 19 00 answer (MOR-4436)
    radio: IcomRadio | None = None
    cleanup_error: BaseException | None = None
    try:
        await sim.start()
        radio = create_radio(
            LanBackendConfig(
                host="127.0.0.1",
                port=sim.control_port,
                username="testuser",
                password="testpass",
                # No radio_addr: it must come from the G7250 profile (L3),
                # as in a real user's config.
                model="G7250",
            )
        )
        assert isinstance(radio, IcomRadio)

        await _bounded(virtual_clock, "connect", radio.connect(), 60.0)
        assert radio.connected

        initial = await _bounded(
            virtual_clock, "get_freq", radio.get_freq(bypass_cache=True), 30.0
        )
        assert initial == sim._frequency  # noqa: SLF001

        await _bounded(virtual_clock, "set_freq", radio.set_freq(7_138_000), 30.0)
        read_back = await _bounded(
            virtual_clock,
            "read-back get_freq",
            radio.get_freq(bypass_cache=True),
            30.0,
        )
        assert read_back == 7_138_000
        assert sim._frequency == 7_138_000  # noqa: SLF001

        sub = await _bounded(
            virtual_clock,
            "subscribe_rx",
            radio.audio_session.subscribe_rx("mor4436-journey"),
            30.0,
        )
        try:
            await virtual_clock.elapse(2.0)
            # Two virtual seconds of bursts are already sent by now; only
            # real loopback delivery into the client callback is
            # outstanding, so await the first frame on real time instead
            # of assuming one settle was enough (MOR-4214: the immediate
            # drain saw nothing under xdist load).
            frames = 0

            def _drain_available() -> bool:
                nonlocal frames
                while True:
                    try:
                        packet = sub.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if packet is None:
                        break
                    frames += 1
                return frames > 0

            assert await await_until(
                _drain_available,
                timeout=5.0,
                description="RX audio frames at the client callback",
            ), "no RX audio reached the client callback"
        finally:
            await _bounded(virtual_clock, "sub.release", sub.release(), 10.0)

        await _bounded(virtual_clock, "disconnect", radio.disconnect(), 10.0)
        assert not radio.connected
    finally:
        # Never leak a radio (LeakedRadioError at teardown): disconnect any
        # instantiated radio, connected or only partially so — disconnect()
        # is idempotent. A cleanup disconnect that fails must not mask the
        # original failure, so it is re-raised only when the journey passed.
        if radio is not None:
            try:
                await _bounded(virtual_clock, "disconnect", radio.disconnect(), 10.0)
            except BaseException as exc:  # noqa: BLE001
                cleanup_error = exc
        await sim.stop()
    if cleanup_error is not None:
        raise cleanup_error
