"""MOR-6056 PR 2: the serial reconnect never waits for the USB list read.

Measures, in virtual time, how long the reconnect takes until the radio is
usable again — link up, commands accepted (the identity gate's round-trip
through the cable) — while the OS device-list read still runs (6 s and
25 s), and pins that control comes back first: no audio work runs in the
reconnect's path, the radio is usable before the audio repair's list read
is entered and stays usable while that read is blocked on its worker.
Audio follows afterwards through the session's repair loop (the same
mechanism test_mor6056_real_power_cycle pins end to end).

The harness is the ``_Mor5889Pump`` shape from test_web_usb_pairing_integration
(trimmed to what the measurement needs) over the bench-answer cable of
test_mor6056_real_power_cycle. An earlier revision of this file measured the
pre-branch revision e54c220158 with its own cable; the harness there was
tied to that revision, not reused.
"""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from test_mor6056_real_power_cycle import _bench_replies
from test_serial_link_health import _Cable, _patch_serial_monotonic
from test_usb_pairing_macos import FTX_PORT, _inject_macos, _macos_session

from rigplane.audio import usb_driver
from rigplane.backends.yaesu_cat import transport as cat_transport
from rigplane.backends.yaesu_cat.poller import YaesuCatPoller
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.testing.timing import await_until, virtual_clock

_STEP_S = 0.05
_READ_DURATIONS_S = (6.0, 25.0)


