"""MOR-6056, work A: the real power cycle of a USB radio (FTX-1 bench log).

Bench log behind these tests (macOS, Core 3.6.8rc2, a browser listening all
the time): radio off 08:14:56, on 08:18:30, CAT open again 08:18:32 through
the poller's own reconnect (reopen attempt 47) — and receive audio never
came back. The audio stopped about 2 s BEFORE CAT reported the loss. The
earlier tests of this branch simulated the drop with the owner
``disconnect()`` + ``connect()`` pair; that is not the real path and is no
proof of recovery. Here the drop runs the REAL path instead:

- **Yaesu:** the real :class:`YaesuCatPoller` over the fake cable whose
  port disappears and returns — the poller's own ``_try_reconnect`` loop
  brings CAT back;
- **Icom USB:** the real CI-V link watchdog — nothing calls
  ``_declare_serial_link_down()`` by hand.

The fake backend behaves like the real PortAudio: with the device gone a
NEW open on it fails while the already-open capture keeps its ``running``
flag but delivers no frames; a returned device is visible to opens only
after ``refresh_devices()``, and the refresh declines while any stream is
open in the process (the real re-scan restarts PortAudio, which closes
every stream). New frames are fed ONLY into the newest stream object —
a test that feeds the old dead stream while ``rx_running`` is still true
proves nothing.

The pump below is the ``_Mor5889Pump`` discipline (see
test_web_usb_pairing_integration on the quarry branch), inlined so this
file stays self-contained: the fake slow reader blocks on a real
``threading.Event`` and the loop side settles every real PortAudio pool
job before each virtual step.
"""

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_serial_link_health import _Cable, _patch_serial_monotonic
from test_usb_pairing_macos import FTX_PORT, _inject_macos, _macos_session
from test_usb_pairing_windows import _inject_windows, _w1_session
from test_web_server import _close_ws, _ws_connect, _ws_recv_frame, _ws_send_text

from rigplane.audio import usb_driver
from rigplane.audio.backend import (
    RefreshingFakeAudioBackend,
)
from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.backends.yaesu_cat import transport as cat_transport
from rigplane.backends.yaesu_cat.poller import YaesuCatPoller
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.types import AudioCodec
from rigplane.profiles import get_radio_profile
from rigplane.testing.timing import await_until, virtual_clock
from rigplane.web.protocol import AUDIO_HEADER_SIZE, MSG_TYPE_AUDIO_RX
from rigplane.web.server import WebConfig, WebServer
from rigplane.ws import WS_OP_BINARY, WS_OP_TEXT
from rigplane_testkit.fixture_rows import read_cat_rows
from rigplane_testkit.yaesu.replay import RecordedCatAnswerTable

_RADIO_OFF_S = 210.0  # the bench log: off 08:14:56, on 08:18:30
_LATE_LISTENER_DELAY_S = 300.0  # the browser listener joined 08:23:50

_FTX1_CAT_PAIRS = (
    Path(__file__).resolve().parent / "fixtures" / "ftx1" / "cat_pairs.jsonl"
)

# The writes these tests send. The real radio answers a write with
# silence, and the bench recording holds reads only, so they are named.
_SILENT_WRITES = frozenset({b"TX0;", b"TX1;", b"FA014074000;"})

_RX_START = json.dumps(
    {"type": "audio_start", "direction": "rx", "preferred_rx_codec": "pcm16"}
)
_STEP_S = 0.05


class _BenchReplies(dict):
    """``_Cable.reply_overrides`` fed from the bench recording (MOR-6056).

    A read the recording holds gets the recorded answer. A read it does
    not hold is refused with ``?;``, the way the real FTX-1 refuses an
    unknown read — never silence: an unanswered query costs the transport
    a 1 s timeout, and enough of them read as a silent link. A write is
    answered with silence, as the real radio does. ``unknown_reads``
    collects every read that needed the ``?;`` fallback.
    """

    def __init__(self, table: RecordedCatAnswerTable) -> None:
        super().__init__()
        for request in table.requests():
            answer = table.lookup(request)
            if answer is not None and answer.reply is not None:
                self[request.encode("ascii")] = answer.reply.encode("ascii")
        self.unknown_reads: list[bytes] = []

    def get(self, key, default=None):
        if key in self:
            return super().get(key)
        if default is not None:
            return default
        if key in _SILENT_WRITES:
            return None
        self.unknown_reads.append(key)
        return b"?;"


def _bench_replies() -> _BenchReplies:
    table = RecordedCatAnswerTable.from_cat_pairs(read_cat_rows(_FTX1_CAT_PAIRS))
    replies = _BenchReplies(table)
    # The PTT read answers from the cable's own ``transmitting`` flag.
    del replies[b"TX;"]
    return replies


