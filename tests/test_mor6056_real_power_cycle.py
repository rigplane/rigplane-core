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
import contextlib
import functools
import json
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from _order_sensitive_radios import LanLikeRadio
from test_audio_session_health import _TIMEOUT, _ManualClock, _clocked_session
from test_serial_link_health import _Cable, _patch_serial_monotonic
from test_usb_pairing_macos import FTX_PORT, _inject_macos, _macos_session
from test_usb_pairing_windows import _inject_windows, _w1_session
from test_web_server import _close_ws, _ws_connect, _ws_recv_frame, _ws_send_text

from rigplane.audio import bridge as bridge_module
from rigplane.audio import session as session_module
from rigplane.audio import usb_driver
from rigplane.audio.backend import (
    AudioDeviceId,
    AudioDeviceInfo,
    FakeAudioBackend,
    RefreshingFakeAudioBackend,
)
from rigplane.audio.bridge import AudioBridge
from rigplane.audio.session import AudioSessionState
from rigplane.audio.usb_driver import AudioCaptureOpenTimeoutError
from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.backends.yaesu_cat import transport as cat_transport
from rigplane.backends.yaesu_cat.poller import YaesuCatPoller
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.state_store import StateStore
from rigplane.core.types import AudioCodec
from rigplane.profiles import get_radio_profile
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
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
        # Real-socket bytes per connection (MOR-6056 Repair 1): installed
        # by ``_power_cycle_rig``; None until then, so the pump also
        # works bare.
        self._wire = None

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
            await self._advance(0, description)
            read = self._in_flight_read()
            if pool.inflight <= len(self._blocked_records()) and (
                read is None or self._live_record() is not None
            ):
                return

    async def _wait_wire_quiet(self, description):
        """Real-time wait until no open connection holds bytes back.

        Bytes a test's server or client already wrote must reach the
        peer's reader before virtual time moves: virtual seconds that
        pass meanwhile read as silence to the session's watchdog. The
        bound fails loudly, naming the connection and the missing
        bytes; a closed or closing connection no longer counts.
        """
        if self._wire is None:
            return
        deadline = time.monotonic() + _WIRE_QUIET_TIMEOUT_S
        while True:
            pending = self._wire.in_flight()
            if not pending:
                return
            if time.monotonic() >= deadline:
                detail = "; ".join(
                    f"{label} ({missing} bytes)" for label, missing in pending
                )
                raise AssertionError(
                    f"timed out after {_WIRE_QUIET_TIMEOUT_S:g}s of real time "
                    "waiting for socket bytes to reach the peer's reader "
                    f"({description}); still in flight: {detail}"
                )
            time.sleep(0.01)
            await asyncio.sleep(0)

    async def _advance(self, delta, description):
        """One virtual step, never while socket bytes are in flight."""
        await self._wait_wire_quiet(description)
        await self.clock.elapse(delta)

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
                await self._advance(0, description)
                continue
            remaining = target - clock()
            if remaining <= 0:
                await self._advance(0, description)
                return
            step = min(_STEP_S, remaining)
            if record is not None:
                step = min(step, record.due - clock())
            await self._advance(step, description)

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
        # Every stream open the driver asked for, in order, across the three
        # kinds (a test finds the newest capture wherever it lives: after a
        # transmit arm on the shared macOS codec it is the duplex stream).
        self.capture_log: list = []
        # ``open_rx`` / ``open_duplex`` / ``open_tx`` calls on the radio
        # codec, failed ones too — the "attempted opens" of the budget.
        self.open_attempts = 0
        # A gone codec the OS list still NAMES (PortAudio lists devices only
        # when it starts): the pairing finds it, and its open never
        # completes. Off, a gone codec simply drops out of the list.
        self.dead_codec_listed = False

    def set_radio_present(self, present: bool) -> None:
        self.radio_present = present
        if not present and not self.dead_codec_listed:
            gone = {device.id for device in self._radio_devices}
            self._devices = [d for d in self._devices if d.id not in gone]

    def _is_radio_codec(self, device) -> bool:
        """Whether *device* names the radio codec — the same ``d.id ==
        device`` lookup the fake's own ``open_*`` does."""
        return any(
            d.id == device and "USB Audio CODEC" in d.name for d in self._devices
        )

    def _refuse_dead_codec(self, device) -> None:
        """Count the open (failed ones too); refuse it while the radio
        codec is gone but the OS list still names it."""
        self.open_attempts += 1
        if (
            not self.radio_present
            and self.dead_codec_listed
            and self._is_radio_codec(device)
        ):
            raise AudioCaptureOpenTimeoutError(
                "USB Audio CODEC listed, but the open never completed"
            )

    def open_rx(self, device, **kwargs):
        """Open as usual; a radio-codec capture then REFUSES frames while
        the device is gone — feeding the old dead stream while
        ``rx_running`` is still true is the trap this whole file guards
        against, so the fake makes it a loud error instead of a quiet
        pass."""
        self._refuse_dead_codec(device)
        stream = super().open_rx(device, **kwargs)
        self.capture_log.append(stream)
        if self._is_radio_codec(device):
            original = stream.inject_frame
            backend = self

            def guarded(frame, **kw):
                if not backend.radio_present:
                    raise OSError("test fed a capture whose device is gone")
                original(frame, **kw)

            stream.inject_frame = guarded
        return stream

    def open_tx(self, device, **kwargs):
        self._refuse_dead_codec(device)
        stream = super().open_tx(device, **kwargs)
        self.capture_log.append(stream)
        return stream

    def open_duplex(self, device, **kwargs):
        self._refuse_dead_codec(device)
        stream = super().open_duplex(device, **kwargs)
        self.capture_log.append(stream)
        return stream

    def refresh_devices(self) -> bool:
        """The re-scan, as the real one decides it
        (``PortAudioBackend.refresh_devices``): PortAudio is restarted —
        which closes every open stream — so it runs only while NO stream is
        open anywhere (``_open_streams.restart_if_idle``: a stream is counted
        from its open until its close). Declined only while a stream is
        still running; the stream lists are logs, a stopped stream stays in
        them and holds nothing. (A2: with the Windows rig the radio codec is
        really gone from the list, so the re-scan is what makes the returned
        codec visible; declining it for a closed stream left every repair
        round on "USB topology does not match enumerated audio devices".)"""
        self.refresh_devices_calls += 1
        if any(
            stream.running
            for stream in (*self.rx_streams, *self.tx_streams, *self.duplex_streams)
        ):
            self.refresh_declined += 1
            return False
        if self.radio_present:
            listed = {device.id for device in self._devices}
            self._devices.extend(
                device for device in self._radio_devices if device.id not in listed
            )
        return True


#: How long one pump step waits, in real time, for socket bytes to
#: reach the peer's reader before it fails loudly instead of hanging.
_WIRE_QUIET_TIMEOUT_S = 60.0


def _wire_key(transport):
    """The connection *transport* belongs to, the same on both ends.

    A normalized ``(sockname, peername)`` pair, so the client's writer
    and the server side's reader share one key. ``None`` when the
    transport names no socket (a closed transport, or none at all).
    """
    if transport is None:
        return None
    try:
        sock = transport.get_extra_info("sockname")
        peer = transport.get_extra_info("peername")
    except Exception:
        return None
    if sock is None or peer is None:
        return None
    try:
        return tuple(sorted((sock, peer), key=repr))
    except Exception:
        return None


def _wire_label(key) -> str:
    """Name the connection *key* for the in-flight error."""

    def fmt(endpoint) -> str:
        if isinstance(endpoint, tuple) and len(endpoint) == 2:
            return f"{endpoint[0]}:{endpoint[1]}"
        return repr(endpoint)

    return " <-> ".join(fmt(endpoint) for endpoint in key)