class _ReconnectTimePump:
    """The ``_Mor5889Pump`` discipline, trimmed to what the measurement needs.

    The fake slow reader records its virtual start, signals entry and
    blocks on a ``threading.Event`` — it never polls the clock. The loop
    side settles every real PortAudio pool job before each virtual step and
    releases a blocked read exactly at its due second, so virtual time can
    never pass a read's start or due moment.
    """

    def __init__(self, clock, driver, read_duration):
        self.clock = clock
        self._driver = driver
        self.read_duration = read_duration
        self.slow = False
        self.reads: list[SimpleNamespace] = []
        self._reads_lock = threading.Lock()

    def wrap_reader(self, fast_read):
        def read(timeout_s, **kwargs):
            if not self.slow:
                return fast_read(timeout_s, **kwargs)
            started = self.clock()
            record = SimpleNamespace(
                started=started,
                due=started + self.read_duration,
                entered=threading.Event(),
                release=threading.Event(),
                ended=None,
            )
            with self._reads_lock:
                self.reads.append(record)
            record.entered.set()
            record.release.wait()
            return fast_read(timeout_s, **kwargs)

        return read

    def release_all(self):
        with self._reads_lock:
            records = list(self.reads)
        for record in records:
            record.release.set()

    def _in_flight_read(self):
        with self._driver._usb_tree_lock:
            read = self._driver._usb_tree_read
        if read is None or read.future.done():
            return None
        return read

    def _live_record(self):
        with self._reads_lock:
            record = self.reads[-1] if self.reads else None
        if (
            record is not None
            and record.entered.is_set()
            and not record.release.is_set()
        ):
            return record
        return None

    def _blocked_records(self):
        with self._reads_lock:
            return [
                record
                for record in self.reads
                if record.entered.is_set() and not record.release.is_set()
            ]

    async def _settle_pool(self, description=""):
        pool = usb_driver.bounded_portaudio_pool
        while True:
            read = self._in_flight_read()
            if read is not None:
                await await_until(
                    lambda: self._live_record() is not None or read.future.done(),
                    timeout=60.0,
                    description="the in-flight USB tree read entering the fake"
                    f" reader ({description})",
                )
            await await_until(
                lambda: pool.inflight <= len(self._blocked_records()),
                timeout=60.0,
                description=f"the PortAudio worker pool settling ({description})",
            )
            await self.clock.elapse(0)
            read = self._in_flight_read()
            if pool.inflight <= len(self._blocked_records()) and (
                read is None or self._live_record() is not None
            ):
                return

    async def elapse(self, delta, description=""):
        clock = self.clock
        target = clock() + delta
        while True:
            await self._settle_pool(description)
            read = self._in_flight_read()
            record = self._live_record() if read is not None else None
            if record is not None and clock() >= record.due:
                record.release.set()
                await await_until(
                    read.future.done,
                    timeout=60.0,
                    description=f"the due USB tree read finishing ({description})",
                )
                record.ended = clock()
                await clock.elapse(0)
                continue
            remaining = target - clock()
            if remaining <= 0:
                await clock.elapse(0)
                return
            step = min(_STEP_S, remaining)
            if record is not None:
                step = min(step, record.due - clock())
            await clock.elapse(step)

    async def wait_for(self, condition, description, timeout=30.0):
        deadline = time.monotonic() + timeout
        released = 0.0
        while True:
            value = condition()
            if value:
                return value
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"timed out after {timeout}s and {released:g}s of released "
                    f"virtual time waiting for {description}"
                )
            before = self.clock()
            await self.elapse(_STEP_S, description)
            released += self.clock() - before
            time.sleep(0.01)
            await asyncio.sleep(0)

    async def finish(self, operation, description=None):
        name = (
            description
            or getattr(operation, "__name__", None)
            or type(operation).__name__
        )
        task = asyncio.create_task(operation)
        try:
            for _ in range(100):
                await self.elapse(0, name)
                if task.done():
                    return task.result()
                await self.elapse(0.1, name)
            pytest.fail(f"{name} did not complete in 10 virtual seconds")
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _reconnect_rig(personality, clock, monkeypatch, read_duration):
    """A serial radio of *personality* on the fake cable, real USB driver,
    real reconnect machinery (poller for Yaesu, CI-V watchdog for Icom).

    The same shape as ``_mor5889_rig`` (this branch), built from pieces
    that already exist on e54c220158 so the identical file measures both
    revisions. Once ``pump.slow`` is engaged, every USB tree read finishes
    *read_duration* virtual seconds after it started.
    """
    from rigplane.audio import _usb_raw_macos

    poller = None
    if personality == "yaesu":
        backend, _ = _inject_macos(monkeypatch, _macos_session())
        monkeypatch.setattr(
            usb_driver, "PortAudioBackend", lambda *args, **kwargs: backend
        )
        cable = _Cable("yaesu")
        # Answered like the real radio (the bench recording, ``?;`` for
        # the rest): an unanswered read costs the transport a 1 s timeout
        # and reads as a silent link — this test watches the link for
        # seconds after the return, so every read must be answered.
        cable.reply_overrides = _bench_replies()
        cable.reply_overrides.update(
            {
                b"FA;": b"FA014074000;",
                b"IF;": b"IF00000014074000+000000200003;",
                b"FB;": b"FB014074000;",
                b"MD0;": b"MD02;",
                b"MD1;": b"MD12;",
                b"SM0;": b"SM0080;",
                b"SM1;": b"SM1080;",
                b"SH0;": b"SH0003;",
            }
        )
        monkeypatch.setattr(cat_transport, "open_serial_port", cable.open)
        driver = usb_driver.UsbAudioDriver(
            backend=backend, serial_port=FTX_PORT, monotonic=clock
        )
        radio = YaesuCatRadio(device=FTX_PORT, audio_driver=driver)
        pump = _ReconnectTimePump(clock, driver, read_duration)
        monkeypatch.setattr(
            _usb_raw_macos,
            "read_raw_macos",
            pump.wrap_reader(_usb_raw_macos.read_raw_macos),
        )
        poller = YaesuCatPoller(radio)

        async def link_down():
            # The real path: the CAT port disappears under a running
            # poller; the owner disconnect/connect pair is not it.
            await poller.start()
            cable.present = False
            await pump.wait_for(
                lambda: (not radio.connected) or None,
                "the poller seeing the CAT port go",
            )

        async def link_return():
            # Only hand the port back. The poller reconnects in its own
            # tasks, and the main task's ``pump.wait_for(usable)`` observes
            # the link coming up: a SECOND concurrent pump.wait_for here
            # parks this task on the bare ``asyncio.sleep(0)`` in
            # wait_for's tail, which re-queues into ``loop._ready`` on
            # every settle turn of the main task's elapse — the loop then
            # never goes quiet (MOR-6056: the "endless task" was THIS
            # test-side waiter, not product code).
            cable.present = True
    else:
        from rigplane.audio import _usb_raw_windows
        from test_mor6056_real_power_cycle import (
            _PowerCycleBackend,
            _civ_keepalive,
        )
        from test_usb_pairing_windows import _inject_windows, _w1_session

        from rigplane.backends.ic7300 import Ic7300SerialRadio
        from rigplane.backends.icom7610.drivers.serial_civ_link import (
            SerialCivLink,
        )
        from rigplane.core.types import AudioCodec
        from rigplane.profiles import get_radio_profile

        base, _ = _inject_windows(monkeypatch, _w1_session())
        backend = _PowerCycleBackend(base.list_devices())
        monkeypatch.setattr(
            usb_driver, "PortAudioBackend", lambda *args, **kwargs: backend
        )
        cable = _Cable("icom")
        link = SerialCivLink(
            device="COM3",
            open_serial_connection=cable.open,
            require_optional_deps=False,
        )
        radio = Ic7300SerialRadio(
            device="COM3",
            profile=get_radio_profile("IC-7300"),
            audio_codec=AudioCodec.PCM_1CH_16BIT,
            civ_link=link,
            _enumerate_serial_ports_fn=lambda: [],
        )
        # The real watchdog, on a short retry backoff: an outage must not
        # leave the return waiting out a capped backoff interval.
        radio._SERIAL_WATCHDOG_RETRY_S = 0.5
        radio._SERIAL_WATCHDOG_RETRY_MAX_S = 1.0
        driver = radio._serial_audio_driver
        pump = _ReconnectTimePump(clock, driver, read_duration)
        monkeypatch.setattr(
            _usb_raw_windows,
            "read_raw_windows",
            pump.wrap_reader(_usb_raw_windows.read_raw_windows),
        )
        keepalive_stop = asyncio.Event()
        keepalive: dict[str, asyncio.Task] = {}

        async def link_down():
            # The real path: the CI-V keepalive turns the dead port into
            # the timeout evidence the watchdog's link-down rule eats; the
            # watchdog itself declares the loss.
            keepalive["task"] = asyncio.create_task(
                _civ_keepalive(radio, keepalive_stop)
            )
            cable.present = False
            await pump.wait_for(
                lambda: (not radio.connected) or None,
                "the watchdog seeing the CI-V port go",
            )

        async def link_return():
            # Only hand the port back — the watchdog's soft_reconnect
            # does the rest (see link_return's note on the Yaesu side).
            cable.present = True

    driver._monotonic = clock
    # One time base (MOR-607): the session liveness watchdog and the bus RX
    # heartbeat share the virtual clock.
    session = radio.audio_session
    session._monotonic = clock
    session._bus._monotonic = clock
    return SimpleNamespace(
        radio=radio,
        driver=driver,
        pump=pump,
        cable=cable,
        link_down=link_down,
        link_return=link_return,
        poller=poller,
        keepalive=keepalive if personality == "icom" else None,
        keepalive_stop=keepalive_stop if personality == "icom" else None,
    )