class _PowerCyclePump:
    """The one way these tests move virtual time.

    The fake slow USB-tree reader records its virtual start, signals entry
    and blocks on a ``threading.Event`` — it never polls the clock. The
    loop side settles every real PortAudio pool job before each virtual
    step and releases a blocked read exactly at its due second, so virtual
    time can never pass a read's start or due moment.
    """

    def __init__(self, clock, driver, read_duration=6.0):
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
            if self._blocked_records() or usb_driver.bounded_portaudio_pool.inflight:
                # Real worker threads are in flight (a blocked fake USB list
                # read or a PortAudio pool job): yield real time so they
                # progress. Everything else on this loop — the fake cable,
                # the websockets — is asyncio and needs no real sleep.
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


class _PowerCycleBackend(RefreshingFakeAudioBackend):
    """A refreshing fake whose radio codec can vanish and return.

    While the radio is gone a new open on its codec fails (the pairing no
    longer lists it); the already-open capture keeps ``running`` but the
    test simply stops injecting frames, exactly like the real capture of a
    powered-off USB codec. ``refresh_devices()`` declines while any stream
    is open — the real re-scan (``_open_streams.restart_if_idle``) would
    close every stream — and only a refresh makes the returned codec
    visible to opens again.
    """

    def __init__(self, devices):
        super().__init__(devices)
        self._radio_devices = tuple(
            device for device in self._devices if "USB Audio CODEC" in device.name
        )
        assert self._radio_devices, "the fake session carries no radio codec"
        self.radio_present = True
        self.refresh_declined = 0

    def set_radio_present(self, present: bool) -> None:
        self.radio_present = present
        if not present:
            gone = {device.id for device in self._radio_devices}
            self._devices = [d for d in self._devices if d.id not in gone]

    def open_rx(self, device, **kwargs):
        """Open as usual; a radio-codec capture then REFUSES frames while
        the device is gone — feeding the old dead stream while
        ``rx_running`` is still true is the trap this whole file guards
        against, so the fake makes it a loud error instead of a quiet
        pass."""
        stream = super().open_rx(device, **kwargs)
        if device in {d.id for d in self._radio_devices}:
            original = stream.inject_frame
            backend = self

            def guarded(frame, **kw):
                if not backend.radio_present:
                    raise OSError("test fed a capture whose device is gone")
                original(frame, **kw)

            stream.inject_frame = guarded
        return stream

    def refresh_devices(self) -> bool:
        self.refresh_devices_calls += 1
        if self.rx_streams or self.tx_streams or self.duplex_streams:
            self.refresh_declined += 1
            return False
        if self.radio_present:
            listed = {device.id for device in self._devices}
            self._devices.extend(
                device for device in self._radio_devices if device.id not in listed
            )
        return True


def _power_cycle_rig(personality, clock, monkeypatch):
    """A serial radio of *personality* on the fake cable, real USB driver,
    real reconnect machinery (poller for Yaesu, CI-V watchdog for Icom).
    """
    from rigplane.audio import _usb_raw_macos, _usb_raw_windows

    poller = None
    if personality == "icom":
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
        # The real watchdog, on a short retry backoff: a 3.5-minute outage
        # must not leave the return waiting out a capped backoff interval.
        radio._SERIAL_WATCHDOG_RETRY_S = 0.5
        radio._SERIAL_WATCHDOG_RETRY_MAX_S = 1.0
        driver = radio._serial_audio_driver
        pump = _PowerCyclePump(clock, driver, 6.0)
        monkeypatch.setattr(
            _usb_raw_windows,
            "read_raw_windows",
            pump.wrap_reader(_usb_raw_windows.read_raw_windows),
        )
    else:
        base, _ = _inject_macos(monkeypatch, _macos_session())
        backend = _PowerCycleBackend(base.list_devices())
        monkeypatch.setattr(
            usb_driver, "PortAudioBackend", lambda *args, **kwargs: backend
        )
        cable = _Cable("yaesu")
        # The cable answers like the real radio did on the bench
        # (tests/fixtures/ftx1/cat_pairs.jsonl), through the one recorded
        # answer table. An unanswered query costs the transport a 1 s
        # timeout, and a poll cycle of them reads as a silent link
        # (MOR-6056); a read the recording does not hold is refused with
        # ``?;`` instead, the way the real FTX-1 refuses it. The few
        # values the tests of this file rely on stay as they were; the
        # PTT read (``TX;``) stays off the table so the cable's own answer
        # follows its ``transmitting`` flag.
        cable.reply_overrides = _bench_replies()
        cable.reply_overrides.update(
            {
                b"FA;": b"FA014074000;",
                b"IF;": b"IF00000014074000+000000200003;",
                b"FB;": b"FB014074000;",
                b"MD0;": b"MD02;",
                b"MD1;": b"MD12;",
            }
        )
        monkeypatch.setattr(cat_transport, "open_serial_port", cable.open)
        radio = YaesuCatRadio(device=FTX_PORT, profile="ftx1")
        driver = radio._audio_driver
        pump = _PowerCyclePump(clock, driver, 6.0)
        monkeypatch.setattr(
            _usb_raw_macos,
            "read_raw_macos",
            pump.wrap_reader(_usb_raw_macos.read_raw_macos),
        )
        poller = YaesuCatPoller(radio)

    driver._monotonic = clock
    # One time base (MOR-607): the session liveness watchdog and the bus RX
    # heartbeat share the virtual clock.
    session = radio.audio_session
    session._monotonic = clock
    session._bus._monotonic = clock
    return SimpleNamespace(
        radio=radio,
        driver=driver,
        backend=backend,
        cable=cable,
        pump=pump,
        poller=poller,
    )