def _transport_closed(transport) -> bool:
    try:
        return bool(transport.is_closing())
    except Exception:
        return True


class _WireLedger:
    """Written bytes against bytes fed to the peer's reader, per connection.

    One per rig: the pump consults it before every virtual step, so
    virtual time stands still while real bytes are on a localhost
    socket. A connection whose every known writer is closed or closing
    no longer counts. Readers without a real transport (the fake
    serial cable's bare ``StreamReader``) are never counted: there is
    no transport to key them on.
    """

    def __init__(self) -> None:
        self._flows: dict = {}
        self._writers: dict = {}

    def note_written(self, transport, count: int) -> None:
        key = _wire_key(transport)
        if key is None or count <= 0:
            return
        try:
            flow = self._flows.setdefault(key, [0, 0])
            flow[0] += count
            known = self._writers.setdefault(key, [])
            if transport not in known:
                known.append(transport)
        except TypeError:
            return

    def note_fed(self, transport, count: int) -> None:
        key = _wire_key(transport)
        if key is None or count <= 0:
            return
        try:
            flow = self._flows.setdefault(key, [0, 0])
            flow[1] += count
        except TypeError:
            return

    def in_flight(self) -> list:
        """``[(connection label, missing bytes)]`` for every open
        connection holding bytes the peer's reader was not fed yet."""
        pending = []
        for key, (written, fed) in self._flows.items():
            missing = written - fed
            if missing <= 0:
                continue
            known = self._writers.get(key, ())
            if known and all(_transport_closed(t) for t in known):
                continue
            pending.append((_wire_label(key), missing))
        return pending