@virtual_clock
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
@pytest.mark.parametrize("read_duration", _READ_DURATIONS_S)
async def test_reconnect_usable_while_the_list_read_still_runs(
    clock, monkeypatch, personality, read_duration
):
    """Control comes back first, audio afterwards — the pin.

    With RX demand held across the drop, NO audio work runs in the
    reconnect's path before the link is usable (MOR-6056, one mechanism):
    the re-establish — the session's own, under its lock — runs in the
    reconnect's TAIL (Icom) respectively in the silence watchdog's repair
    round the first tick after the link is back (Yaesu). That re-open
    starts a USB device-list read of *read_duration* virtual seconds. The
    radio is usable (link up, commands answered) with nothing of the kind
    entered, stays usable while the read is blocked on its worker —
    control keeps flowing for seconds into it — and audio follows when
    the read ends. The numbers are printed for the e54c220158 comparison:
    ``usable_s`` (port back → usable), ``read_started_s`` (port back →
    the list read entered), ``audio_s`` (port back → the new capture).
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _reconnect_rig(personality, clock, monkeypatch, read_duration)
    radio, driver, pump = rig.radio, rig.driver, rig.pump
    backend = driver._backend
    try:
        await pump.finish(radio.connect())
        assert radio.connected
        await pump.finish(radio.audio_session.subscribe_rx("measure"))
        assert driver.rx_running
        old_stream = backend.rx_streams[-1]

        pump.slow = True
        await rig.link_down()
        assert not radio.connected

        t0 = clock()
        task = asyncio.create_task(rig.link_return())

        def usable():
            if not radio.connected:
                return None
            return clock() - t0

        usable_s = await pump.wait_for(usable, "the radio usable again")
        await pump.wait_for(lambda: task.done() or None, "the reconnect call returning")
        await task
        returned_s = clock() - t0
        assert radio.connected

        # The return's list read: entered on a usable radio, never before
        # the port returned.
        record = await pump.wait_for(pump._live_record, "the audio repair's list read")
        assert radio.connected
        assert record.started >= t0
        read_started_s = record.started - t0

        # The pin: the read is blocked on its worker and control flows
        # anyway — the link stays up, no reconnect, for the first seconds
        # of the read (a direct query would race the keepalive/poller on
        # the fake cable, so the link itself is the witness).
        t_cmd = clock()
        for _ in range(3):
            await pump.elapse(1.0, "control during the list read")
            assert radio.connected, "control dropped while the read ran"
            assert pump._live_record() is record, "the read was over too soon"
        assert clock() - t_cmd >= 3.0

        # Audio follows when the read ends: a NEW capture, running.
        await pump.wait_for(
            lambda: (
                (driver.rx_running and backend.rx_streams[-1] is not old_stream) or None
            ),
            "audio back after the list read",
        )
        audio_s = clock() - t0
        assert audio_s >= record.due - t0, "audio came back before the read ended"
        assert radio.connected, "control dropped in the read"
        # Yaesu keeps one open CAT port across the silence; Icom's
        # watchdog re-opens the session it disconnected at the loss.
        assert rig.cable.opens == (2 if personality == "icom" else 1)
        print(
            f"RECONNECT-TIME personality={personality} read_s={read_duration:g} "
            f"usable_s={usable_s:.3f} returned_s={returned_s:.3f} "
            f"read_started_s={read_started_s:.3f} audio_s={audio_s:.3f}"
        )

        # The reconnect never waited for the read: usable long before it
        # ended, and control flowing all through it.
        assert usable_s < read_duration
    finally:
        pump.slow = False
        pump.release_all()
        try:
            if rig.poller is not None:
                await rig.poller.stop()
            if rig.keepalive_stop is not None:
                rig.keepalive_stop.set()
            if rig.keepalive:
                task = rig.keepalive.get("task")
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            await await_until(
                lambda: usb_driver.bounded_portaudio_pool.inflight == 0,
                description="the PortAudio worker pool draining",
            )
        finally:
            await pump.finish(radio.disconnect())