async def _civ_keepalive(radio, stop: asyncio.Event) -> None:
    """CI-V read traffic for the real watchdog, the web poller's stand-in.

    One frequency read every 0.4 virtual seconds; a dead cable turns the
    reads into the timeout evidence the watchdog's link-down rule eats.
    """
    while not stop.is_set():
        try:
            await radio._send_civ_raw(b"\xfe\xfe\x94\xe0\x03\xfd", wait_response=True)
        except Exception:
            pass
        await asyncio.sleep(0.4)


async def _power_off(rig) -> None:
    """Radio off: the CAT port and the USB audio codec vanish together."""
    rig.cable.present = False
    rig.backend.set_radio_present(False)


async def _power_on(rig) -> None:
    rig.backend.set_radio_present(True)
    rig.cable.present = True


def _block(n: int) -> bytes:
    """Numbered PCM block *n*; numbering starts at 1 (0 is all-zeros)."""
    return n.to_bytes(2, "little") * 960


async def _expect_format(reader, pump) -> None:
    async def collect():
        while True:
            opcode, payload = await _ws_recv_frame(reader, timeout=3600.0)
            if opcode != WS_OP_TEXT:
                continue
            message = json.loads(payload)
            assert message["type"] != "error", message
            if message["type"] == "audio_format":
                return

    task = asyncio.create_task(collect())
    try:
        await pump.wait_for(
            lambda: task.done() or None, description="the audio_format answer"
        )
        await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _expect_block(reader, pump, n: int) -> None:
    """The next binary frame on *reader* is block *n* — and nothing older."""
    expected = _block(n)

    async def collect():
        while True:
            opcode, payload = await _ws_recv_frame(reader, timeout=3600.0)
            if opcode == WS_OP_BINARY:
                assert payload[0] == MSG_TYPE_AUDIO_RX
                assert payload[AUDIO_HEADER_SIZE:] == expected
                return

    task = asyncio.create_task(collect())
    try:
        await pump.wait_for(
            lambda: task.done() or None, description=f"block {n} on the wire"
        )
        await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _inject(backend, pump, n: int) -> None:
    backend.rx_streams[-1].inject_frame(_block(n))
    await pump.elapse(0.05, f"block {n} delivery")


async def _ws_audio_start(server, pump):
    reader, writer, _ = await _ws_connect("127.0.0.1", server.port, "/api/v1/audio")
    await _ws_send_text(writer, _RX_START)
    await _expect_format(reader, pump)
    return reader, writer


async def _start_rig(rig, monkeypatch):
    """Connect, start the poller (Yaesu) and the CI-V keepalive (Icom)."""
    radio = rig.radio
    await rig.pump.finish(radio.connect())
    assert radio.connected
    if rig.poller is not None:
        await rig.poller.start()
    stop = asyncio.Event()
    keepalive = None
    if rig.poller is None:
        keepalive = asyncio.create_task(_civ_keepalive(radio, stop))
    return stop, keepalive


async def _teardown(rig, server, writers, stop=None, keepalive=None):
    rig.pump.slow = False
    rig.pump.release_all()
    if stop is not None:
        stop.set()
    if keepalive is not None:
        keepalive.cancel()
        await asyncio.gather(keepalive, return_exceptions=True)
    try:
        if rig.poller is not None:
            await rig.poller.stop()
        for writer in writers:
            await _close_ws(writer)
        await await_until(
            lambda: usb_driver.bounded_portaudio_pool.inflight == 0,
            description="the PortAudio worker pool draining",
        )
    finally:
        try:
            await server.stop()
        finally:
            await rig.pump.finish(rig.radio.disconnect())