def _install_wire_ledger(pump, monkeypatch) -> None:
    """Count the rig's real-socket bytes in the pump's ledger.

    ``StreamWriter.write``/``writelines`` against
    ``StreamReader.feed_data``, keyed per connection. ``monkeypatch``
    reverts it after the test: no global state is left behind.
    """
    wire = _WireLedger()
    pump._wire = wire
    write = asyncio.StreamWriter.write
    writelines = asyncio.StreamWriter.writelines
    feed_data = asyncio.StreamReader.feed_data

    def counting_write(self, data):
        result = write(self, data)
        transport = getattr(self, "transport", None)
        if transport is None:  # pragma: no cover - property exists on 3.11+
            transport = getattr(self, "_transport", None)
        wire.note_written(transport, len(data))
        return result

    def counting_writelines(self, lines):
        lines = list(lines)
        result = writelines(self, lines)
        transport = getattr(self, "transport", None)
        if transport is None:  # pragma: no cover - property exists on 3.11+
            transport = getattr(self, "_transport", None)
        for line in lines:
            wire.note_written(transport, len(line))
        return result

    def counting_feed_data(self, data):
        result = feed_data(self, data)
        wire.note_fed(getattr(self, "_transport", None), len(data))
        return result

    monkeypatch.setattr(asyncio.StreamWriter, "write", counting_write)
    monkeypatch.setattr(asyncio.StreamWriter, "writelines", counting_writelines)
    monkeypatch.setattr(asyncio.StreamReader, "feed_data", counting_feed_data)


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
    _install_wire_ledger(pump, monkeypatch)
    return SimpleNamespace(
        radio=radio,
        driver=driver,
        backend=backend,
        cable=cable,
        pump=pump,
        poller=poller,
        # Every ``_gated`` / ``_lock_holder`` fake the body parks the
        # product on (MOR-6056 Repair 2): the teardown opens them first.
        gates=[],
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


async def _await_frame(task, pump, description: str) -> None:
    """Wait for *task*, which reads a real localhost socket.

    The server's audio sender may sit on its own timer (up to 0.5 s) before
    it writes, so virtual time is released, but by at most one second. The
    socket takes REAL time, and virtual seconds that pass meanwhile are
    silence to the session's watchdog (MOR-6337): from there the clock is
    held still."""
    for _ in range(round(1.0 / _STEP_S)):
        if task.done():
            return
        await pump.elapse(_STEP_S, description)
    await await_until(task.done, timeout=60.0, interval=0.001, description=description)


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
        await _await_frame(task, pump, "the audio_format answer")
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
        await _await_frame(task, pump, f"block {n} on the wire")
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


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_socket_bytes_in_flight_hold_the_virtual_clock(
    clock, monkeypatch, personality
):
    """Repair 1: bytes held back on the wire move no virtual time.

    From here every socket read lands 100 ms late in real time (a
    ``threading.Timer`` plus ``call_soon_threadsafe`` holding back
    ``feed_data``). The pump waits that out in real time before every
    virtual step, so receiving the next block burns almost none of the
    one virtual second ``_await_frame`` would otherwise release — and
    the block still arrives intact.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, backend, pump = rig.radio, rig.backend, rig.pump
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writers = []
    timers: list[threading.Timer] = []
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

        # Every socket read from here lands 100 ms late in real time.
        # The delayed call still runs the counting wrapper the rig
        # installed, so the ledger sees the hold-back.
        loop = asyncio.get_running_loop()
        real_feed_data = asyncio.StreamReader.feed_data

        def delayed_feed_data(self, data):
            snapshot = bytes(data)
            timer = threading.Timer(
                0.1,
                loop.call_soon_threadsafe,
                args=(functools.partial(real_feed_data, self, snapshot),),
            )
            timer.daemon = True
            timers.append(timer)
            timer.start()

        monkeypatch.setattr(asyncio.StreamReader, "feed_data", delayed_feed_data)

        started = clock()
        await _inject(backend, pump, 2)
        await _expect_block(reader, pump, 2)
        moved = clock() - started
        assert moved < 0.9, (
            f"the virtual clock moved {moved:.2f}s while 100 ms of real "
            "bytes were on the wire"
        )
    finally:
        try:
            await _teardown(rig, server, writers, stop, keepalive)
        finally:
            # The teardown ran with every hold-back delivered, so no
            # byte it still needs is lost: cancel what never fired and
            # join what did, before the loop closes (``_real_poll_delay``
            # in timing.py keeps the same order for one timer).
            for timer in timers:
                timer.cancel()
            for timer in timers:
                timer.join()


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


def _open_gates(rig) -> None:
    """Open every fake gate the rig owns (MOR-6056 Repair 2).

    The first step of every teardown, before anything that waits for
    the product: a body that failed mid-way may leave a ``_gated`` /
    ``_lock_holder`` gate closed, and the product waits on it while
    the teardown waits on the product. A failing body then ends with
    its own AssertionError within seconds, not with the watchdog.
    """
    for gate in getattr(rig, "gates", ()):
        gate.set()


async def _teardown(rig, server, writers, stop=None, keepalive=None):
    _open_gates(rig)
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
# Icom USB is A2 and stays out here: Icom closes the capture at the loss
# (MOR-1440 — ``_declare_serial_link_down`` stops the audio driver), so the
# "same stream object over a CAT loss" case cannot exist for it.
@pytest.mark.parametrize("personality", ["yaesu"])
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
            # Through the pump: the feeder keeps frames on the wire while
            # the reader takes them off it.
            await rig.pump.elapse(10.0, "frames before the loss")

            # Control lost; the codec stays.
            if fault == "port_gone":
                rig.cable.present = False
            else:
                rig.cable.respond = False
            await _wait_link_down(rig)
            assert driver.rx_running, "the loss closed a healthy capture"
            await rig.pump.elapse(60.0, "frames during the outage")
            assert driver.rx_running, "the outage closed a healthy capture"
            assert backend.rx_streams == [old_stream]

            # Control back.
            if fault == "port_gone":
                rig.cable.present = True
            else:
                rig.cable.respond = True
            await _wait_link_up(rig)
            # After: frames keep coming, as they do for a healthy codec.
            await rig.pump.elapse(10.0, "frames after the return")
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
            # Through the pump: the last blocks leave the server ...
            await rig.pump.elapse(1.0, "the last blocks leaving the server")
            # ... and cross the socket, which takes real time. A block that
            # never comes is reported by the comparison below.
            with contextlib.suppress(AssertionError):
                await await_until(
                    lambda: len(numbers) >= count[-1] or reading.done(), timeout=60.0
                )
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
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_power_cycle_held_web_listener_recovers(clock, monkeypatch, personality):
    """Matrix (ii)+(v): the bench timeline with a web listener that stays.

    RX runs; the radio is off for 3.5 minutes (the CAT port and the USB
    codec both gone); the radio returns. Audio must come back BY ITSELF
    through the real reconnect path — and a web listener joining 5 minutes
    later gets the live blocks too: every block once, no old block. The
    loss itself differs by family: Yaesu closes nothing at the loss (a
    silent CAT says nothing about a healthy capture) while Icom stops the
    capture with the link-down declaration (MOR-1440) — the RETURN is the
    same one mechanism on both: the session's re-establish under its lock
    (Icom: the reconnect tail's held-demand recovery and the silence
    watchdog's repair round; they open the device once between them). The
    virtual seconds between the link's return and the new capture are
    printed (``AUDIO-BACK``).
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
        # (Icom: a removed cable fails the CI-V write, so the watchdog's
        # first tick goes straight to ``soft_reconnect`` — the path that
        # stops nothing; MOR-1440's stop belongs to the link-down
        # DECLARATION, the silent-port path.) The RETURN is the same one
        # mechanism on both: the session's re-establish under its lock
        # (Icom: the reconnect tail's held-demand recovery and the silence
        # watchdog's repair round; they open the device once between them).
        await _power_off(rig)
        await _wait_link_down(rig)
        assert driver.rx_running, "the loss touched the audio capture"
        assert radio.audio_session.rx_demand == 1
        await clock.elapse(_RADIO_OFF_S)

        # Radio on 08:18:30: CAT returns through the real reconnect path
        # and audio comes back by itself — no new listener, no client
        # retry. The reopened capture is a NEW stream, not the dead one,
        # and the return opens the device ONCE (the reconnect tail and the
        # silence repair both go through the session's re-establish).
        power_on_at = clock()
        await _power_on(rig)
        await _wait_link_up(rig)
        link_up_at = clock()
        await _wait_audio_back(rig, old_stream)
        print(
            f"AUDIO-BACK personality={personality} "
            f"after_power_on_s={clock() - power_on_at:.2f} "
            f"after_link_up_s={clock() - link_up_at:.2f}"
        )
        assert backend.rx_streams[-1] is not old_stream
        assert radio.audio_session.rx_demand == 1
        assert backend.open_attempts == 2, "the return opened the device twice"

        # The first block after the return reaches the held listener; it is
        # block 2, not a replayed pre-outage block.
        await _inject(backend, pump, 2)
        await _expect_block(reader, pump, 2)

        # 08:23:50 — a browser listener joins five minutes later and gets
        # the live blocks; the first listener still gets every block once.
        # The pump, never a raw clock.elapse: the capture is silent here,
        # so the silence watchdog fires and the repair's stream.stop()
        # runs in a REAL PortAudio pool worker — a raw elapse burns the
        # 8 virtual seconds of its deadline before the worker ran once
        # (A2, the CI failure on a loaded machine).
        await pump.elapse(_LATE_LISTENER_DELAY_S, "the five quiet minutes")
        late_reader, late_writer = await _ws_audio_start(server, pump)
        writers.append(late_writer)
        await _inject(backend, pump, 3)
        await _expect_block(reader, pump, 3)
        await _expect_block(late_reader, pump, 3)
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
# Icom USB is A2 and stays out here: Icom stops the capture at the
# link-down declaration (MOR-1440), so "the capture outlives the control
# link" cannot exist for it.
@pytest.mark.parametrize("personality", ["yaesu"])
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
            # Through the pump: the feeder keeps frames on the wire.
            rig.cable.present = False
            await _wait_link_down(rig)
            assert driver.rx_running, "the loss closed a healthy capture"
            await pump.elapse(10.0, "frames while only CAT is lost")
            assert backend.rx_streams == [old_stream]

            # Now the codec dies too. Through the pump: the feeder's last
            # frame may still be on the wire.
            feeding.set()
            # The feeder sleeps on the VIRTUAL clock: a bare ``await`` of it
            # parks the main task, and nobody moves the clock any more.
            feeder.cancel()
            await asyncio.gather(feeder, return_exceptions=True)
            rig.backend.set_radio_present(False)
            await pump.elapse(30.0, "the outage with the codec dead")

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
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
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
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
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
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_cat_silent_and_codec_dead_both_return(clock, monkeypatch, personality):
    """CAT stops answering (port open) and the codec dies; both return.

    Yaesu: no reopen — the port stays open the whole time
    (``cable.opens == 1``); the silence seen during the link loss is not
    forgotten — once the link answers again the per-tick offer starts the
    repair and audio comes back by itself on a NEW stream (MOR-6056
    rule 2). Icom: the same one return mechanism through its own path —
    the link-down declaration stops the capture and the watchdog's
    soft_reconnect re-opens the session (``cable.opens == 2``); its
    held-demand recovery re-establishes audio on a NEW stream.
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

        # Both return.
        rig.cable.respond = True
        backend.set_radio_present(True)
        await _wait_link_up(rig)
        if personality == "icom":
            # The watchdog's soft_reconnect re-opened the session.
            assert rig.cable.opens == 2
        else:
            assert rig.cable.opens == 1, "a silent port was reopened"

        await _wait_audio_back(rig, old_stream)
        assert backend.rx_streams[-1] is not old_stream
        assert radio.audio_session.rx_demand == 1
        await _inject(backend, pump, 2)
        await _expect_block(reader, pump, 2)
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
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
# Icom USB is A2 and stays out here: Icom declares the silent link down
# and its soft_reconnect moves the connection generation, which starts a
# fresh repair episode by design (MOR-3401) — the "same episode across the
# silent link" case cannot exist for it.
@pytest.mark.parametrize("personality", ["yaesu"])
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
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_healthy_cable_stays_healthy_120s(clock, monkeypatch, personality):
    """The fake cable answers like the real radio: no flapping link.

    Every read of the rig is answered — Yaesu from the bench recording
    (``?;`` for the rest, like the real FTX-1), Icom from the cable's
    CI-V answer map — so none costs the timeout that reads as a silent
    link. The link is watched for the WHOLE 120 virtual seconds, not only
    at the end: sampled every 0.5 s it never drops, no query stays
    unanswered and no reconnect happens — the precondition every
    list-wait and repair test of this file stands on (MOR-6056).
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio = rig.radio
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
        if personality == "icom":
            # Every query of the Icom rig was answered: the link-down
            # detector never fired and the port was never reopened.
            assert not radio._civ_link_down_ever_declared
        else:
            replies = rig.cable.reply_overrides
            assert not replies.unknown_reads, replies.unknown_reads
        assert rig.cable.opens == 1, "a healthy cable saw a reconnect"
    finally:
        await _teardown(rig, server, [], stop, keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_two_power_cycles_off_again_during_restart(
    clock, monkeypatch, personality
):
    """Matrix (vi): two power cycles in a row; off again mid-restart.

    The restart machinery must survive the radio dying again WHILE a
    repair round sits in its device open — the USB device-list read
    blocked in the fake slow reader — and still bring audio back on the
    final return. The interrupted round is spent against the budget like
    any other; the watchdog's per-tick offer starts the next round once
    the link is back.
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

        # First cycle. MOR-6056: nothing closes at the loss — on Icom too:
        # the removed cable is a CI-V write error, and the watchdog's
        # ``soft_reconnect`` path stops nothing (MOR-1440's stop is the
        # silent port's link-down declaration).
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

        # Second cycle, with every USB device-list read taking 6 virtual
        # seconds: the repair round sits in its device open long enough
        # to be interrupted.
        old_stream = backend.rx_streams[-1]
        pump.slow = True
        await _power_off(rig)
        await _wait_link_down(rig)
        assert rig.driver.rx_running  # MOR-6056: nothing closes at the loss
        await clock.elapse(20.0)
        await _power_on(rig)
        await _wait_link_up(rig)
        await pump.wait_for(
            lambda: pump._live_record() is not None,
            description="the repair inside its device open",
            timeout=60.0,
        )
        # NOW the radio dies again, and returns.
        await _power_off(rig)
        await _wait_link_down(rig)
        await clock.elapse(20.0)
        await _power_on(rig)
        await _wait_link_up(rig)
        await _wait_audio_back(rig, old_stream)
        assert radio.audio_session.rx_demand == 1
        await _inject(backend, pump, 3)
        await _expect_block(reader, pump, 3)
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


_TX_FRAME = b"\x5a\xa5" * 960


async def _inject_newest(rig, pump, n: int):
    """Inject block *n* into the NEWEST receive capture — on the shared
    macOS codec a transmit arm moves receive onto the duplex stream (the
    Yaesu rig), while the split Windows devices (the Icom rig) keep it on
    the capture stream."""
    _newest_rx_capture(rig).inject_frame(_block(n))
    await pump.elapse(0.05, f"block {n} delivery")


def _newest_rx_capture(rig):
    """The stream receive frames live on (see ``_inject_newest``)."""
    if rig.poller is None:  # the Icom rig has no poller
        return rig.backend.rx_streams[-1]
    return rig.backend.capture_log[-1]


def _newest_tx_stream(rig):
    """The stream a pushed TX frame is written to (same split)."""
    if rig.poller is None:
        return rig.backend.tx_streams[-1]
    return rig.backend.capture_log[-1]


async def _wait_capture_back(rig, old_capture, what="receive audio back by itself"):
    """A NEW capture is open and running, wherever it lives."""
    await rig.pump.wait_for(
        lambda: (
            (rig.driver.rx_running and _newest_rx_capture(rig) is not old_capture)
            or None
        ),
        description=what,
        timeout=60.0,
    )


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_power_cycle_with_a_held_tx_lease_recovers_rx_and_tx(
    clock, monkeypatch, personality
):
    """A held transmit lease does not park the repair (MOR-6056).

    The WSJT-X bridge holds its transmit lease the whole time it runs;
    on the macOS shared codec receive and transmit share ONE duplex
    stream (the split Windows devices of the Icom rig behave the same
    through the same session). Read as "transmitting", that open leg kept
    the repair waiting for ever after a power cycle and Retry refused
    with it. Here: one receive listener plus a held ``audio-bridge``
    lease, the radio in receive; power off, 10 s, power on. Receive audio
    comes back by itself on a NEW stream AND the transmit leg is up again
    — a pushed frame reaches the new stream.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, driver, pump = rig.radio, rig.driver, rig.pump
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

        # The bridge's lease: the radio still in receive.
        lease = await pump.finish(session.acquire_tx("audio-bridge"), "the lease")
        assert driver.tx_running and driver.rx_running
        first = _newest_rx_capture(rig)
        await _inject_newest(rig, pump, 1)
        await _expect_block(reader, pump, 1)

        await _power_off(rig)
        await _wait_link_down(rig)
        await clock.elapse(10.0)
        await _power_on(rig)
        await _wait_link_up(rig)
        link_up_at = clock()
        await _wait_capture_back(rig, first)
        print(
            f"AUDIO-BACK-HELD-LEASE personality={personality} "
            f"after_link_up_s={clock() - link_up_at:.2f}"
        )
        assert not first.running, "the dead capture stayed open"
        assert driver.rx_running and driver.tx_running, "the transmit leg is not up"
        assert not lease.released and session.rx_demand == 1

        # Receive audio on the NEW stream ...
        await _inject_newest(rig, pump, 2)
        await _expect_block(reader, pump, 2)
        # ... and a pushed frame reaches it.
        await pump.finish(lease.push(_TX_FRAME), "the pushed frame")
        newest = _newest_tx_stream(rig)
        assert newest is not first
        assert _TX_FRAME in newest.written_frames
        assert not session.rx_restore_failed
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_repair_waits_for_the_transmission_and_then_recovers(
    clock, monkeypatch, tmp_path, personality
):
    """A transmission holds the repair; its release lets it run (MOR-6056).

    Same set-up — a receive listener plus a held ``audio-bridge`` lease,
    the production managed-transmit composition installed. The codec
    dies and returns while the managed intent says TX: the silence is
    seen (RECOVERING) and the repair is offered, but NOTHING is closed
    or opened while the radio transmits — the dead capture stays, no
    open is attempted. After the release audio comes back by itself on
    a NEW stream, transmit leg and all.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, driver, backend, pump = rig.radio, rig.driver, rig.backend, rig.pump
    session = radio.audio_session
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    await composition.bind_state_store(StateStore())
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
        if rig.poller is not None:
            await pump.finish(
                composition.transport_ready(radio._transport._writer),
                "the composition told the live transport",
            )
        # Icom: the connect armed the composition on the CI-V transport.
        lease = await pump.finish(session.acquire_tx("audio-bridge"), "the lease")
        first = _newest_rx_capture(rig)
        await _inject_newest(rig, pump, 1)
        await _expect_block(reader, pump, 1)

        # The codec dies (CAT stays up); the managed intent goes on
        # BEFORE the silence is declared.
        backend.set_radio_present(False)
        on = await pump.finish(
            composition.authority.submit_ptt(True, "test-owner"), "PTT pressed"
        )
        await pump.finish(on.wait_settlement(), "PTT pressed settled")
        await pump.wait_for(
            radio.rx_repair_transmitting,
            description="the managed intent seen as transmitting",
            timeout=10.0,
        )
        await pump.wait_for(
            lambda: session.state is AudioSessionState.RECOVERING or None,
            description="the silence seen while it transmits",
            timeout=60.0,
        )

        # While it transmits: nothing closed, nothing opened — also when
        # the codec returns under the transmission.
        opens = backend.open_attempts
        await clock.elapse(10.0)
        backend.set_radio_present(True)
        await clock.elapse(5.0)
        assert radio.rx_repair_transmitting()
        assert backend.open_attempts == opens, "an open was attempted"
        assert first.running and driver.rx_running, "the capture was closed"

        # The release: audio comes back by itself, transmit leg and all.
        off = await pump.finish(
            composition.authority.submit_ptt(False, "test-owner"), "PTT released"
        )
        await pump.finish(off.wait_settlement(), "PTT release settled")
        # The release is seen a poll later (reported PTT follows the
        # cable's own flag); until then nothing was closed.
        await pump.wait_for(
            lambda: (not radio.rx_repair_transmitting()) or None,
            description="the transmission over",
            timeout=10.0,
        )
        await _wait_capture_back(rig, first)
        assert driver.tx_running
        await _inject_newest(rig, pump, 2)
        await _expect_block(reader, pump, 2)
        await pump.finish(lease.push(_TX_FRAME), "the pushed frame")
        assert _TX_FRAME in _newest_tx_stream(rig).written_frames
    finally:
        try:
            await _teardown(rig, server, writers, stop, keepalive)
        finally:
            termination = asyncio.Event()
            termination.set()
            await pump.finish(composition.shutdown(termination), "composition shutdown")


async def _wait_ptt_read(rig, pump, before: int, what: str) -> None:
    """The real poller has read the PTT state once more since *before*
    (``TX;`` writes on the cable) — its answer follows the cable's own
    ``transmitting`` flag."""
    await pump.wait_for(
        lambda: rig.cable.writer.writes.count(b"TX;") > before or None,
        description=what,
        timeout=30.0,
    )


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu"])  # Icom USB is A2 (MOR-6056)
async def test_press_on_the_radio_itself_holds_the_repair(
    clock, monkeypatch, personality
):
    """A press ON THE RADIO holds the repair; its release lets it run
    (MOR-6056).

    Nobody pressed through the server: the cable's own flag says the
    radio transmits (its microphone, a foot switch) and no managed intent
    exists, so ``_state.ptt`` — written by ``get_ptt`` / ``set_ptt``
    only — stays False. The real poller's observation read is the one
    place the press shows. Same set-up — a receive listener plus a held
    ``audio-bridge`` lease — the codec dies under the press: NOTHING is
    closed or opened while it lasts, also when the codec returns under
    it. After the release audio comes back by itself on a NEW stream,
    transmit leg and all.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, driver, backend, pump = rig.radio, rig.driver, rig.backend, rig.pump
    session = radio.audio_session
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
        lease = await pump.finish(session.acquire_tx("audio-bridge"), "the lease")
        first = backend.capture_log[-1]
        await _inject_newest(rig, pump, 1)
        await _expect_block(reader, pump, 1)
        assert not hasattr(radio, "_managed_tx_composition")

        # The press on the radio itself, read by the real poller.
        reads = rig.cable.writer.writes.count(b"TX;")
        rig.cable.transmitting = True
        await _wait_ptt_read(rig, pump, reads, "the poller reading the press")
        # The codec dies under the press (CAT stays up); the silence is
        # declared like any other.
        backend.set_radio_present(False)
        await pump.wait_for(
            lambda: session.state is AudioSessionState.RECOVERING or None,
            description="the silence seen while the radio transmits",
            timeout=60.0,
        )

        # While it transmits: nothing closed, nothing opened — also when
        # the codec returns under the transmission.
        opens = len(backend.capture_log)
        await clock.elapse(10.0)
        backend.set_radio_present(True)
        await clock.elapse(5.0)
        assert rig.cable.transmitting, "the press is still on"
        assert len(backend.capture_log) == opens, "a stream was opened under the press"
        assert backend.open_attempts == opens, "an open was attempted"
        assert first.running and driver.rx_running, "the capture was closed"

        # The release on the radio: audio comes back by itself, transmit
        # leg and all.
        reads = rig.cable.writer.writes.count(b"TX;")
        rig.cable.transmitting = False
        await _wait_ptt_read(rig, pump, reads, "the poller reading the release")
        await _wait_capture_back(rig, first)
        assert driver.tx_running
        await _inject_newest(rig, pump, 2)
        await _expect_block(reader, pump, 2)
        await pump.finish(lease.push(_TX_FRAME), "the pushed frame")
        assert _TX_FRAME in backend.capture_log[-1].written_frames
        assert not session.rx_restore_failed
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
# Icom USB is A2 and stays out here: Icom's own reconnect re-establishes
# held audio at the link return by design (MOR-3436), so "a link edge
# closes and opens nothing" cannot exist for it — its return open is the
# reconnect tail's, outside the repair budget.
@pytest.mark.parametrize("personality", ["yaesu"])
async def test_flapping_link_codec_gone_three_opens_one_failure(
    clock, monkeypatch, personality
):
    """Five CAT losses without a reopen, the codec gone: THREE opens, ONE failure.

    One mechanism restarts audio (MOR-6056): the watchdog's repair, which
    counts every round against the budget of three. A link edge by
    itself closes and opens nothing, so five losses and returns of the
    CAT link cost exactly the budget — three attempted opens at the
    backend, failed ones too — and ONE ``rx_restore_failed``; the fourth
    and fifth return attempt nothing. A second restart path at the link
    return would spend an open per return outside the budget.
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

        # The codec dies and never returns; the OS list still names it,
        # so every repair round reaches the backend's open and fails there.
        opens_before = backend.open_attempts
        backend.dead_codec_listed = True
        backend.set_radio_present(False)

        for _ in range(5):
            rig.cable.respond = False
            await _wait_link_down(rig)
            # The pump, not ``clock.elapse``: a repair round selects the device
            # on worker threads under a deadline kept in virtual time, and time
            # that runs past a thread spends the round's budget before any open.
            await pump.elapse(10.0)
            rig.cable.respond = True
            await _wait_link_up(rig)
            await pump.elapse(10.0)
        assert rig.cable.opens == 1, "a silent port was reopened"

        opens = backend.open_attempts - opens_before
        assert opens <= 3, opens
        assert opens == repair._audio_silence_repair_attempts == 3
        failures = [e for e in events if e.reason == "rx_restore_failed"]
        assert len(failures) == 1, events
        assert session.rx_restore_failed
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
# Icom USB is A2 and stays out here: Icom's link-down detector needs
# seconds of CI-V evidence, longer than the 3 s liveness window, so "the
# link returns inside the window" cannot exist for it.
@pytest.mark.parametrize("personality", ["yaesu"])
# At once: the capture is new while the link return is still being acted on.
# 1.5 s after the last frame: a watchdog tick of the new capture falls past
# the old window (last frame + 3 s) while its own 3 s still run.
@pytest.mark.parametrize("away_until_s", [0.0, 1.5])
async def test_listener_back_within_the_window_keeps_its_new_capture(
    clock, monkeypatch, personality, away_until_s
):
    """A listener leaves and is back within 3 s of the return: its NEW capture stays.

    The radio is off and back quickly enough that the link returns
    inside the liveness window. The listener leaves (the bus closes the
    dead capture) and comes back within that window: the bus opens a
    NEW capture. No link-edge verdict may close a capture that was
    opened a moment ago — the session's own silence clock, armed at the
    re-open, is what watches it, and frames keep it alive: the stream
    object is the same 10 s later and the blocks arrive.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, driver, backend, pump = rig.radio, rig.driver, rig.backend, rig.pump
    session = radio.audio_session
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
        last_frame_at = clock()

        # Off and back at once: the link returns inside the window.
        await _power_off(rig)
        await _wait_link_down(rig)
        await _power_on(rig)
        await _wait_link_up(rig)
        assert clock() - last_frame_at < 2.0, "the link returned too late"

        # Within the window: the listener leaves and comes back.
        await _ws_send_text(writer, '{"type": "audio_stop", "direction": "rx"}')
        await pump.wait_for(
            lambda: session.state is AudioSessionState.IDLE or None,
            description="idle after the listener left",
            timeout=10.0,
        )
        assert not driver.rx_running
        away_s = max(0.0, away_until_s - (clock() - last_frame_at))
        await pump.elapse(away_s, "the listener away")
        opened: list[float] = []
        open_rx = backend.open_rx

        def timed_open_rx(device, **kwargs):
            opened.append(clock())
            return open_rx(device, **kwargs)

        monkeypatch.setattr(backend, "open_rx", timed_open_rx)
        reader, writer = await _ws_audio_start(server, pump)
        writers.append(writer)
        new_stream = backend.rx_streams[-1]
        assert new_stream is not old_stream and driver.rx_running
        (opened_at,) = opened
        assert opened_at - last_frame_at < 2.5, "the listener came back too late"

        # 2.5 s after ITS opening, 0.5 s short of its own 3 s: still the
        # same capture — nothing closed it, nothing re-opened it.
        await clock.elapse(opened_at + 2.5 - clock())
        if away_until_s:
            assert clock() - last_frame_at > 3.5, "not past the old window"
        assert backend.rx_streams == [old_stream, new_stream]
        assert driver.rx_running

        # Frames keep it alive, as a healthy codec's do: the same stream
        # object 10 s later, every block delivered once. Through the
        # pump: the reader takes every block off the wire as it comes.
        numbers: list[int] = []
        reading = asyncio.create_task(_read_blocks(reader, numbers))
        try:
            await _inject(backend, pump, 2)
            for n in range(3, 13):
                await pump.elapse(1.0, "a second between frames")
                assert backend.rx_streams == [old_stream, new_stream]
                await _inject(backend, pump, n)
            await pump.elapse(1.0, "the last blocks off the socket")
            await await_until(
                lambda: len(numbers) >= 11 or reading.done(),
                timeout=60.0,
                description="the eleven blocks off the socket",
            )
        finally:
            reading.cancel()
            (result,) = await asyncio.gather(reading, return_exceptions=True)
        if isinstance(result, BaseException) and not isinstance(
            result, asyncio.CancelledError
        ):
            raise result
        assert numbers == list(range(2, 13))
        assert backend.rx_streams == [old_stream, new_stream]
        assert backend.rx_streams[-1] is new_stream and driver.rx_running
        assert backend.open_attempts == 2, "a capture was closed and re-opened"
        assert session.rx_demand == 1
        assert session.reported_state is AudioSessionState.RX_ONLY
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


# -- A transmission while the sound is being restored (MOR-6056) -----------

_CABLE = AudioDeviceInfo(
    id=AudioDeviceId(90),
    name="RigPlane Virtual Cable",
    input_channels=2,
    output_channels=2,
)
# 20 ms tone frames the cable delivers (peak 64–66, well above the
# bridge's silence threshold); one per step, so "this tone reached the
# radio" cannot be satisfied by an earlier one.
_TONE_HEALTHY = b"\x3f\x00" * 960
_TONE_DURING = b"\x40\x00" * 960
_TONE_STILL_RESTORING = b"\x41\x00" * 960
_TONE_AFTER = b"\x42\x00" * 960
_TX_WHILE_RESTORING = "event=tx_audio_while_restoring"
_TX_WHILE_RESTORING_LINE = (
    "event=tx_audio_while_restoring owner=audio-bridge transmit sound from "
    "this source arrived while the receive audio is being restored: the "
    "radio transmits without the sound from this source until the audio is back"
)


class _WarningLines(logging.Handler):
    """Every WARNING a logger writes while attached to it."""

    def __init__(self, logger: logging.Logger) -> None:
        super().__init__(level=logging.WARNING)
        self.lines: list[str] = []
        logger.addHandler(self)

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())

    def detach(self, logger: logging.Logger) -> None:
        logger.removeHandler(self)


def _restoring_lines(caught: _WarningLines) -> list[str]:
    """Only the transmit-while-restoring lines (the watchdog warns too)."""
    return [line for line in caught.lines if _TX_WHILE_RESTORING in line]


async def _wait_tone(rig, tone: bytes, what: str, *, after=None):
    """A stream of the radio codec NEWER than *after* carries *tone*;
    returns that stream. While the session reports RECOVERING the repair
    rounds follow each other, so "the newest stream" is a moving target:
    the tone is looked up in every stream opened after *after*."""
    backend = rig.backend

    def carried():
        for stream in backend.capture_log[
            backend.capture_log.index(after) + 1 if after is not None else 0 :
        ]:
            if tone in getattr(stream, "written_frames", ()):
                return stream
        return None

    return await rig.pump.wait_for(carried, description=what, timeout=15.0)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu"])  # Icom USB is A2 (MOR-6056)
async def test_transmit_sound_during_the_repair_leaves_one_log_line(
    clock, monkeypatch, tmp_path, personality
):
    """A transmission while the sound is being restored leaves a trace.

    A real ``AudioBridge`` streams: receive sound reaches the cable, a
    tone from the cable reaches the radio. The codec dies and returns
    with a slow device-list read (6 s): the silence is declared and the
    repair round sits inside its device open — the managed transmit is
    pressed right there. ``TX1;`` goes out within a virtual second and
    the cable delivers a tone; the bridge pushes it, nothing is refused,
    and ONE warning names the lease owner. After the repair the tone
    reaches the NEW stream of the radio, receive sound reaches the cable
    again, and the episode leaves exactly one line.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, driver, backend, pump = rig.radio, rig.driver, rig.backend, rig.pump
    session = radio.audio_session
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    await composition.bind_state_store(StateStore())
    cable = FakeAudioBackend([_CABLE])
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        label="test-bridge",
        backend=cable,
    )
    assert bridge._tx_enabled, "the bridge came up RX-only"
    caught = _WarningLines(session_module.logger)
    bridge_log = _WarningLines(bridge_module.logger)
    events: list = []
    session.add_listener(events.append)
    stop, keepalive = None, None
    pressed = None
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        await pump.finish(
            composition.transport_ready(radio._transport._writer),
            "the composition told the live transport",
        )
        await pump.finish(bridge.start(), "the bridge start")
        assert bridge._tx_enabled, "the bridge came up RX-only"
        assert session.tx_demand == 1 and session.rx_demand == 1
        first = backend.capture_log[-1]
        assert driver.tx_running and driver.rx_running

        # The bridge streams: receive sound reaches the cable, and a tone
        # the cable delivers reaches the radio.
        await _inject_newest(rig, pump, 1)
        await pump.wait_for(
            lambda: (_block(1) in cable.tx_streams[0].written_frames) or None,
            description="receive sound on the cable",
        )
        cable.rx_streams[0].inject_frame(_TONE_HEALTHY)
        newest = await _wait_tone(rig, _TONE_HEALTHY, "the tone on the radio")
        assert newest is first
        assert _restoring_lines(caught) == []

        # The codec dies (CAT stays up) and is back before the silence is
        # declared; the device-list read is slow (6 s).
        pump.slow = True
        backend.set_radio_present(False)
        await clock.elapse(2.0)
        backend.set_radio_present(True)
        # The silence is seen and the repair round sits inside its device
        # open: it holds the session lock, the fake USB list reader blocks.
        await pump.wait_for(
            lambda: (
                (
                    session.reported_state is AudioSessionState.RECOVERING
                    and session._lock.locked()
                    and pump._live_record() is not None
                )
                or None
            ),
            description="the repair inside the device open",
            timeout=60.0,
        )
        assert _restoring_lines(caught) == []

        # The managed transmit is pressed right there: TX1; goes out at
        # once, within one virtual second.
        tx1 = rig.cable.writer.writes.count(b"TX1;")
        pressed_at = clock()
        pressed = await pump.finish(
            composition.authority.submit_ptt(True, "test-owner"), "PTT pressed"
        )
        await pump.wait_for(
            lambda: (rig.cable.writer.writes.count(b"TX1;") > tx1) or None,
            description="TX1; on the cable",
            timeout=10.0,
        )
        assert clock() - pressed_at <= 1.0, clock() - pressed_at
        assert radio.rx_repair_transmitting()

        # The cable delivers the tone. The push is not refused: its trace
        # is in the log BEFORE the push waits for the session lock.
        cable.rx_streams[0].inject_frame(_TONE_DURING)
        await pump.wait_for(
            lambda: (_TX_WHILE_RESTORING in "".join(caught.lines)) or None,
            description="the transmit-while-restoring warning",
            timeout=10.0,
        )
        assert _restoring_lines(caught) == [_TX_WHILE_RESTORING_LINE]
        assert session._lock.locked(), "the warning waited for the repair round"

        # The round ends: the tone reached the NEW stream of the radio,
        # while the radio transmits.
        try:
            newest = await _wait_tone(
                rig, _TONE_DURING, "the tone on the new stream", after=first
            )
        except AssertionError as exc:
            pytest.fail(
                f"{exc}\n\nevidence: bridge TX enabled={bridge._tx_enabled}, "
                f"bridge TX frames={bridge._tx_frames}, "
                f"driver tx_running={driver.tx_running}, "
                f"rx_running={driver.rx_running}, "
                f"session state={session.state}, reported={session.reported_state}, "
                f"leases={len(session._tx_leases)}, "
                f"restore failed={session.rx_restore_failed}\n"
                f"streams of the radio codec: "
                f"{[(type(st).__name__, st.running) for st in backend.capture_log]}\n"
                f"events: {[e.reason for e in events][-12:]}\n"
                f"bridge log: {bridge_log.lines}\n"
                f"session log: {caught.lines}"
            )
        assert newest is not first and driver.tx_running
        assert not session.rx_restore_failed
        pump.slow = False

        # Still "restoring" as reported (no new frame yet): a second tone
        # is pushed and logged no second time.
        assert session.reported_state is AudioSessionState.RECOVERING
        cable.rx_streams[0].inject_frame(_TONE_STILL_RESTORING)
        await _wait_tone(rig, _TONE_STILL_RESTORING, "the second tone on the radio")
        assert _restoring_lines(caught) == [_TX_WHILE_RESTORING_LINE]

        # Receive sound reaches the cable again — and the episode ends.
        await pump.wait_for(
            lambda: (not session._lock.locked()) or None,
            description="the session lock free",
            timeout=60.0,
        )
        await _inject_newest(rig, pump, 2)
        await pump.wait_for(
            lambda: (_block(2) in cable.tx_streams[0].written_frames) or None,
            description="receive sound on the cable again",
        )
        await pump.wait_for(
            lambda: session.reported_state is not AudioSessionState.RECOVERING or None,
            description="the episode over",
            timeout=60.0,
        )
        assert any(e.reason == "rx_resumed" for e in events)

        # Outside the episode a tone reaches the radio and leaves no line.
        cable.rx_streams[0].inject_frame(_TONE_AFTER)
        await _wait_tone(rig, _TONE_AFTER, "the tone after the repair")
        assert _restoring_lines(caught) == [_TX_WHILE_RESTORING_LINE]
        assert bridge._tx_enabled, "the bridge switched itself to RX-only"
        assert not bridge_log.lines, bridge_log.lines
    finally:
        caught.detach(session_module.logger)
        bridge_log.detach(bridge_module.logger)
        _open_gates(rig)
        try:
            if pressed is not None:
                off = await pump.finish(
                    composition.authority.submit_ptt(False, "test-owner"),
                    "PTT released",
                )
                await pump.finish(off.wait_settlement(), "PTT release settled")
            rig.pump.slow = False
            await pump.finish(bridge.stop(), "bridge stop")
            rig.pump.release_all()
            if stop is not None:
                stop.set()
            if rig.poller is not None:
                await rig.poller.stop()
            await await_until(
                lambda: usb_driver.bounded_portaudio_pool.inflight == 0,
                description="the PortAudio worker pool draining",
            )
            await pump.finish(radio.disconnect())
        finally:
            termination = asyncio.Event()
            termination.set()
            await pump.finish(composition.shutdown(termination), "composition shutdown")


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu"])  # Icom USB is A2 (MOR-6056)
async def test_return_with_a_held_lease_opens_one_duplex_no_plain_receive(
    clock, monkeypatch, personality
):
    """The teardown order of ``close_dead_audio_capture``, pinned.

    A held transmit lease, ONE duplex stream on the shared macOS codec;
    the radio is powered off and on. The round the link return runs
    opens the duplex stream first (``audio_setup_order``), then re-arms
    receive with the frames deciding — an "already started" answer with
    no fresh frames closes the dead capture first
    (``close_dead_audio_capture``). There the driver asks for NO plain
    receive stream, and the round opens exactly ONE duplex stream. A
    teardown that stops transmit first handed the device back to plain
    receive (``driver.stop_tx`` while an RX callback is still wired): a
    wasted device open, and a frame of such a stream could read as
    sound.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, driver, backend, pump = rig.radio, rig.driver, rig.backend, rig.pump
    session = radio.audio_session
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
        lease = await pump.finish(session.acquire_tx("audio-bridge"), "the lease")
        first = backend.capture_log[-1]
        # The listener's plain receive stream, then the lease's duplex one.
        kinds = [type(s).__name__ for s in backend.capture_log]
        assert kinds == ["FakeRxStream", "FakeDuplexStream"], kinds
        duplex_before = len(backend.duplex_streams)
        await _inject_newest(rig, pump, 1)
        await _expect_block(reader, pump, 1)

        # Every stream open the driver asks for from here on, with its
        # virtual time; the plain receive ones are counted separately.
        plain_opens: list[float] = []
        opened: list = []
        opens = {
            "rx": backend.open_rx,
            "tx": backend.open_tx,
            "duplex": backend.open_duplex,
        }

        def counted(kind):
            def open_stream(device, **kwargs):
                if kind == "rx":
                    plain_opens.append(clock())
                opened.append((kind, round(clock(), 3)))
                return opens[kind](device, **kwargs)

            return open_stream

        for kind in opens:
            monkeypatch.setattr(backend, f"open_{kind}", counted(kind))

        power_on_at = None

        # Off, 10 s, on — receive audio comes back by itself on a NEW
        # stream, transmit leg and all.
        await _power_off(rig)
        await _wait_link_down(rig)
        await clock.elapse(10.0)
        await _power_on(rig)
        await _wait_link_up(rig)
        await _wait_capture_back(rig, first)
        assert not first.running, "the dead capture stayed open"
        assert driver.rx_running and driver.tx_running, "the transmit leg is not up"
        await _inject_newest(rig, pump, 2)
        await _expect_block(reader, pump, 2)
        await pump.finish(lease.push(_TX_FRAME), "the pushed frame")
        assert _TX_FRAME in backend.capture_log[-1].written_frames
        assert not session.rx_restore_failed
        assert plain_opens == [], (
            f"the return asked for a plain receive stream; power on at "
            f"{power_on_at}, opened {opened}"
        )
        assert len(backend.duplex_streams) == duplex_before + 1, opened
        assert len(backend.rx_streams) == 1, opened
        assert not lease.released and session.rx_demand == 1
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


# Twenty ms tone frames after the restoration FAILED (MOR-6056).
_TONE_FAILED = b"\x43\x00" * 960
_TONE_AFTER_RETRY = b"\x44\x00" * 960


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu"])  # Icom USB is A2 (MOR-6056)
async def test_tones_after_the_failed_restoration_open_once_and_retry_carries_the_next(
    clock, monkeypatch, personality
):
    """A transmission after the restoration FAILED is not the bridge's end.

    A real ``AudioBridge`` streams; the codec dies and never returns, the
    repair spends its budget and reports ONE ``rx_restore_failed``. Twenty
    tone frames arrive from the cable: none of them opens a device, the
    bridge is not switched to RX-only, and the episode leaves ONE
    warning. Then the codec returns and Retry opens the duplex: the next
    tone reaches the NEW stream and the bridge still transmits.

    The fake's dead codec keeps accepting opens while it delivers no
    frame (a capture whose device is gone keeps its ``running`` flag), so
    the leg reads live and the twenty tones go into the dead stream: the
    converge attempt of a push is pinned with a radio that refuses it in
    ``test_mor6056_recovering_truth``.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, driver, backend, pump = rig.radio, rig.driver, rig.backend, rig.pump
    session = radio.audio_session
    cable = FakeAudioBackend([_CABLE])
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        label="test-bridge",
        backend=cable,
    )
    caught = _WarningLines(session_module.logger)
    bridge_log = _WarningLines(bridge_module.logger)
    events: list = []
    session.add_listener(events.append)
    stop, keepalive = None, None
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        await pump.finish(bridge.start(), "the bridge start")
        assert bridge._tx_enabled, "the bridge came up RX-only"
        assert driver.tx_running and driver.rx_running
        first = backend.capture_log[-1]
        await _inject_newest(rig, pump, 1)
        await pump.wait_for(
            lambda: (_block(1) in cable.tx_streams[0].written_frames) or None,
            description="receive sound on the cable",
        )
        cable.rx_streams[0].inject_frame(_TONE_HEALTHY)
        newest = await _wait_tone(rig, _TONE_HEALTHY, "the tone on the radio")
        assert newest is first
        assert _restoring_lines(caught) == []

        # The codec dies and never returns: the repair spends its budget.
        backend.set_radio_present(False)
        await pump.wait_for(
            lambda: session.rx_restore_failed or None,
            description="the ONE rx_restore_failed",
            timeout=120.0,
        )
        assert [e.reason for e in events].count("rx_restore_failed") == 1, events
        # The watchdog has declared the round's stream silent too: the
        # episode is the failure's from here on, with no new ``rx_silent``
        # (a new episode) under the tones.
        await pump.wait_for(
            lambda: (session.state is AudioSessionState.RECOVERING) or None,
            description="the failed round's stream seen silent",
            timeout=10.0,
        )
        dead = backend.capture_log[-1]
        opens = backend.open_attempts

        # Twenty tone frames, one per step: no device open comes from
        # them, none is refused, and the bridge keeps its transmit side.
        for _ in range(20):
            cable.rx_streams[0].inject_frame(_TONE_FAILED)
            await pump.elapse(0.05, "a tone frame")
        await pump.wait_for(
            lambda: (bridge._tx_frames >= 21) or None,
            description="the bridge having taken every tone",
            timeout=10.0,
        )
        await pump.wait_for(
            lambda: (not session._lock.locked()) or None,
            description="the session lock free",
            timeout=10.0,
        )
        assert bridge._tx_enabled, "the bridge switched itself to RX-only"
        assert not bridge_log.lines, bridge_log.lines
        assert backend.open_attempts - opens <= 1, backend.open_attempts - opens
        assert backend.capture_log[-1] is dead, "a push opened a stream"
        assert _restoring_lines(caught) == [_TX_WHILE_RESTORING_LINE], caught.lines

        # The codec returns; Retry opens the duplex (both legs): the next
        # tone reaches the NEW stream and the bridge still transmits.
        backend.set_radio_present(True)
        assert await pump.finish(radio.retry_audio(), "retry_audio")
        await _wait_capture_back(rig, dead)
        assert driver.tx_running and driver.rx_running, "the transmit leg is not up"
        cable.rx_streams[0].inject_frame(_TONE_AFTER_RETRY)
        newest = await _wait_tone(
            rig, _TONE_AFTER_RETRY, "the tone on the new stream", after=dead
        )
        assert newest is not dead
        assert bridge._tx_enabled, "the bridge switched itself to RX-only"
        assert not bridge_log.lines, bridge_log.lines
        assert _restoring_lines(caught) == [_TX_WHILE_RESTORING_LINE], caught.lines

        # Receive sound resumes and the episode ends; a tone afterwards
        # reaches the radio and leaves no line.
        await _inject_newest(rig, pump, 2)
        await pump.wait_for(
            lambda: (_block(2) in cable.tx_streams[0].written_frames) or None,
            description="receive sound on the cable again",
        )
        await pump.wait_for(
            lambda: (not session.rx_restore_failed) or None,
            description="the failure cleared by the resumed frames",
            timeout=60.0,
        )
        cable.rx_streams[0].inject_frame(_TONE_AFTER)
        await _wait_tone(rig, _TONE_AFTER, "the tone after the episode")
        assert _restoring_lines(caught) == [_TX_WHILE_RESTORING_LINE], caught.lines
        assert bridge._tx_enabled
    finally:
        caught.detach(session_module.logger)
        bridge_log.detach(bridge_module.logger)
        _open_gates(rig)
        rig.pump.slow = False
        try:
            await pump.finish(bridge.stop(), "bridge stop")
        finally:
            rig.pump.release_all()
            if stop is not None:
                stop.set()
            if rig.poller is not None:
                await rig.poller.stop()
            await await_until(
                lambda: usb_driver.bounded_portaudio_pool.inflight == 0,
                description="the PortAudio worker pool draining",
            )
            await pump.finish(radio.disconnect())


class _PushRefusingLanRadio(LanLikeRadio):
    """A LAN radio whose ``push_tx`` fails while ``refuse_push`` is set."""

    def __init__(self, session) -> None:
        super().__init__()
        self._session = session
        self.refuse_push = False
        self.refusals = 0

    @property
    def audio_session(self):
        return self._session

    async def push_tx(self, audio_data: bytes) -> None:
        if self.refuse_push:
            self.refusals += 1
            raise RuntimeError("induced TX push failure")
        await super().push_tx(audio_data)


@pytest.mark.parametrize("restoring", [False, True])
async def test_a_refused_push_degrades_the_bridge_only_outside_a_restoration(
    restoring,
):
    """The bridge's degrade-to-RX-only (MOR-242) is for a healthy session.

    Outside a restoration a ``RuntimeError`` from the push still reaches
    ``AudioBridge._tx_loop``: it switches to RX-only and logs it once.
    While the receive audio is being restored the same refusal is dropped
    (MOR-6056): the loop goes on, the bridge keeps its transmit side, and
    the bridge logger stays silent.
    """
    clock = _ManualClock()
    radio = _PushRefusingLanRadio(None)
    if restoring:
        radio._session = _clocked_session(radio, clock)
    cable = FakeAudioBackend([_CABLE])
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        label="test-bridge",
        backend=cable,
    )
    bridge_log = _WarningLines(bridge_module.logger)
    try:
        await bridge.start()
        assert bridge._tx_enabled, "the bridge came up RX-only"
        if restoring:
            clock.advance(2 * _TIMEOUT)
            assert await await_until(
                lambda: bridge._session.reported_state is AudioSessionState.RECOVERING
            )

        radio.refuse_push = True
        cable.rx_streams[0].inject_frame(_TONE_DURING)
        assert await await_until(
            lambda: radio.refusals == 1, timeout=5.0, description="the refused push"
        )
        if not restoring:
            assert await await_until(
                lambda: not bridge._tx_enabled,
                timeout=5.0,
                description="the bridge switched to RX-only",
            )
            degraded = [line for line in bridge_log.lines if "RX-only" in line]
            assert len(degraded) == 1, bridge_log.lines
        else:
            # The loop is still running: a second tone is refused too, and
            # the bridge keeps its transmit side.
            cable.rx_streams[0].inject_frame(_TONE_STILL_RESTORING)
            assert await await_until(
                lambda: radio.refusals == 2,
                timeout=5.0,
                description="the second refused push",
            )
            for _ in range(10):
                await asyncio.sleep(0)
            assert bridge._tx_enabled, "the bridge switched itself to RX-only"
            assert not bridge_log.lines, bridge_log.lines
    finally:
        bridge_log.detach(bridge_module.logger)
        await bridge.stop()