async def _wait_link_down(rig):
    """The real reconnect machinery noticing the dead link."""
    await rig.pump.wait_for(
        lambda: (not rig.radio.connected) or None,
        description="the link loss seen by the poller/watchdog",
        timeout=60.0,
    )


async def _wait_link_up(rig):
    await rig.pump.wait_for(
        lambda: rig.radio.connected or None,
        description="the link back through the real reconnect path",
        timeout=60.0,
    )


async def _wait_audio_back(rig, old_stream=None):
    """Receive audio back by itself — on a NEW capture when *old_stream*
    is given. ``driver.rx_running`` alone is no proof: the dead capture of
    a powered-off radio keeps the flag until the frame verdict closes it,
    and a wait that accepts the flag can race the close and re-open."""
    driver, backend = rig.driver, rig.backend
    await rig.pump.wait_for(
        lambda: (
            (
                driver.rx_running
                and (old_stream is None or backend.rx_streams[-1] is not old_stream)
            )
            or None
        ),
        description="receive audio back by itself",
        timeout=60.0,
    )


async def _feed_blocks(rig, stop: asyncio.Event, count: list[int]) -> None:
    """Inject the next numbered block into the newest capture every 0.5
    virtual seconds while *stop* is clear — a capture that keeps
    delivering, as a healthy USB codec does while CAT is silent."""
    while not stop.is_set():
        await asyncio.sleep(1.0)
        if stop.is_set():
            return
        count.append(count[-1] + 1)
        rig.backend.rx_streams[-1].inject_frame(_block(count[-1]))


async def _read_blocks(reader, numbers: list[int]) -> None:
    """Append the block number of every binary audio frame as it arrives
    (concurrently: a reader that comes at the end would stall the sender
    on socket backpressure)."""
    while True:
        opcode, payload = await _ws_recv_frame(reader, timeout=3600.0)
        if opcode != WS_OP_BINARY:
            continue
        assert payload[0] == MSG_TYPE_AUDIO_RX
        block = payload[AUDIO_HEADER_SIZE:]
        assert len(block) == 1920 and block == block[:2] * 960
        numbers.append(int.from_bytes(block[:2], "little"))


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu"])  # Icom USB is A2 (MOR-6056)
@pytest.mark.parametrize("fault", ["port_gone", "no_reply"])
async def test_control_lost_audio_alive_keeps_the_same_stream(
    clock, monkeypatch, personality, fault
):
    """Matrix (i): control lost for 60 s, audio alive — same stream, every block.

    The CAT side goes away for 60 s — ``port_gone``: writes fail and the
    reopen is refused; ``no_reply``: the port stays open and answers
    nothing — while the USB capture keeps delivering frames (separate CAT
    and audio interfaces, a wrong baud rate, a CAT hiccup). Nothing may
    touch the capture at the loss: the SAME stream object stays open from
    before the loss to after the return, every block reaches the listener
    exactly once and in order, and no device re-scan is even attempted.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, driver, backend = rig.radio, rig.driver, rig.backend
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writers = []
    stop, keepalive = None, None
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer = await _ws_audio_start(server, rig.pump)
        writers.append(writer)
        old_stream = backend.rx_streams[-1]
        assert len(backend.rx_streams) == 1 and driver.rx_running

        count = [0]
        numbers: list[int] = []
        reading = asyncio.create_task(_read_blocks(reader, numbers))
        feeding = asyncio.Event()
        feeder = asyncio.create_task(_feed_blocks(rig, feeding, count))
        try:
            await clock.elapse(10.0)  # before the loss

            # Control lost; the codec stays.
            if fault == "port_gone":
                rig.cable.present = False
            else:
                rig.cable.respond = False
            await _wait_link_down(rig)
            assert driver.rx_running, "the loss closed a healthy capture"
            await clock.elapse(60.0)  # during
            assert driver.rx_running, "the outage closed a healthy capture"
            assert backend.rx_streams == [old_stream]

            # Control back.
            if fault == "port_gone":
                rig.cable.present = True
            else:
                rig.cable.respond = True
            await _wait_link_up(rig)
            # After: frames keep coming, as they do for a healthy codec.
            await clock.elapse(10.0)
            assert driver.rx_running, "the return closed a healthy capture"
            assert backend.rx_streams == [old_stream], "the return reopened it"
            assert backend.refresh_devices_calls == 0
            assert radio.audio_session.rx_demand == 1
        finally:
            feeding.set()
            # The feeder sleeps on the VIRTUAL clock: a bare ``await`` of it
            # parks the main task, and nobody moves the clock any more.
            feeder.cancel()
            await asyncio.gather(feeder, return_exceptions=True)
            await clock.elapse(1.0)  # the last blocks reach the listener
            reading.cancel()
            (result,) = await asyncio.gather(reading, return_exceptions=True)
        if isinstance(result, BaseException) and not isinstance(
            result, asyncio.CancelledError
        ):
            raise result
        assert numbers == list(range(1, count[-1] + 1))
        if fault == "port_gone":
            assert rig.cable.opens >= 2  # the CAT side really reconnected
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu"])  # Icom USB is A2 (MOR-6056)
async def test_power_cycle_held_web_listener_recovers(clock, monkeypatch, personality):
    """Matrix (ii)+(v): the bench timeline with a web listener that stays.

    RX runs; the radio is off for 3.5 minutes (the CAT port and the USB
    codec both gone); the radio returns. Audio must come back BY ITSELF
    through the real reconnect path — nothing is closed at the loss; the
    frames decide at the return and the dead capture is closed and
    re-opened — and a web listener joining 5 minutes later gets the live
    blocks too: every block once, no old block.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, driver, backend, pump = rig.radio, rig.driver, rig.backend, rig.pump
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writers = []
    stop, keepalive = None, None
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer = await _ws_audio_start(server, pump)
        writers.append(writer)
        assert driver.rx_running
        assert radio.audio_session.rx_demand == 1
        old_stream = backend.rx_streams[-1]
        await _inject(backend, pump, 1)
        await _expect_block(reader, pump, 1)

        # Radio off 08:14:56. MOR-6056: nothing is closed at the loss, on
        # either family — a silent CAT says nothing about a healthy USB
        # capture; the frames decide at the return. The demand stays held.
        await _power_off(rig)
        await _wait_link_down(rig)
        assert driver.rx_running, "the loss touched the audio capture"
        assert radio.audio_session.rx_demand == 1
        await clock.elapse(_RADIO_OFF_S)

        # Radio on 08:18:30: CAT returns through the real reconnect path
        # and audio comes back by itself — no new listener, no client
        # retry. The reopened capture is a NEW stream, not the dead one.
        await _power_on(rig)
        await _wait_link_up(rig)
        await _wait_audio_back(rig, old_stream)
        assert backend.rx_streams[-1] is not old_stream
        assert radio.audio_session.rx_demand == 1

        # The first block after the return reaches the held listener; it is
        # block 2, not a replayed pre-outage block.
        await _inject(backend, pump, 2)
        await _expect_block(reader, pump, 2)

        # 08:23:50 — a browser listener joins five minutes later and gets
        # the live blocks; the first listener still gets every block once.
        await clock.elapse(_LATE_LISTENER_DELAY_S)
        late_reader, late_writer = await _ws_audio_start(server, pump)
        writers.append(late_writer)
        await _inject(backend, pump, 3)
        await _expect_block(reader, pump, 3)
        await _expect_block(late_reader, pump, 3)
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu"])  # Icom USB is A2 (MOR-6056)
async def test_audio_dies_after_control_recovers(clock, monkeypatch, personality):
    """Matrix (iii): audio stops AFTER control is already lost.

    The CAT port goes first; the USB codec keeps delivering for another
    10 virtual seconds (the capture outlives the control link); then the
    codec dies too. The return must still bring audio back by itself:
    at the return the heartbeat is stale, so the frame verdict closes
    the dead capture and re-opens it — a NEW stream, the next block
    delivered once. Every block fed BEFORE the codec died reaches the
    listener exactly once and in order — a reader that only asks at the
    end would read the oldest queued block and mistake it for the new
    stream's first one.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, driver, backend, pump = rig.radio, rig.driver, rig.backend, rig.pump
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writers = []
    stop, keepalive = None, None
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer = await _ws_audio_start(server, pump)
        writers.append(writer)
        assert driver.rx_running
        old_stream = backend.rx_streams[-1]

        count = [0]
        numbers: list[int] = []
        reading = asyncio.create_task(_read_blocks(reader, numbers))
        feeding = asyncio.Event()
        feeder = asyncio.create_task(_feed_blocks(rig, feeding, count))
        try:
            # CAT lost; audio keeps flowing for 10 s afterwards.
            rig.cable.present = False
            await _wait_link_down(rig)
            assert driver.rx_running, "the loss closed a healthy capture"
            await clock.elapse(10.0)
            assert backend.rx_streams == [old_stream]

            # Now the codec dies too.
            feeding.set()
            # The feeder sleeps on the VIRTUAL clock: a bare ``await`` of it
            # parks the main task, and nobody moves the clock any more.
            feeder.cancel()
            await asyncio.gather(feeder, return_exceptions=True)
            rig.backend.set_radio_present(False)
            await clock.elapse(30.0)

            # Both return; audio comes back by itself on a NEW stream.
            await _power_on(rig)
            await _wait_link_up(rig)
            await _wait_audio_back(rig, old_stream)
            assert backend.rx_streams[-1] is not old_stream
            n = count[-1] + 1
            await _inject(backend, pump, n)
            # Every pre-outage block once and in order, then the first
            # block of the new stream.
            await pump.wait_for(
                lambda: len(numbers) >= n or None,
                description=f"block {n} on the wire",
            )
        finally:
            reading.cancel()
            (result,) = await asyncio.gather(reading, return_exceptions=True)
        if isinstance(result, BaseException) and not isinstance(
            result, asyncio.CancelledError
        ):
            raise result
        assert numbers == list(range(1, n + 1))
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu"])  # Icom USB is A2 (MOR-6056)
@pytest.mark.parametrize("off_s", [1.0, 2.0])
async def test_short_power_blink_recovers(clock, monkeypatch, personality, off_s):
    """Matrix (iv): the radio is off for 1 s / 2 s and comes back.

    The outage is shorter than the liveness window: CAT may not even
    declare the loss before the port is back, but the USB capture died
    with the radio. Audio must still come back by itself — the silence
    watchdog finds the frameless capture and the repair round closes and
    re-opens it (a NEW stream), whether or not CAT ever noticed.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, driver, backend, pump = rig.radio, rig.driver, rig.backend, rig.pump
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writers = []
    stop, keepalive = None, None
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer = await _ws_audio_start(server, pump)
        writers.append(writer)
        assert driver.rx_running
        old_stream = backend.rx_streams[-1]
        await _inject(backend, pump, 1)
        await _expect_block(reader, pump, 1)

        await _power_off(rig)
        await clock.elapse(off_s)
        await _power_on(rig)

        await _wait_audio_back(rig, old_stream)
        assert backend.rx_streams[-1] is not old_stream
        assert radio.audio_session.rx_demand == 1
        await _inject(backend, pump, 2)
        await _expect_block(reader, pump, 2)
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu"])  # Icom USB is A2 (MOR-6056)
@pytest.mark.parametrize("slow", [False, True])
async def test_codec_only_death_recovers(clock, monkeypatch, personality, slow):
    """Only the codec dies (CAT alive), gone for 2 s — fast and slow list.

    The USB codec vanishes for 2 virtual seconds while the CAT link stays
    healthy; the device-list read runs fast or takes 6 virtual seconds.
    Audio comes back by itself on a NEW stream and the next block is
    delivered exactly once (MOR-6056 rule 2: the watchdog offers the
    repair on every tick while RECOVERING).
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, backend, pump = rig.radio, rig.backend, rig.pump
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writers = []
    stop, keepalive = None, None
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer = await _ws_audio_start(server, pump)
        writers.append(writer)
        old_stream = backend.rx_streams[-1]
        await _inject(backend, pump, 1)
        await _expect_block(reader, pump, 1)

        # Only the codec dies, CAT alive; the list read fast or slow (6 s).
        pump.slow = slow
        backend.set_radio_present(False)
        await clock.elapse(2.0)
        backend.set_radio_present(True)

        await _wait_audio_back(rig, old_stream)
        assert backend.rx_streams[-1] is not old_stream
        assert radio.connected, "the codec death touched the CAT link"
        assert radio.audio_session.rx_demand == 1
        await _inject(backend, pump, 2)
        await _expect_block(reader, pump, 2)
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu"])  # Icom USB is A2 (MOR-6056)
async def test_cat_silent_and_codec_dead_both_return(clock, monkeypatch, personality):
    """CAT stops answering (port open) and the codec dies; both return.

    No reopen: the port stays open the whole time (``cable.opens == 1``).
    The silence seen during the link loss is not forgotten — once the
    link answers again the per-tick offer starts the repair and audio
    comes back by itself on a NEW stream (MOR-6056 rule 2).
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, backend, pump = rig.radio, rig.backend, rig.pump
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writers = []
    stop, keepalive = None, None
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer = await _ws_audio_start(server, pump)
        writers.append(writer)
        old_stream = backend.rx_streams[-1]
        await _inject(backend, pump, 1)
        await _expect_block(reader, pump, 1)

        # The port stays open but answers nothing; the codec dies too.
        rig.cable.respond = False
        backend.set_radio_present(False)
        await _wait_link_down(rig)
        await clock.elapse(10.0)

        # Both return, without a reopen.
        rig.cable.respond = True
        backend.set_radio_present(True)
        await _wait_link_up(rig)
        assert rig.cable.opens == 1, "a silent port was reopened"

        await _wait_audio_back(rig, old_stream)
        assert backend.rx_streams[-1] is not old_stream
        assert radio.audio_session.rx_demand == 1
        await _inject(backend, pump, 2)
        await _expect_block(reader, pump, 2)
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu"])  # Icom USB is A2 (MOR-6056)
async def test_codec_never_returns_one_failure_then_retry(
    clock, monkeypatch, personality
):
    """The codec never returns: ONE failure, no more attempts, then Retry.

    The bounded repair exhausts its budget against the dead codec and
    reports ONE ``rx_restore_failed``; for 120 virtual seconds after it no
    attempt runs (the per-tick offer is refused on the spent budget).
    When the codec returns, ``retry_audio()`` brings the audio back on a
    NEW stream (MOR-6056: the budget stays).
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, backend, pump = rig.radio, rig.backend, rig.pump
    session = radio.audio_session
    events = []
    session.add_listener(events.append)
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writers = []
    stop, keepalive = None, None
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer = await _ws_audio_start(server, pump)
        writers.append(writer)
        old_stream = backend.rx_streams[-1]
        await _inject(backend, pump, 1)
        await _expect_block(reader, pump, 1)

        # The codec dies and never returns.
        backend.set_radio_present(False)
        await pump.wait_for(
            lambda: session.rx_restore_failed or None,
            description="the ONE rx_restore_failed",
            timeout=120.0,
        )
        failures = [e for e in events if e.reason == "rx_restore_failed"]
        assert len(failures) == 1, events
        streams_after_failure = len(backend.rx_streams)

        # 120 virtual seconds: no further attempt, no second failure.
        await clock.elapse(120.0)
        assert [e for e in events if e.reason == "rx_restore_failed"] == failures
        assert len(backend.rx_streams) == streams_after_failure
        assert session._rx_repair is not None
        assert session._rx_repair._audio_silence_repair_task is None
        assert session.rx_restore_failed

        # The codec returns; the user's Retry brings the audio back.
        backend.set_radio_present(True)
        assert await pump.finish(radio.retry_audio(), "retry_audio")
        await _wait_audio_back(rig, old_stream)
        assert backend.rx_streams[-1] is not old_stream
        await _inject(backend, pump, 2)
        await _expect_block(reader, pump, 2)
        await pump.wait_for(
            lambda: (not session.rx_restore_failed) or None,
            description="the failure cleared by the resumed frames",
            timeout=60.0,
        )
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu"])  # Icom USB is A2 (MOR-6056)
async def test_link_silent_after_the_third_attempt_still_one_failure(
    clock, monkeypatch, personality
):
    """The budget ends on a silent link: still ONE failure, no fourth try.

    The codec dies and never returns. The three attempts are spent and
    the task waits for frames before it reports the failure — and in that
    wait the cable stops answering (the port stays, no reopen). The task
    then ends without a word. When the link answers again, the watchdog's
    per-tick offer must not refuse for ever on the spent budget: it is
    the same episode and no failure was recorded, so the failure is
    reported — exactly once, no fourth new stream, and nothing more for
    120 virtual seconds (MOR-6056).
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, backend, pump = rig.radio, rig.backend, rig.pump
    session = radio.audio_session
    repair = session._rx_repair
    events = []
    session.add_listener(events.append)
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writers = []
    stop, keepalive = None, None
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer = await _ws_audio_start(server, pump)
        writers.append(writer)
        await _inject(backend, pump, 1)
        await _expect_block(reader, pump, 1)

        # The codec dies and never returns; the attempts are spent. Every
        # USB device-list read now takes 6 virtual seconds, so each
        # attempt's device open sits in the slow reader.
        pump.slow = True
        backend.set_radio_present(False)
        await pump.wait_for(
            lambda: repair._audio_silence_repair_attempts == 2 or None,
            description="the second attempt spent",
            timeout=90.0,
        )
        torn = repair._audio_silence_repair_teardown_completed
        await pump.wait_for(
            lambda: repair._audio_silence_repair_teardown_completed != torn or None,
            description="the third attempt's teardown",
            timeout=60.0,
        )
        # The third attempt sits in its device open. NOW the cable stops
        # answering; the port stays. The open is let finish half a second
        # later: the attempt completes on the link that is still up, and
        # the link reads silent in the task's wait for frames after it.
        rig.cable.respond = False
        await pump.wait_for(
            lambda: pump._live_record() is not None,
            description="the third attempt inside its device open",
            timeout=10.0,
        )
        await pump.elapse(0.5)
        pump.release_all()
        await pump.wait_for(
            lambda: repair._audio_silence_repair_attempts == 3 or None,
            description="the third attempt spent",
            timeout=60.0,
        )
        await _wait_link_down(rig)
        await pump.wait_for(
            lambda: repair._audio_silence_repair_task is None or None,
            description="the spent task ending on the silent link",
            timeout=30.0,
        )
        assert not session.rx_restore_failed, "the task ended without a word"

        # 10 virtual seconds of silence, then the link answers again.
        await clock.elapse(10.0)
        rig.cable.respond = True
        await _wait_link_up(rig)
        assert rig.cable.opens == 1, "a silent port was reopened"

        # The ONE failure.
        await pump.wait_for(
            lambda: session.rx_restore_failed or None,
            description="the ONE rx_restore_failed",
            timeout=60.0,
        )
        failures = [e for e in events if e.reason == "rx_restore_failed"]
        assert len(failures) == 1, events
        streams_after_failure = len(backend.rx_streams)

        # 120 virtual seconds: no fourth attempt, no second failure.
        await clock.elapse(120.0)
        assert [e for e in events if e.reason == "rx_restore_failed"] == failures
        assert len(backend.rx_streams) == streams_after_failure
        assert repair._audio_silence_repair_attempts == 3, "a fourth attempt ran"
        assert repair._audio_silence_repair_task is None
        assert session.rx_restore_failed
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu"])  # Icom USB is A2 (MOR-6056)
async def test_healthy_cable_stays_healthy_120s(clock, monkeypatch, personality):
    """The fake cable answers like the real radio: no flapping link.

    Every read of the poller's fast, medium and slow loops is answered —
    from the bench recording, or with the real radio's ``?;`` — so none
    costs the 1 s timeout that read as a silent link. The link is watched
    for the WHOLE 120 virtual seconds, not only at the end: sampled every
    0.5 s it never drops, no query stays unanswered and no reconnect
    happens — the precondition every list-wait and repair test of this
    file stands on (MOR-6056).
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio = rig.radio
    replies = rig.cable.reply_overrides
    stop, keepalive = None, None
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        connected = []
        for _ in range(240):
            await rig.pump.elapse(0.5)
            connected.append(radio.connected)
        down_at = [i * 0.5 for i, up in enumerate(connected) if not up]
        assert not down_at, f"a healthy cable read as a silent link at {down_at} s"
        assert not replies.unknown_reads, replies.unknown_reads
        assert rig.cable.opens == 1, "a healthy cable saw a reconnect"
    finally:
        await _teardown(rig, server, [], stop, keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu"])  # Icom USB is A2 (MOR-6056)
async def test_two_power_cycles_off_again_during_restart(
    clock, monkeypatch, personality
):
    """Matrix (vi): two power cycles in a row; off again mid-restart.

    The restart machinery must survive the radio dying again while the
    re-establish is in flight and still bring audio back on the final
    return.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, backend, pump = rig.radio, rig.backend, rig.pump
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writers = []
    stop, keepalive = None, None
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer = await _ws_audio_start(server, pump)
        writers.append(writer)
        await _inject(backend, pump, 1)
        await _expect_block(reader, pump, 1)

        # First cycle.
        old_stream = backend.rx_streams[-1]
        await _power_off(rig)
        await _wait_link_down(rig)
        assert rig.driver.rx_running  # MOR-6056: nothing closes at the loss
        await clock.elapse(30.0)
        await _power_on(rig)
        await _wait_link_up(rig)
        await _wait_audio_back(rig, old_stream)
        await _inject(backend, pump, 2)
        await _expect_block(reader, pump, 2)

        # Second cycle, and the radio dies again while the restart is in
        # flight: back off within the same virtual second the link returns.
        old_stream = backend.rx_streams[-1]
        await _power_off(rig)
        await _wait_link_down(rig)
        assert rig.driver.rx_running  # MOR-6056: nothing closes at the loss
        await clock.elapse(20.0)
        await _power_on(rig)
        await _power_off(rig)
        await clock.elapse(20.0)
        await _power_on(rig)
        await _wait_link_up(rig)
        await _wait_audio_back(rig, old_stream)
        assert radio.audio_session.rx_demand == 1
        await _inject(backend, pump, 3)
        await _expect_block(reader, pump, 3)
    finally:
        await _teardown(rig, server, writers, stop, keepalive)
